import math

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.http import request
from odoo.tools import email_normalize

from .bis_checkout_service import authorized, internal


STOCK_MESSAGE = 'Some units are currently allocated to priority customers. Please update your cart quantity.'


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    gt_bis_offer_id = fields.Many2one('gt.bis.offer', copy=False, readonly=True, ondelete='restrict', index=True)
    gt_bis_waitlist_id = fields.Many2one(related='gt_bis_offer_id.waitlist_id', readonly=True)
    gt_bis_is_priority_order = fields.Boolean(compute='_compute_bis_priority')
    gt_bis_stock_bucket_id = fields.Many2one(related='gt_bis_offer_id.bucket_id', readonly=True)
    gt_bis_expires_at = fields.Datetime(related='gt_bis_offer_id.expires_at', readonly=True)
    gt_bis_purchased_at = fields.Datetime(related='gt_bis_offer_id.purchased_at', readonly=True)
    gt_bis_allocated_qty = fields.Integer(related='gt_bis_offer_id.allocated_qty', readonly=True)
    gt_bis_checkout_started_at = fields.Datetime(copy=False, readonly=True)
    gt_bis_payment_pending_at = fields.Datetime(copy=False, readonly=True)
    gt_bis_exception_status = fields.Char(copy=False, readonly=True)
    gt_bis_financial_exception = fields.Boolean(copy=False, readonly=True)
    gt_bis_hold_ids = fields.One2many('gt.bis.checkout.hold', 'order_id', readonly=True)
    _bis_offer_unique = models.Constraint('UNIQUE(gt_bis_offer_id)', 'An offer has exactly one canonical purchase order.')

    def _compute_bis_priority(self):
        for order in self:
            order.gt_bis_is_priority_order = bool(order.gt_bis_offer_id)

    def action_bis_offer(self):
        self.ensure_one()
        self.check_access('read')
        self.gt_bis_offer_id.check_access('read')
        return dict(type='ir.actions.act_window', res_model='gt.bis.offer',
                    view_mode='form', res_id=self.gt_bis_offer_id.id, target='current')

    def action_bis_waitlist(self):
        self.ensure_one()
        self.check_access('read')
        self.gt_bis_waitlist_id.check_access('read')
        return dict(type='ir.actions.act_window', res_model='gt.bis.waitlist',
                    view_mode='form', res_id=self.gt_bis_waitlist_id.id, target='current')

    @api.model_create_multi
    def create(self, vals_list):
        if not authorized(self) and any(any(k.startswith('gt_bis_') for k in vals) for vals in vals_list):
            raise AccessError('Priority linkage requires the checkout service.')
        orders = super().create(vals_list)
        # Do not permit create(state='sale') to skip the confirmation boundary.
        if any(o.website_id and o.state == 'sale' and o._bis_buckets() for o in orders):
            raise ValidationError('Confirm website orders through the standard confirmation action.')
        return orders

    def write(self, vals):
        if not authorized(self):
            if any(k.startswith('gt_bis_') for k in vals):
                raise AccessError('Protected checkout integration fields.')
            for order in self:
                priority = order.sudo().gt_bis_offer_id
                if priority and 'carrier_id' in vals:
                    raise AccessError('Choose priority shipping through standard website delivery checkout.')
                if priority and {'amount_total', 'amount_untaxed', 'amount_tax', 'amount_paid'} & vals.keys():
                    raise AccessError('Priority order totals are calculated by standard Odoo pricing and payment records.')
                if order.sudo().gt_bis_hold_ids.filtered('active') and {
                        'company_id', 'website_id', 'warehouse_id', 'partner_id', 'pricelist_id',
                        'currency_id', 'fiscal_position_id', 'partner_invoice_id', 'partner_shipping_id'} & vals.keys():
                    order._bis_assert_mutable()
                if priority and {'company_id', 'website_id', 'warehouse_id', 'partner_id'} & vals.keys():
                    if any(vals[k] != order[k].id for k in {'company_id', 'website_id', 'warehouse_id', 'partner_id'} & vals.keys()):
                        raise AccessError('Priority customer and inventory scope are immutable.')
                if priority and {'pricelist_id', 'currency_id', 'fiscal_position_id', 'partner_invoice_id', 'partner_shipping_id'} & vals.keys():
                    order._bis_assert_mutable()
                if vals.get('state') == 'sale' and order.website_id and order._bis_buckets():
                    raise AccessError('Use the validated confirmation action.')
                if ('state' in vals and vals['state'] != order.state and order.state == 'sale'
                        and order.website_id and order._bis_buckets()):
                    raise AccessError('Use standard order cancellation so native demand is released atomically.')
        return super().write(vals)

    def unlink(self):
        if self.sudo().filtered(lambda o: o.gt_bis_offer_id or o.gt_bis_hold_ids):
            raise AccessError('Protected purchase history cannot be deleted.')
        return super().unlink()

    def _bis_buckets(self):
        return self.env['gt.bis.stock.bucket'].sudo().with_context(active_test=False).search([
            ('company_id', 'in', self.company_id.ids),
            ('warehouse_id', 'in', self.warehouse_id.ids),
            ('product_id', 'in', self.order_line.product_id.ids),
        ], order='id') if self.filtered('website_id') else self.env['gt.bis.stock.bucket'].sudo()

    def _bis_assert_mutable(self):
        for order in self:
            if order.sudo().gt_bis_financial_exception:
                raise ValidationError('A financial exception requires standard payment reconciliation.')
            if order.state not in ('draft', 'sent') or order.sudo().transaction_ids.filtered(
                    lambda t: t.operation != 'refund' and t.state in ('draft', 'pending', 'authorized', 'done')):
                raise ValidationError('A payment obligation prevents changes to this purchase.')

    def _bis_check_session(self):
        """Additional authority for website requests; standard portal ACLs still apply."""
        self.ensure_one()
        if not request or not request.db or not request.is_frontend:
            return
        offer = self.sudo().gt_bis_offer_id
        if not offer:
            return
        proof = request.session.get('bis_offer_authorized', {})
        if (proof.get('id') != offer.id or proof.get('identity') != offer.customer_identity_snapshot
                or request.env.website != offer.website_id
                or not proof.get('until') or fields.Datetime.now() >= fields.Datetime.to_datetime(proof['until'])
                or proof.get('digest') != offer.token_digest or not offer.token_digest):
            raise AccessError('Verified priority checkout session required.')
        if not request.env.user._is_public() and request.env.user.partner_id != offer.partner_id:
            raise AccessError('Sign in with the authorized priority customer account.')

    def _bis_validate(self, stock=True, confirming=False):
        self.ensure_one()
        order = self.sudo().with_company(self.company_id)
        if order.gt_bis_financial_exception:
            raise ValidationError('A financial exception requires standard payment reconciliation.')
        offer = order.gt_bis_offer_id
        if offer:
            order._bis_check_session()
            offer._check_scope()
            if (order.company_id != offer.company_id or order.website_id != offer.website_id
                    or order.warehouse_id != offer.warehouse_id or order.partner_id != offer.partner_id
                    or email_normalize(order.partner_id.email) != offer.customer_identity_snapshot
                    or offer.customer_identity_snapshot != offer.waitlist_id.customer_identity_key):
                raise ValidationError('Priority order scope or customer mismatch.')
            if (not offer.allocation_held or offer.state not in ('active', 'claimed', 'payment_pending')
                    or offer.order_status_uncertain or offer.failure_reason):
                raise ValidationError('Priority purchase requires review.')
            txs = order.transaction_ids.filtered(lambda t: t.operation != 'refund')
            inflight = txs.filtered(lambda t: t.gt_bis_started_at and t.gt_bis_started_at < offer.expires_at
                                    and t.state in ('draft', 'pending', 'authorized', 'done'))
            if fields.Datetime.now() >= offer.expires_at and not (confirming and inflight):
                raise ValidationError('This purchase offer has expired.')
            product_lines = order.order_line.filtered(lambda l: not l.display_type and not l.is_delivery)
            if (len(product_lines) != 1 or product_lines.product_id != offer.product_id
                    or product_lines.product_uom_id != offer.product_id.uom_id
                    or product_lines.product_uom_qty != offer.allocated_qty):
                raise ValidationError('Purchase the complete authorized allocation in its dedicated cart.')
            if offer.sale_order_id and (offer.sale_order_id != order or offer.sale_order_line_id != product_lines):
                raise ValidationError('Invalid canonical order link.')
            if order.order_line.filtered(lambda l: l.is_delivery and l.product_id.type != 'service'):
                raise ValidationError('Delivery must not introduce physical inventory demand.')
        if not stock or not order.website_id or order.state == 'sale':
            return True
        for bucket in order._bis_buckets():
            if bucket.warehouse_id != order.warehouse_id or bucket.company_id != order.company_id:
                continue
            available = bucket._availability()
            quantities = [l.product_uom_id._compute_quantity(l.product_uom_qty, bucket.product_id.uom_id, round=False)
                          for l in order.order_line.filtered(lambda l: l.product_id == bucket.product_id)]
            if any(not math.isfinite(qty) or qty < 0 or not math.isclose(qty, round(qty), abs_tol=1e-8) for qty in quantities):
                raise ValidationError('Protected stock requires non-negative complete units.')
            qty = sum(quantities)
            own = offer.allocated_qty if offer and offer.bucket_id == bucket else sum(
                order.gt_bis_hold_ids.filtered(lambda h: h.active and h.bucket_id == bucket).mapped('quantity'))
            if available['shortage'] or bucket.product_id.uom_id.compare(qty, available['allocatable'] + own) > 0:
                raise ValidationError(self.env._(STOCK_MESSAGE))
        return True

    def _bis_prepare_payment(self, transaction=None):
        """No network operations. Holds share the transaction insertion commit."""
        self.ensure_one()
        order = self.sudo().with_company(self.company_id)
        buckets = order._bis_buckets()
        buckets._lock()
        order._bis_validate()
        others = order.transaction_ids - (transaction or self.env['payment.transaction'])
        if others.filtered(lambda t: t.operation != 'refund' and t.state in ('draft', 'pending', 'authorized', 'done')):
            raise ValidationError('An existing payment attempt requires resolution before retry.')
        if order.gt_bis_offer_id:
            offer = order.gt_bis_offer_id
            if offer.state == 'claimed':
                offer._transition('payment_pending')
            offer._engine_write({'payment_obligation': True})
            internal(order).write({'gt_bis_payment_pending_at': fields.Datetime.now()})
        else:
            for bucket in buckets:
                qty = sum(l.product_uom_id._compute_quantity(l.product_uom_qty, bucket.product_id.uom_id, round=False)
                          for l in order.order_line.filtered(lambda l: l.product_id == bucket.product_id))
                existing = self.env['gt.bis.checkout.hold'].sudo().with_context(active_test=False).search([
                    ('order_id', '=', order.id), ('bucket_id', '=', bucket.id)], limit=1)
                if existing:
                    existing._service_write({'quantity': qty, 'active': True, 'released_at': False})
                else:
                    self.env['gt.bis.checkout.hold'].sudo().create(dict(company_id=order.company_id.id,
                        bucket_id=bucket.id, order_id=order.id, quantity=qty))

    def _is_cart_ready_for_checkout(self):
        if self.website_id:
            try:
                self._bis_validate()
            except (AccessError, ValidationError) as error:
                self._add_blocking_alert(str(error))
                return False
        return super()._is_cart_ready_for_checkout()

    def _is_cart_ready_for_payment(self):
        if self.website_id:
            self._bis_validate()
        return super()._is_cart_ready_for_payment()

    def _allow_express_checkout(self):
        # Provider-supplied identities and express pricing are not certified for priority carts.
        return not self.gt_bis_offer_id and super()._allow_express_checkout()

    def action_confirm(self):
        self.check_access('write')
        protected = self.filtered(lambda o: o.website_id and o._bis_buckets())
        protected._bis_buckets()._lock()
        for order in protected:
            order._bis_validate(confirming=True)
            if order.gt_bis_offer_id and not order._bis_payment_complete():
                raise ValidationError('Captured full payment or a valid zero-total checkout is required.')
        result = super(SaleOrder, internal(self.sudo()) if protected else self).action_confirm()
        for order in protected.sudo():
            order.gt_bis_hold_ids._release_resolved()
            if order.gt_bis_offer_id:
                order._bis_finalize()
        return result

    def action_cancel(self):
        self.check_access('write')
        buckets = self._bis_buckets()
        buckets._lock()
        result = super().action_cancel()
        for order in self.sudo().filtered(lambda o: o.gt_bis_offer_id.state == 'purchased'):
            order.gt_bis_offer_id.bucket_id._event('purchase_cancelled',
                'Standard order cancelled after purchase; purchase history and authorization remain consumed.', order.gt_bis_offer_id)
        return result

    def _action_cancel(self):
        protected = self.filtered(lambda o: o.website_id and o._bis_buckets())
        return super(SaleOrder, internal(self.sudo()) if protected else self)._action_cancel()

    def _recompute_prices(self):
        protected = self.sudo().filtered('gt_bis_offer_id')
        protected._bis_assert_mutable()
        return super(SaleOrder, internal(self.sudo()) if protected else self)._recompute_prices()

    def _update_address(self, partner_id, fnames=None):
        result = super()._update_address(partner_id, fnames=fnames)
        for order in self.filtered('gt_bis_offer_id'):
            order._bis_validate(stock=False)
        return result

    def _set_delivery_method(self, delivery_method, rate=None):
        priority = self.sudo().filtered('gt_bis_offer_id')
        priority._bis_assert_mutable()
        if priority and delivery_method and delivery_method.product_id.type != 'service':
            raise ValidationError('Priority shipping must use a native delivery service product.')
        records = internal(self.sudo()) if priority else self
        result = super(SaleOrder, records)._set_delivery_method(delivery_method, rate=rate)
        for order in priority:
            order._bis_validate(stock=False)
        return result

    def _remove_delivery_line(self):
        priority = self.sudo().filtered('gt_bis_offer_id')
        priority._bis_assert_mutable()
        return super(SaleOrder, internal(self.sudo()) if priority else self)._remove_delivery_line()

    def set_delivery_line(self, carrier, amount):
        if self.sudo().filtered('gt_bis_offer_id') and not authorized(self):
            raise AccessError('Priority shipping prices require standard website delivery calculation.')
        return super().set_delivery_line(carrier, amount)

    def _recompute_taxes(self):
        protected = self.sudo().filtered('gt_bis_offer_id')
        protected._bis_assert_mutable()
        return super(SaleOrder, internal(self.sudo()) if protected else self)._recompute_taxes()

    def _bis_payment_complete(self):
        self.ensure_one()
        if self.currency_id.is_zero(self.amount_total):
            return not self.transaction_ids
        txs = self.sudo().transaction_ids.filtered(lambda t: t.operation != 'refund' and t.state == 'done')
        unresolved = self.sudo().transaction_ids.filtered(lambda t: t.operation != 'refund' and t.state in ('draft', 'pending', 'authorized'))
        return len(txs) == 1 and not unresolved and txs._bis_matches_order(self)

    def _bis_finalize(self):
        self.ensure_one()
        self.gt_bis_offer_id.bucket_id._lock()
        offer = self.gt_bis_offer_id
        if offer.state == 'purchased':
            return True
        self._bis_validate(stock=False, confirming=True)
        if self.state != 'sale' or not self._bis_payment_complete():
            raise ValidationError('Standard order and payment completion required.')
        line = offer.sale_order_line_id
        moves = line.move_ids.filtered(lambda m: m.state not in ('draft', 'cancel'))
        if not moves or sum(m.uom_id._compute_quantity(m.product_uom_qty, offer.product_id.uom_id)
                            for m in moves if m.location_id in offer.bucket_id._stock_locations()) < offer.allocated_qty:
            raise ValidationError('Native stock demand could not be verified.')
        # The allocator has already overlapped this logical hold with confirmed demand.
        # All changes, native moves, token revocation and outbox insertion commit together.
        now = fields.Datetime.now()
        internal(offer)._checkout_write(dict(state='purchased', allocation_held=False, purchased_at=now,
            payment_obligation=False, expiry_blocked=False, token_digest=False,
            token_consumed_at=now, token_revoked_at=now, payment_exception=False,
            payment_exception_kind=False, last_payment_reconciled_at=now))
        internal(self.sudo()).write({'gt_bis_exception_status': False})
        if offer.payment_activity_id:
            offer.payment_activity_id.action_feedback(feedback='Standard payment, confirmed order and native demand verified.')
            internal(offer)._checkout_write({'payment_activity_id': False})
        offer.waitlist_id._service_write({'state': 'purchased'})
        offer.bucket_id._event('purchase_completed', 'Captured payment and confirmed native demand verified.', offer, offer.allocated_qty)
        self.env['gt.bis.notification'].sudo()._prepare('purchase_confirmation', offer=offer)
        return True

    def _get_confirmation_template(self):
        if self.gt_bis_offer_id:
            return self.env['mail.template']
        return super()._get_confirmation_template()

    def _send_payment_succeeded_for_order_mail(self):
        return super(SaleOrder, self.filtered(lambda o: not o.gt_bis_offer_id))._send_payment_succeeded_for_order_mail()

    def _filter_can_send_abandoned_cart_followup(self):
        return super()._filter_can_send_abandoned_cart_followup().filtered(lambda o: not o.gt_bis_offer_id)

