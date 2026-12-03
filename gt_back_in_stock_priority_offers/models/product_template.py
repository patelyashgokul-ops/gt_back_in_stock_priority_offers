from odoo import fields, models

class ProductTemplate(models.Model):
    _inherit = 'product.template'
    bis_policy_ids = fields.One2many('gt.bis.policy','product_tmpl_id', groups='gt_back_in_stock_priority_offers.group_manager')

    def write(self, vals):
        result = super().write(vals)
        policies = self.env['gt.bis.policy'].sudo().search([('product_tmpl_id','in',self.ids)])
        policies._validate()
        return result
