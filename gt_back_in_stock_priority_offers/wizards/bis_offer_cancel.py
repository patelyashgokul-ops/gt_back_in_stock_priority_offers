from odoo import fields, models, _
from odoo.exceptions import AccessError


class OfferCancellation(models.TransientModel):
    _name = 'gt.bis.offer.cancel'
    _description = 'Audited priority offer cancellation'

    offer_id = fields.Many2one('gt.bis.offer', required=True, readonly=True)
    reason = fields.Text(required=True, help='Explain the business reason. Never include purchase links or credentials.')

    def action_cancel_offer(self):
        self.ensure_one()
        self.check_access('read')
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError(_('Priority manager required.'))
        offer = self.offer_id
        offer.check_access('read')
        if offer.company_id not in self.env.companies:
            raise AccessError(_('The offer is outside the active company scope.'))
        offer.sudo().with_company(offer.company_id)._cancel_with_reason(self.reason)
        return dict(type='ir.actions.act_window',name=_('Cancelled Purchase Offer'),
            res_model='gt.bis.offer',res_id=offer.id,views=[(False,'form')],target='current')
