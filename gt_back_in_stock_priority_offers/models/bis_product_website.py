from odoo import models
from odoo.exceptions import AccessError, ValidationError, UserError


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    def _get_combination_info(self, *args, **kwargs):
        info = super()._get_combination_info(*args, **kwargs)
        info['bis_waitlist'] = False
        website = self.env.website
        try:
            website._bis_ready()
            if info.get('is_combination_possible') and info.get('product_id'):
                self.env['gt.bis.website.service'].sudo().with_company(website.company_id)._scope(
                    website, info['product_id'], lock=False)
                info['bis_waitlist'] = True
                # Native stock notices are suppressed only once gated priority
                # mode can safely operate. No subscription data is modified.
                info['is_sold_out'] = True
        except (AccessError, ValidationError, UserError):
            pass
        return info
