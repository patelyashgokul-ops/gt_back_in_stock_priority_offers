from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .bis_checkout_service import authorized, internal


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    gt_bis_offer_id = fields.Many2one(related='order_id.gt_bis_offer_id', readonly=True)
    gt_bis_is_priority_line = fields.Boolean(compute='_compute_bis_line')
    gt_bis_allocated_qty = fields.Integer(related='gt_bis_offer_id.allocated_qty', readonly=True)

    def _compute_bis_line(self):
        for line in self:
            line.gt_bis_is_priority_line = bool(line.gt_bis_offer_id and not line.is_delivery and not line.display_type)

    def _bis_assert_confirmed_stock_edit(self, order, products):
        if order.website_id and order.state == 'sale' and self.env['gt.bis.stock.bucket'].sudo().with_context(
                active_test=False).search_count([('company_id', '=', order.company_id.id),
                ('warehouse_id', '=', order.warehouse_id.id), ('product_id', 'in', products.ids)]):
            raise AccessError('Additional protected stock demand requires a new validated website checkout.')

    @api.model_create_multi
    def create(self, vals_list):
        orders = self.env['sale.order'].sudo().browse([v.get('order_id') for v in vals_list if v.get('order_id')])
        if not authorized(self):
            if any(any(k.startswith('gt_bis_') for k in v) for v in vals_list):
                raise AccessError('Protected allocation line fields.')
            for vals in vals_list:
                order = self.env['sale.order'].sudo().browse(vals.get('order_id'))
                self._bis_assert_confirmed_stock_edit(order, self.env['product.product'].browse(vals.get('product_id')))
                if order.gt_bis_offer_id:
                    order._bis_assert_mutable()
                    product = self.env['product.product'].browse(vals.get('product_id'))
                    if not vals.get('is_delivery') or product.type != 'service':
                        raise AccessError('The dedicated priority product cannot be replaced or duplicated.')
        lines = super().create(vals_list)
        if not authorized(self):
            for order in orders.filtered('website_id'):
                order._bis_validate()
        return lines

    def write(self, vals):
        if not authorized(self):
            if any(k.startswith('gt_bis_') for k in vals):
                raise AccessError('Protected allocation line fields.')
            for line in self.sudo():
                if {'order_id', 'product_id', 'product_uom_id', 'product_uom_qty'} & vals.keys():
                    products = line.product_id | self.env['product.product'].browse(vals.get('product_id'))
                    self._bis_assert_confirmed_stock_edit(line.order_id, products)
                    if vals.get('order_id'):
                        self._bis_assert_confirmed_stock_edit(self.env['sale.order'].sudo().browse(vals['order_id']), products)
                if line.order_id.gt_bis_hold_ids.filtered('active') and {
                        'order_id', 'product_id', 'product_uom_id', 'product_uom_qty',
                        'price_unit', 'discount', 'tax_ids'} & vals.keys():
                    line.order_id._bis_assert_mutable()
                if line.order_id.gt_bis_offer_id:
                    if {'order_id', 'product_id', 'product_uom_id', 'product_uom_qty', 'price_unit', 'discount',
                        'tax_ids', 'is_delivery', 'display_type', 'price_total', 'price_subtotal', 'price_tax',
                        'technical_price_unit', 'qty_delivered'} & vals.keys():
                        raise AccessError('Priority product, quantity and standard price cannot be manually changed.')
        result = super().write(vals)
        if not authorized(self) and {'product_id', 'product_uom_id', 'product_uom_qty', 'order_id'} & vals.keys():
            for order in self.sudo().order_id.filtered('website_id'):
                order._bis_validate()
        return result

    def unlink(self):
        if not authorized(self):
            self.sudo().order_id.filtered(lambda o: o.gt_bis_hold_ids.filtered('active'))._bis_assert_mutable()
        if not authorized(self) and self.sudo().filtered(lambda l: l.order_id.gt_bis_offer_id and not l.is_delivery):
            raise AccessError('The authorized allocation line cannot be removed.')
        return super().unlink()

    def _reset_price_unit(self):
        # A private native recomputation is permitted before any payment attempt.
        protected = self.filtered(lambda l: l.order_id.gt_bis_offer_id)
        protected.order_id._bis_assert_mutable()
        return super(SaleOrderLine, internal(self.sudo()) if protected else self)._reset_price_unit()

