"""Read-only reporting helpers. Business authorization stays in lifecycle services."""
from odoo import api, fields, models
from odoo.exceptions import AccessError


class Waitlist(models.Model):
    _inherit = 'gt.bis.waitlist'
    _reporting_queue_index = models.Index('(company_id, bucket_id, state, registered_at)')

    @api.model
    def _search_eligibility(self, operator, value):
        # Evaluate policy/scope rules once per scope, never once per customer.
        if operator in ('in', 'not in'):
            values = set(value)
            if values == {True, False}:
                return [] if operator == 'in' else [('id', '=', 0)]
            if not values:
                return [('id', '=', 0)] if operator == 'in' else []
            value = True in values
            operator = '=' if operator == 'in' else '!='
        if operator not in ('=', '!=') or not isinstance(value, bool):
            from odoo.exceptions import ValidationError
            raise ValidationError('Unsupported eligibility search.')
        from odoo.fields import Domain
        from odoo.exceptions import ValidationError
        policies = self.env['gt.bis.policy'].search([('allow_waitlist', '=', True)])
        valid = []
        for policy in policies:
            try:
                policy._validate()
                valid.append(Domain([('policy_id', '=', policy.id),
                    ('company_id', '=', policy.company_id.id),
                    ('website_id', '=', policy.website_id.id),
                    ('warehouse_id', '=', policy.website_id.warehouse_id.id),
                    ('product_id.product_tmpl_id', '=', policy.product_tmpl_id.id)]))
            except ValidationError:
                continue
        domain = Domain([
            ('state', '=', 'waiting'), ('verified_at', '!=', False),
            ('customer_identity_key', '!=', False), ('requested_qty', '>', 0),
            ('product_id.active', '=', True),
            ('offer_ids', '=', False),
        ]) & Domain.OR(valid)
        # A historically consumed registration cannot regain FIFO. Holds in the
        # shared bucket also block another registration of the same identity.
        holds = self.env['gt.bis.offer']._read_group(
            [('allocation_held', '=', True)], ['bucket_id', 'customer_identity_snapshot'])
        for bucket, identity in holds:
            domain &= ~Domain([('bucket_id', '=', bucket.id), ('customer_identity_key', '=', identity)])
        return domain if value == (operator == '=') else ~domain


class Bucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    def _report_hold_quantities(self, offers):
        """Same per-line overlap rule as availability; no cross-UoM total."""
        self._require_internal()
        result = {bucket.id: 0.0 for bucket in self}
        for offer in offers.filtered('allocation_held'):
            if offer.bucket_id not in self:
                raise AccessError('Offer outside the authorized stock scope.')
            line = offer.sale_order_line_id
            overlap = 0
            if line and line.order_id.state == 'sale':
                overlap = min(offer.allocated_qty, max(0, line.product_uom_id._compute_quantity(
                    line.product_uom_qty - line.qty_delivered, offer.product_id.uom_id, round=False)))
            result[offer.bucket_id.id] += offer.allocated_qty - overlap
        return result

    def action_recheck_availability(self):
        self.check_access('read')
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError('Priority manager required.')
        for bucket in self:
            bucket.sudo().with_company(bucket.company_id)._reconcile()
        return True


class Offer(models.Model):
    _inherit = 'gt.bis.offer'

    purchased_count = fields.Integer(compute='_compute_report_counts', store=True, aggregator='sum')
    resolved_count = fields.Integer(compute='_compute_report_counts', store=True, aggregator='sum')
    unresolved_count = fields.Integer(compute='_compute_report_counts', store=True, aggregator='sum')
    product_tmpl_id = fields.Many2one(related='product_id.product_tmpl_id', store=True)
    categ_id = fields.Many2one(related='product_id.categ_id', store=True)
    _issued_reporting_index = models.Index('(company_id, issued_at)')
    _purchased_reporting_index = models.Index('(company_id, purchased_at) WHERE purchased_at IS NOT NULL')
    _expiry_reporting_index = models.Index('(company_id, expires_at) WHERE allocation_held')
    @api.depends('state', 'purchased_at', 'payment_obligation', 'payment_exception', 'order_status_uncertain')
    def _compute_report_counts(self):
        for offer in self:
            purchased = offer.state == 'purchased' and bool(offer.purchased_at)
            resolved = purchased or (offer.state in ('expired', 'declined', 'cancelled')
                and not offer.payment_obligation and not offer.payment_exception and not offer.order_status_uncertain)
            offer.purchased_count = int(purchased)
            offer.resolved_count = int(resolved)
            offer.unresolved_count = int(not resolved)


class Event(models.Model):
    _inherit = 'gt.bis.event'
    _reporting_event_index = models.Index('(company_id, bucket_id, event_datetime DESC)')
