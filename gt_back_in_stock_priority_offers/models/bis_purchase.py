"""Purchase lifecycle, conservative reconciliation and manager review."""
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .bis_checkout_service import authorized, internal


class Offer(models.Model):
    _inherit = 'gt.bis.offer'

    payment_started_at = fields.Datetime(readonly=True)
    last_payment_reconciled_at = fields.Datetime(readonly=True)
    payment_exception = fields.Char(readonly=True)
    payment_exception_kind = fields.Selection([(value, label) for value, label in (
        ('stock_shortage', 'Stock shortage'), ('payment_pending', 'Overdue payment'),
        ('late_payment', 'Late successful payment'), ('conflicting_payment', 'Conflicting callbacks'),
        ('financial_mismatch', 'Financial data mismatch'), ('order_confirmation', 'Order confirmation'),
        ('invalid_order', 'Invalid linked order'), ('hold_transfer', 'Native demand transfer'),
        ('unsupported_method', 'Unsupported payment method'), ('identity_conflict', 'Customer identity conflict'))], readonly=True)
    payment_activity_id = fields.Many2one('mail.activity', readonly=True)
    payment_transaction_ids = fields.One2many('payment.transaction', 'gt_bis_offer_id', readonly=True)

    def _checkout_write(self, vals):
        if not authorized(self):
            raise AccessError('Checkout authority required.')
        allowed = {'state', 'allocation_held', 'purchased_at', 'payment_obligation', 'expiry_blocked',
                   'token_digest', 'token_consumed_at', 'token_revoked_at', 'failure_reason',
                   'expired_at', 'declined_at', 'cancelled_at', 'payment_started_at',
                   'last_payment_reconciled_at', 'payment_exception', 'payment_exception_kind', 'payment_activity_id'}
        if set(vals) - allowed:
            raise ValidationError('Immutable purchase scope.')
        return models.Model.write(self, vals)

    def _payment_exception(self, reason, kind='order_confirmation'):
        self.bucket_id._require_internal()
        self.ensure_one()
        self.bucket_id._lock()
        values = dict(payment_exception=reason, payment_exception_kind=kind, last_payment_reconciled_at=fields.Datetime.now())
        if self.allocation_held:
            values.update(payment_obligation=True, expiry_blocked=True)
        if self.payment_exception != reason:
            self.bucket_id._event('payment_exception', reason, self)
        user = self.policy_id.shortage_manager_id
        if (not user or not user.active or self.company_id not in user.company_ids
                or not user.has_group('gt_back_in_stock_priority_offers.group_manager')):
            # Stock-shortage activities were optional in earlier phases. A
            # financial exception still needs an active authorized reviewer.
            user = self.env['res.users'].search([('active', '=', True), ('share', '=', False),
                ('company_ids', 'in', self.company_id.ids)], order='id').filtered(
                    lambda u: u.has_group('gt_back_in_stock_priority_offers.group_manager'))[:1]
        if user and not self.payment_activity_id:
            activity = self.env['mail.activity'].create(dict(
                res_model_id=self.env['ir.model']._get_id('gt.bis.stock.bucket'), res_id=self.bucket_id.id,
                activity_type_id=self.env.ref('mail.mail_activity_data_todo').id,
                user_id=user.id, summary='Priority purchase requires reconciliation', note=self.name + ': ' + reason))
            values['payment_activity_id'] = activity.id
        internal(self)._checkout_write(values)
        if self.sale_order_id:
            internal(self.sale_order_id).write({'gt_bis_exception_status': reason})

    def action_recheck_purchase(self):
        self.check_access('read')
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError('Priority manager required.')
        for offer in self:
            offer.sudo().with_company(offer.company_id)._reconcile_purchase()
        return True

    def _reconcile_purchase(self):
        self.bucket_id._lock()
        self.ensure_one()
        order = self.sale_order_id
        if not order:
            return
        transactions = order.transaction_ids.filtered(lambda t: t.operation != 'refund')
        positive = transactions.filtered(lambda t: t.state in ('authorized', 'done'))
        internal(self)._checkout_write({'last_payment_reconciled_at': fields.Datetime.now()})
        if not self.allocation_held and self.state != 'purchased' and positive:
            self._payment_exception('Late successful payment after allocation release. Review standard financial reconciliation.', 'late_payment')
            return
        if self.state == 'purchased':
            return
        if order.state == 'sale':
            try:
                with self.env.cr.savepoint():
                    order._bis_finalize()
            except (ValidationError, AccessError):
                self._payment_exception('Confirmed order could not transfer its logical hold. Review payment, identity and native demand.', 'hold_transfer')
            return
        if positive.filtered(lambda t: t.state == 'done'):
            # Financial post-processing may already be complete while fulfillment
            # was blocked. Re-run only the idempotent native confirmation check;
            # do not repeat accounting or manufacture transaction state.
            positive.filtered(lambda t: t.state == 'done')._check_amount_and_confirm_order()
            return
        unresolved = transactions.filtered(lambda t: t.state in ('draft', 'pending', 'authorized'))
        if unresolved:
            internal(self)._checkout_write({'payment_obligation': True, 'expiry_blocked': True})
            if self.payment_started_at and fields.Datetime.now() > self.payment_started_at + timedelta(minutes=30):
                self._payment_exception('Payment remains unresolved. Review the standard transaction; do not release inventory on timeout.', 'payment_pending')
            return
        if order.gt_bis_financial_exception:
            internal(self)._checkout_write({'payment_obligation': True, 'expiry_blocked': True})
            return
        if transactions and all(t.state in ('cancel', 'error') for t in transactions):
            if self.payment_exception_kind == 'payment_pending':
                internal(self)._checkout_write({'payment_exception': False, 'payment_exception_kind': False})
                internal(order).write({'gt_bis_exception_status': False})
                if self.payment_activity_id:
                    self.payment_activity_id.action_feedback(feedback='All native payment attempts definitively failed or cancelled.')
                    internal(self)._checkout_write({'payment_activity_id': False})
                self.bucket_id._event('exception_resolved', 'Overdue payment review resolved by definitive native failure/cancellation.', self)
            internal(self)._checkout_write({'payment_obligation': False, 'expiry_blocked': False})
            if self.state == 'payment_pending' and not self.payment_exception:
                internal(self)._checkout_write({'state': 'claimed'})
                if order.state == 'sent' and fields.Datetime.now() < self.expires_at:
                    # Pending native payments mark quotations sent. Native cart
                    # retrieval only resumes drafts; reset the same unpaid order
                    # after every financial attempt is definitively resolved.
                    order.action_draft()
                    order._recompute_prices()
        if fields.Datetime.now() >= self.expires_at:
            self.bucket_id._release_offer(self)


class Bucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    def _release_offer(self, offer, target='expired', now=None, reason=None):
        self._lock()
        order = offer.sale_order_id
        if not order or order.gt_bis_offer_id != offer:
            return super()._release_offer(offer, target=target, now=now, reason=reason)
        now = now or fields.Datetime.now()
        if (target not in ('expired', 'declined', 'cancelled') or not offer.allocation_held
                or offer.state not in ('active', 'claimed', 'payment_pending')
                or (target == 'expired' and now < offer.expires_at)):
            return False
        # Draft transactions count as obligations. No timeout-based inference.
        txs = order.transaction_ids.filtered(lambda t: t.operation != 'refund')
        if (order.state not in ('draft', 'sent', 'cancel') or offer.payment_exception
                or offer.order_status_uncertain or txs.filtered(lambda t: t.state not in ('cancel', 'error'))):
            internal(offer)._checkout_write({'expiry_blocked': True})
            return False
        if order.state != 'cancel':
            order.action_cancel()
        if order.state != 'cancel' or order.order_line.move_ids.filtered(lambda m: m.state not in ('cancel', 'done')):
            raise ValidationError('Order demand still exists; retain allocation.')
        previous = offer.state
        had_token = bool(offer.token_digest)
        internal(offer)._checkout_write(dict(state=target, allocation_held=False, payment_obligation=False,
            expiry_blocked=False, token_digest=False, token_revoked_at=now, **{target + '_at': now}))
        offer.waitlist_id._service_write({'state': target})
        self._event('offer_expired' if target == 'expired' else 'offer_declined' if target == 'declined' else 'manual_cancellation',
                    reason if target == 'cancelled' and reason else 'Eligible unpaid canonical cart cancelled.', offer, offer.allocated_qty, previous, target)
        self._event('allocation_released', 'Draft order safely cancelled after payment obligation checks.',
                    offer, offer.allocated_qty, previous, target)
        if had_token:
            self.env['gt.bis.website.service']._audit('token_revoked', offer.waitlist_id, offer)
        return True


class Reconciliation(models.AbstractModel):
    _name = 'gt.bis.payment.service'
    _description = 'Standard order and payment reconciliation'

    @api.model
    def _reconcile(self, limit=50):
        if not self.env.su:
            raise AccessError('Internal reconciliation service required.')
        offers = self.env['gt.bis.offer'].search([
            ('company_id', 'in', self.env.companies.ids), ('sale_order_id', '!=', False),
            '|', ('allocation_held', '=', True), ('payment_exception', '!=', False)],
            order='last_payment_reconciled_at asc nulls first, id', limit=min(max(limit, 1), 50))
        holds = self.env['gt.bis.checkout.hold'].search([
            ('active', '=', True), ('company_id', 'in', self.env.companies.ids)],
            order='expires_at, id', limit=min(max(limit, 1), 50))
        # Acquire the union first, including ordinary scopes, to prevent inversions
        # and prevent an ongoing priority queue from starving ordinary cleanup.
        (offers.bucket_id | holds.bucket_id)._lock()
        for offer in offers:
            offer._reconcile_purchase()
        holds._release_resolved()
        return len(offers)

    @api.model
    def _cron_reconcile(self):
        identity = self.env.ref('gt_back_in_stock_priority_offers.user_bis_scheduler')
        if self.env.uid != identity.id:
            raise AccessError('Restricted scheduler identity required.')
        return self.sudo()._reconcile()


class Event(models.Model):
    _inherit = 'gt.bis.event'
    event_type = fields.Selection(selection_add=[('purchase_completed', 'Purchase completed'),
        ('payment_exception', 'Payment exception'), ('purchase_cancelled', 'Subsequent order cancellation')],
        ondelete={'purchase_completed': 'cascade', 'payment_exception': 'cascade', 'purchase_cancelled': 'cascade'})

