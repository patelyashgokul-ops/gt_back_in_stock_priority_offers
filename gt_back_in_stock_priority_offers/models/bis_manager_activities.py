"""Activities follow existing incident facts; they never authorize stock release."""
from odoo import api, fields, models
from odoo.exceptions import AccessError
from .bis_notification import UNCONFIRMED_INVITATION_EXPIRY


class Notification(models.Model):
    _inherit = 'gt.bis.notification'

    review_activity_id = fields.Many2one('mail.activity', readonly=True)
    _retry_reporting_index = models.Index('(company_id, state, next_retry_at)')

    def _sync_review_activity(self):
        if not self.env.su:
            raise AccessError('Internal notification service required.')
        for notification in self:
            bucket = notification.waitlist_id.bucket_id
            if not bucket:
                continue
            bucket._lock()
            incident = ((notification.state in ('failed', 'unknown') and notification.retry_count >= 2)
                or notification.offer_id and notification.offer_id._delivery_review_candidate())
            if incident and not notification.review_activity_id:
                user = notification.waitlist_id.policy_id.shortage_manager_id
                if not user:
                    user = self.env['res.users'].search([('active', '=', True), ('share', '=', False),
                        ('company_ids', 'in', notification.company_id.ids)], order='id').filtered(
                            lambda u:u.has_group('gt_back_in_stock_priority_offers.group_manager'))[:1]
                if user and user.active and notification.company_id in user.company_ids:
                    activity = self.env['mail.activity'].create(dict(
                        res_model_id=self.env['ir.model']._get_id('gt.bis.stock.bucket'), res_id=bucket.id,
                        activity_type_id=self.env.ref('mail.mail_activity_data_todo').id, user_id=user.id,
                        summary='Priority invitation delivery requires review',
                        note='Review mail sender and delivery status. Retry only while the existing invitation remains eligible.'))
                    notification._service_write({'review_activity_id':activity.id})
            elif not incident and notification.state in ('sent', 'cancelled') and notification.review_activity_id:
                notification.review_activity_id.action_feedback(feedback='Notification is sent or safely cancelled; no financial hold was released.')
                notification._service_write({'review_activity_id':False})
                bucket._event('exception_resolved', 'Notification delivery incident resolved; stock and payment obligations unchanged.', notification.offer_id)

    def _record_result(self, state):
        result = super()._record_result(state)
        self._sync_review_activity()
        return result

    @api.model
    def _process(self, limit=100):
        result = super()._process(limit=limit)
        self.search([('company_id', 'in', self.env.companies.ids), ('review_activity_id', '=', False),
            '|', '&', ('state', 'in', ['failed','unknown']), ('retry_count','>=',2),
            '&', ('offer_id.state','=','exception'), ('offer_id.failure_reason','=',UNCONFIRMED_INVITATION_EXPIRY)],
            limit=min(max(limit,1),200))._sync_review_activity()
        return result
