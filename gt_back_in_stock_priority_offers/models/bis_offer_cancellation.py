"""Manager cancellation through the existing locked, obligation-aware release."""
from odoo import models, _
from odoo.exceptions import AccessError, ValidationError


class Offer(models.Model):
    _inherit = 'gt.bis.offer'

    def _check_manager_cancellation(self):
        self.ensure_one()
        if (not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager')
                or self.company_id not in self.env.companies):
            raise AccessError(_('An authorized priority manager in this company is required.'))
        transactions = self.payment_transaction_ids | self.sale_order_id.transaction_ids
        if (self.state not in ('active', 'claimed') or not self.allocation_held
                or self.payment_obligation or self.payment_exception or self.order_status_uncertain
                or self.expiry_blocked or self.sale_order_id.gt_bis_financial_exception
                or transactions.filtered(lambda tx: tx.state not in ('cancel', 'error'))):
            raise ValidationError(_('This offer cannot be cancelled while order or payment obligations require review. Use purchase reconciliation first.'))

    def action_cancel_priority_offer(self):
        self.check_access('read')
        self.ensure_one()
        if (not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager')
                or self.company_id not in self.env.companies):
            raise AccessError(_('An authorized priority manager in this company is required.'))
        self.sudo()._check_manager_cancellation()
        return dict(type='ir.actions.act_window',name=_('Cancel Priority Offer'),
            res_model='gt.bis.offer.cancel',views=[(False,'form')],target='new',
            context={'default_offer_id':self.id})

    def _cancel_with_reason(self, reason):
        self.bucket_id._require_internal()
        self.ensure_one()
        reason = reason.strip() if isinstance(reason, str) else ''
        if not 10 <= len(reason) <= 2000:
            raise ValidationError(_('Provide a cancellation reason between 10 and 2000 characters.'))
        with self.env.cr.savepoint():
            self.bucket_id._lock()
            self.invalidate_recordset()
            self._check_manager_cancellation()
            if not self.bucket_id._release_offer(self, target='cancelled', reason=reason):
                raise ValidationError(_('The offer could not be safely cancelled. Review its current obligations.'))
            for notification in self.notification_ids.filtered(lambda n:
                    n.notification_type in ('offer_invitation', 'expiry_reminder')
                    and n.state in ('created', 'queued', 'failed', 'unknown')):
                if notification.mail_id:
                    notification.mail_id.sudo().write({'state':'cancel', 'body_html':''})
                notification._service_write({'state':'cancelled'})
                notification._sync_review_activity()
        return True
