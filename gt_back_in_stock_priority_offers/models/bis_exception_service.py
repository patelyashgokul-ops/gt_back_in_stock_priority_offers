"""Audited resolution of expired invitation holds with NO order/payment history."""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from .bis_notification import UNCONFIRMED_INVITATION_EXPIRY, DELIVERY_REVIEW_AUTHORITY


class Offer(models.Model):
    _inherit = 'gt.bis.offer'

    delivery_review_eligible = fields.Boolean(compute='_compute_delivery_review_eligible',
        help='Presentation hint only. Resolution locks the bucket and rechecks all native order/payment history.')

    def _delivery_review_candidate(self):
        self.ensure_one()
        return (self.state == 'exception' and self.failure_reason == UNCONFIRMED_INVITATION_EXPIRY
            and self.allocation_held and self.expires_at <= fields.Datetime.now()
            and not self.sale_order_id and not self.sale_order_line_id and not self.payment_obligation
            and not self.payment_exception and not self.order_status_uncertain and not self.expiry_blocked)

    @api.depends('state','failure_reason','allocation_held','expires_at','sale_order_id','sale_order_line_id',
        'payment_obligation','payment_exception','order_status_uncertain','expiry_blocked')
    def _compute_delivery_review_eligible(self):
        for offer in self:
            offer.delivery_review_eligible = offer._delivery_review_candidate()

    def action_review_delivery_exception(self):
        self.check_access('read')
        self.ensure_one()
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError(_('Priority manager required.'))
        if not self._delivery_review_candidate():
            raise ValidationError(_('Only an expired, untransmitted invitation without order or financial obligations can be reviewed here.'))
        return dict(type='ir.actions.act_window',name=_('Review Unsent Invitation Hold'),
            res_model='gt.bis.delivery.review',views=[(False,'form')],target='new',
            context={'default_offer_id':self.id})

    def _resolve_delivery_exception(self, reason):
        self.ensure_one()
        self.bucket_id._require_internal()
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError(_('Priority manager required.'))
        reason = reason.strip() if isinstance(reason,str) else ''
        if not 10 <= len(reason) <= 2000:
            raise ValidationError(_('Provide an audit reason between 10 and 2000 characters.'))
        with self.env.cr.savepoint():
            self.bucket_id._lock()
            self.invalidate_recordset()
            if (not self._delivery_review_candidate()
                    or self.env['sale.order'].search_count([('gt_bis_offer_id','=',self.id)])
                    or self.env['payment.transaction'].search_count([('gt_bis_offer_id','=',self.id)])
                    or not self.notification_ids.filtered(lambda n:n.notification_type=='offer_invitation')):
                raise ValidationError(_('Order/payment history or unresolved obligations prevent non-financial resolution. Use standard reconciliation.'))
            # Extend only the release state predicate for this exact reviewed
            # record. All existing obligation/expiry/hold checks still run, and
            # the audit retains the real exception -> expired transition.
            reviewed = self.with_context(_bis_delivery_review=(DELIVERY_REVIEW_AUTHORITY,self.id))
            if not reviewed.bucket_id._release_offer(reviewed):
                raise ValidationError(_('The existing lifecycle service could not safely release this invitation hold.'))
            for notification in self.notification_ids.filtered(lambda n:n.notification_type in ('offer_invitation','expiry_reminder')
                    and n.state in ('created','queued','failed','unknown')):
                if notification.mail_id:
                    notification.mail_id.sudo().write({'state':'cancel','body_html':''})
                notification._service_write({'state':'cancelled'})
                notification._sync_review_activity()
            self.bucket_id._event('exception_resolved', 'Verified non-financial invitation review: ' + reason,
                self,previous='exception',new='expired')
            self.bucket_id._reconcile()
        return True


class Bucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    def _release_offer(self, offer, target='expired', now=None, reason=None):
        result = super()._release_offer(offer,target=target,now=now,reason=reason)
        if offer._delivery_review_candidate():
            offer.notification_ids.filtered(lambda n:n.notification_type=='offer_invitation')._sync_review_activity()
        return result
