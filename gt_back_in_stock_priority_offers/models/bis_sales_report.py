"""One row per legitimately completed offer; no transaction or delivery join."""
from odoo import api, fields, models, tools, _
from odoo.exceptions import AccessError
from odoo.fields import Domain


class SalesReport(models.Model):
    _name = 'gt.bis.sales.report'
    _inherit = 'gt.bis.protected'
    _description = 'Offer-Linked Untaxed Sales Analysis'
    _auto = False
    _order = 'purchased_at desc, id desc'
    _depends = {
        'gt.bis.offer': ['state','purchased_at','company_id','website_id','warehouse_id','product_id','sale_order_id','sale_order_line_id'],
        'sale.order': ['state','currency_id','date_order'],
        'sale.order.line': ['order_id','product_id','is_delivery','price_subtotal'],
    }

    offer_id = fields.Many2one('gt.bis.offer', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    website_id = fields.Many2one('website', readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', readonly=True)
    product_id = fields.Many2one('product.product', readonly=True)
    sale_order_id = fields.Many2one('sale.order', readonly=True)
    line_id = fields.Many2one('sale.order.line', readonly=True)
    currency_id = fields.Many2one('res.currency', readonly=True)
    purchased_at = fields.Datetime(readonly=True)
    confirmation_date = fields.Datetime(readonly=True)
    order_state = fields.Char(readonly=True)
    untaxed_value = fields.Monetary(readonly=True, aggregator=False,
        help='Current confirmed eligible line subtotal after native line discounts. Cancelled orders contribute zero. Group by currency before totaling.')
    purchased_count = fields.Integer(readonly=True, aggregator='sum')

    def _guard(self):
        if not self.env['gt.bis.dashboard']._financial_access():
            raise AccessError(_('Financial reporting and native Sales access are required.'))

    def _search(self, domain, *args, **kwargs):
        self._guard()
        domain = Domain(domain) & Domain([
            ('sale_order_id', 'in', self.env['sale.order']._search([])),
            ('line_id', 'in', self.env['sale.order.line']._search([])),
        ])
        return super()._search(domain, *args, **kwargs)

    @api.model
    def _access_domain(self, operation):
        if not self.env['gt.bis.dashboard']._financial_access():
            return Domain.FALSE
        return super()._access_domain(operation) & Domain([
            ('sale_order_id', 'access', 'read'), ('line_id', 'access', 'read')])

    @api.private
    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute('''CREATE VIEW gt_bis_sales_report AS
            SELECT o.id AS id, o.id AS offer_id, o.company_id, o.website_id,
                o.warehouse_id, o.product_id, o.sale_order_id, l.id AS line_id,
                s.currency_id, o.purchased_at, s.date_order AS confirmation_date,
                s.state::varchar AS order_state, 1::integer AS purchased_count,
                CASE WHEN s.state='sale' THEN l.price_subtotal ELSE 0 END AS untaxed_value
            FROM gt_bis_offer o JOIN sale_order s ON s.id=o.sale_order_id
                JOIN sale_order_line l ON l.id=o.sale_order_line_id AND l.order_id=s.id
                    AND l.product_id=o.product_id AND NOT COALESCE(l.is_delivery, false)
            WHERE o.state='purchased' AND o.purchased_at IS NOT NULL
        ''')
