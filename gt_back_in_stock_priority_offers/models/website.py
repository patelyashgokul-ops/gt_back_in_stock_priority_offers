from odoo import fields, models

class Website(models.Model):
    _inherit = 'website'
    bis_policy_ids = fields.One2many('gt.bis.policy','website_id', groups='gt_back_in_stock_priority_offers.group_manager')

    def write(self, vals):
        from odoo.exceptions import ValidationError
        policies = self.env['gt.bis.policy'].sudo().search([('website_id','in',self.ids)])
        if {'company_id','warehouse_id'} & vals.keys() and self.env['gt.bis.waitlist'].sudo().search_count([('website_id','in',self.ids)]):
            raise ValidationError('Website stock scope has historical registrations.')
        result = super().write(vals)
        policies._validate()
        return result
