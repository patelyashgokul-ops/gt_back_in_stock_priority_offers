from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import config

from .bis_checkout_service import authorized, internal


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    gt_bis_offer_id = fields.Many2one('gt.bis.offer', readonly=True, copy=False, index=True)
    gt_bis_order_id = fields.Many2one('sale.order', readonly=True, copy=False, index=True)
    gt_bis_started_at = fields.Datetime(readonly=True, copy=False)
    gt_bis_original_provider_reference = fields.Char(readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        seen_orders = set()
        for original in vals_list:
            vals = dict(original)
            if any(k.startswith('gt_bis_') for k in vals):
                raise AccessError('Payment linkage is server derived.')
            ids = self._fields['sale_order_ids'].convert_to_cache(vals.get('sale_order_ids', []), self.browse())
            orders = self.env['sale.order'].sudo().browse(ids)
            protected = orders.filtered(lambda o: o.website_id and o._bis_buckets())
            if protected and vals.get('operation') not in ('refund', 'online_direct', 'online_redirect', 'online_token'):
                raise ValidationError('This payment operation is not supported for protected inventory checkout.')
            if protected and vals.get('operation') != 'refund':
                if vals.get('state', 'draft') != 'draft':
                    raise AccessError('Protected payment facts must originate in native provider processing.')
                if not self.env.su or len(orders) != 1:
                    raise AccessError('Protected website payments require one authorized order.')
                order = protected
                if order.id in seen_orders:
                    raise ValidationError('A batch cannot initiate overlapping attempts for one order.')
                seen_orders.add(order.id)
                provider = self.env['payment.provider'].browse(vals.get('provider_id'))
                # Hosted Buckaroo rendering only signs a local HTML form. The
                # browser contacts the provider after this request commits. Token,
                # direct API and validation flows are deliberately unsupported.
                production = order.website_id.sudo().bis_existing_enabled
                demo = provider.code == 'demo' and not provider.is_live and not production and config['test_enable']
                hosted = (provider.code == 'buckaroo' and provider.is_live
                          and (not production or provider == order.website_id.sudo().bis_payment_provider_id)
                          and vals.get('operation') == 'online_redirect'
                          and not vals.get('token_id') and not vals.get('tokenize'))
                if not provider.active or not (demo or hosted):
                    raise ValidationError('This payment method is not verified for protected inventory checkout.')
                if (vals.get('currency_id') != order.currency_id.id
                        or order.currency_id.compare_amounts(vals.get('amount', 0), order.amount_total)
                        or provider.company_id != order.company_id
                        or vals.get('partner_id') != order.partner_invoice_id.id):
                    raise ValidationError('Payment amount, currency, company and billing customer must match the order.')
                if provider.website_id and provider.website_id != order.website_id:
                    raise ValidationError('Payment provider website mismatch.')
                order._bis_prepare_payment()
                vals.update(gt_bis_order_id=order.id, gt_bis_offer_id=order.gt_bis_offer_id.id,
                            gt_bis_started_at=fields.Datetime.now())
                if order.gt_bis_offer_id:
                    internal(order.gt_bis_offer_id)._checkout_write({'payment_started_at': vals['gt_bis_started_at']})
            prepared.append(vals)
        return super().create(prepared)

    def write(self, vals):
        if any(k.startswith('gt_bis_') for k in vals):
            raise AccessError('Protected payment linkage is immutable.')
        if 'state' in vals and self.sudo().filtered('gt_bis_order_id') and not authorized(self):
            raise AccessError('Client context cannot authorize protected payment state changes.')
        if self.sudo().filtered('gt_bis_order_id') and {
                'amount', 'currency_id', 'company_id', 'partner_id', 'sale_order_ids', 'provider_id', 'operation'} & vals.keys():
            raise AccessError('A protected payment attempt cannot be reassigned or repriced.')
        return super().write(vals)

    def _update_state(self, allowed_states, target_state, state_message):
        # Native private provider processing is the authority. Serialized RPC
        # payment_safe_write=True cannot supply this in-process capability.
        records = internal(self.sudo()) if self.sudo().filtered('gt_bis_order_id') else self
        return super(PaymentTransaction, records)._update_state(allowed_states, target_state, state_message)

    def _bis_matches_order(self, order):
        self.ensure_one()
        return bool(self.gt_bis_order_id == order and self.sale_order_ids == order
            and self.gt_bis_offer_id == order.gt_bis_offer_id
            and self.company_id == order.company_id and self.currency_id == order.currency_id
            and self.partner_id == order.partner_invoice_id
            and not order.currency_id.compare_amounts(self.amount, order.amount_total)
            and (not order.gt_bis_offer_id or self.gt_bis_started_at < order.gt_bis_offer_id.expires_at))

    def _process(self, payment_data):
        previous_reference = self.provider_reference
        result = super()._process(payment_data)
        # Native Odoo correctly rejects an inconsistent amount/currency. An error
        # resulting from a signed successful charge is not proof no money moved.
        if (self.gt_bis_order_id and self.provider_code == 'buckaroo' and self.state == 'error'
                and str(payment_data.get('brq_statuscode')) not in ('490', '491', '492', '690', '890', '891')):
            reason = 'Signed payment has inconsistent or unrecognized financial data; review the standard transaction and provider evidence.'
            internal(self.gt_bis_order_id.sudo()).write(dict(gt_bis_financial_exception=True,
                                                           gt_bis_exception_status=reason))
            if self.gt_bis_offer_id:
                self.gt_bis_offer_id.sudo()._payment_exception(reason, 'financial_mismatch')
        if self.gt_bis_order_id and self.provider_code == 'buckaroo' and self.provider_reference:
            if not self.gt_bis_original_provider_reference:
                models.Model.write(self.sudo(), {'gt_bis_original_provider_reference': previous_reference or self.provider_reference})
            incoming_references = str(payment_data.get('brq_transactions') or '').split(',')
            if ((previous_reference and previous_reference != self.provider_reference)
                    or (incoming_references[0] and self.gt_bis_original_provider_reference != incoming_references[0])
                    or len(incoming_references) > 1):
                reason = 'Conflicting gateway transaction references for one payment attempt; standard financial reconciliation is required.'
                internal(self.gt_bis_order_id.sudo()).write(dict(gt_bis_financial_exception=True,
                                                               gt_bis_exception_status=reason))
                if self.gt_bis_offer_id:
                    self.gt_bis_offer_id.sudo()._payment_exception(reason, 'conflicting_payment')
        return result

    def _check_amount_and_confirm_order(self):
        ordinary = self.filtered(lambda t: not t.gt_bis_order_id)
        confirmed = super(PaymentTransaction, ordinary)._check_amount_and_confirm_order()
        for tx in self - ordinary:
            order = tx.gt_bis_order_id.sudo()
            order._bis_buckets()._lock()
            if tx.state == 'authorized':
                # Native sale treats authorization as sufficient; this MVP requires capture.
                continue
            if order.gt_bis_financial_exception:
                continue
            try:
                with self.env.cr.savepoint():
                    if tx.state != 'done' or not tx._bis_matches_order(order):
                        raise ValidationError('Payment does not match the protected order.')
                    order._bis_validate(confirming=True)
                    confirmed |= super(PaymentTransaction, tx)._check_amount_and_confirm_order()
                    if order.state != 'sale':
                        raise ValidationError('Standard order confirmation did not complete.')
            except (ValidationError, AccessError):
                # Financial fact was established before this savepoint; retain it.
                # Serialization and all database/programming errors propagate to native retry.
                if tx.gt_bis_offer_id:
                    offer = tx.gt_bis_offer_id.sudo()
                    kind = ('late_payment' if not offer.allocation_held else
                            'stock_shortage' if offer.bucket_id._availability()['shortage'] else 'order_confirmation')
                    tx.gt_bis_offer_id.sudo()._payment_exception(
                        'Successful payment could not complete the protected order. Review stock, identity, original expiry and native demand.', kind)
                else:
                    internal(order).write({'gt_bis_exception_status': 'Payment recorded; protected stock or order confirmation requires review.'})
        return confirmed

    def _post_process(self):
        result = super()._post_process()
        for offer in self.sudo().gt_bis_offer_id.filtered(lambda o: o.state != 'purchased'):
            # Avoid recursive done post-processing; it has already run above.
            txs = offer.sale_order_id.transaction_ids.filtered(lambda t: t.operation != 'refund')
            if not txs.filtered(lambda t: t.state == 'done'):
                offer._reconcile_purchase()
        return result

    def _post_process_with_lock(self):
        # Native payment.data commits provider state before calling this hook.
        # Obtain business scopes before native transaction post-processing locks.
        if self.env.su:
            # Native payment cron processes authoritative transactions across
            # companies. Scope the internal environment to their real companies;
            # never broaden a normal financial user's record permissions.
            self = self.with_context(allowed_company_ids=(self.env.companies | self.company_id).ids)
        self.sudo().gt_bis_order_id._bis_buckets()._lock()
        return super()._post_process_with_lock()

