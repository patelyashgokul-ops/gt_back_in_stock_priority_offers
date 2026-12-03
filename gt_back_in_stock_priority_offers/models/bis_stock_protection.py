from odoo import models
from odoo.exceptions import AccessError, ValidationError
from odoo.http import request


class Website(models.Model):
    _inherit = 'website'

    def _get_and_cache_current_cart(self):
        # Validate before native login handling can replace the order customer.
        selected = self.env['sale.order'].sudo().browse(request.session.get('sale_order_id') or []).exists()
        if selected.gt_bis_offer_id:
            try:
                selected._bis_check_session()
                selected._bis_validate()
            except (AccessError, ValidationError):
                self.sale_reset()
                request.session['sale_order_id'] = False
                return self.env['sale.order'].sudo()
        order = super()._get_and_cache_current_cart()
        if order.gt_bis_offer_id:
            try:
                order._bis_check_session()
            except AccessError:
                self.sale_reset()
                request.session['sale_order_id'] = False
                return self.env['sale.order'].sudo()
        return order

    def _get_product_available_qty(self, product, *, warehouse_id=None, **kwargs):
        native = super()._get_product_available_qty(product, warehouse_id=warehouse_id, **kwargs)
        warehouse_id = warehouse_id or self.warehouse_id.id
        bucket = self.env['gt.bis.stock.bucket'].sudo().with_company(self.company_id).with_context(active_test=False).search([
            ('company_id', '=', self.company_id.id), ('warehouse_id', '=', warehouse_id),
            ('product_id', '=', product.id)], limit=1)
        if not bucket:
            return native
        available = bucket._availability()
        order = kwargs.get('sale_order')
        own = 0
        if order and order.website_id == self and order.warehouse_id.id == warehouse_id:
            offer = order.sudo().gt_bis_offer_id
            if offer and offer.allocation_held and offer.bucket_id == bucket:
                order._bis_check_session()
                if order.partner_id == offer.partner_id and offer.sale_order_id == order:
                    own = offer.allocated_qty
            elif not offer:
                own = sum(order.sudo().gt_bis_hold_ids.filtered(lambda h: h.active and h.bucket_id == bucket).mapped('quantity'))
        return 0 if available['shortage'] else min(native, available['allocatable'] + own)

