from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError


class CheckoutHold(models.Model):
    _name = 'gt.bis.checkout.hold'
    _inherit = 'gt.bis.protected'
    _description = 'Ordinary website payment commitment'

    company_id = fields.Many2one('res.company', required=True, index=True)
    bucket_id = fields.Many2one('gt.bis.stock.bucket', required=True, check_company=True, index=True)
    order_id = fields.Many2one('sale.order', required=True, check_company=True, ondelete='restrict', index=True)
    quantity = fields.Float(required=True)
    active = fields.Boolean(default=True)
    created_at = fields.Datetime(default=fields.Datetime.now, required=True)
    expires_at = fields.Datetime(default=lambda s: fields.Datetime.now() + timedelta(minutes=30), required=True)
    released_at = fields.Datetime()
    _order_scope_unique = models.Constraint('UNIQUE(order_id, bucket_id)', 'Order already has a commitment in this stock scope.')

    @api.constrains('company_id', 'bucket_id', 'order_id', 'quantity')
    def _validate(self):
        for hold in self:
            order, bucket = hold.order_id, hold.bucket_id
            if (not order.website_id or order.gt_bis_offer_id or order.company_id != bucket.company_id
                    or order.warehouse_id != bucket.warehouse_id or hold.company_id != bucket.company_id
                    or hold.quantity <= 0):
                raise ValidationError('Invalid website checkout commitment.')

    def _release_resolved(self):
        self.bucket_id._lock()
        now = fields.Datetime.now()
        for hold in self.filtered('active'):
            order = hold.order_id
            if order.gt_bis_financial_exception:
                continue
            # Never infer failure from elapsed time, including draft attempts.
            transactions = order.transaction_ids.filtered(lambda t: t.operation != 'refund')
            unresolved = transactions.filtered(lambda t: t.state in ('draft', 'pending', 'authorized', 'done'))
            if order.state == 'sale' or (not unresolved and now >= hold.expires_at):
                hold._service_write(dict(active=False, released_at=now))


class Bucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    def _availability(self):
        result = super()._availability()
        # Confirmed native sale demand is already included by the allocator.
        holds = self.env['gt.bis.checkout.hold'].search([
            ('bucket_id', '=', self.id), ('active', '=', True),
            ('order_id.state', '!=', 'sale'),
        ])
        quantity = sum(holds.mapped('quantity'))
        net = result['free'] - result['commitments'] - result['holds'] - quantity
        result.update(checkout_holds=quantity, allocatable=max(0, net), shortage=max(0, -net))
        return result

