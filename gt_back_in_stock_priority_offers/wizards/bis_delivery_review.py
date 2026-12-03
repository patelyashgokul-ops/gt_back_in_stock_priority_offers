from odoo import fields, models, _
from odoo.exceptions import AccessError


class DeliveryReview(models.TransientModel):
    _name = 'gt.bis.delivery.review'
    _description = 'Verified non-financial invitation review'

    offer_id = fields.Many2one('gt.bis.offer',required=True,readonly=True)
    reason = fields.Text(required=True,help='Explain the verified non-financial delivery problem. Order/payment history blocks this action.')

    def action_resolve(self):
        self.ensure_one()
        self.check_access('read')
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError(_('Priority manager required.'))
        offer = self.offer_id
        offer.check_access('read')
        offer.sudo().with_company(offer.company_id)._resolve_delivery_exception(self.reason)
        return dict(type='ir.actions.act_window',name=_('Reviewed Purchase Offer'),res_model='gt.bis.offer',
            res_id=offer.id,views=[(False,'form')],target='current')
