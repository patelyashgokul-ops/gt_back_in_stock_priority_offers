"""Transactional outbox using native templates and the native mail queue."""
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.fields import Domain

TYPES = ('identity_verification', 'waitlist_confirmation', 'offer_invitation',
         'expiry_reminder', 'offer_expired', 'offer_declined', 'waitlist_cancelled', 'purchase_confirmation')

UNCONFIRMED_INVITATION_EXPIRY = 'Current purchase-link transmission not confirmed before deadline; authorized operational review required.'
# Process-local capability: serialized RPC context cannot authorize review.
DELIVERY_REVIEW_AUTHORITY = object()


class Notification(models.Model):
    _name = 'gt.bis.notification'
    _inherit = 'gt.bis.protected'
    _description = 'Priority transactional notification'
    _order = 'id desc'

    company_id = fields.Many2one('res.company', required=True)
    website_id = fields.Many2one('website', required=True)
    waitlist_id = fields.Many2one('gt.bis.waitlist')
    offer_id = fields.Many2one('gt.bis.offer')
    challenge_id = fields.Many2one('gt.bis.identity.challenge', ondelete='set null')
    notification_type = fields.Selection([(s, s.replace('_', ' ').title()) for s in TYPES], required=True)
    recipient = fields.Char(required=True, readonly=True)
    notification_key = fields.Char(required=True, index=True)
    mail_id = fields.Many2one('mail.mail', ondelete='set null')
    queued_at = fields.Datetime()
    sent_at = fields.Datetime()
    failed_at = fields.Datetime()
    retry_count = fields.Integer(default=0)
    next_retry_at = fields.Datetime()
    state = fields.Selection([(s, s.title()) for s in ('created', 'queued', 'sent', 'failed', 'unknown', 'cancelled')], default='created')
    failure_reason = fields.Char()
    token_revision = fields.Char(groups='base.group_system')
    _key_unique = models.Constraint('UNIQUE(notification_key)', 'Notification already exists.')

    @api.model
    def _prepare(self, kind, waitlist=None, offer=None, challenge=None, code=None):
        if not self.env.su:
            raise AccessError('Internal service required.')
        if kind not in TYPES:
            raise ValidationError('Unsupported notification.')
        offer = offer.with_env(self.env) if offer else offer
        waitlist = waitlist.with_env(self.env) if waitlist else waitlist
        challenge = challenge.with_env(self.env) if challenge else challenge
        waitlist = waitlist or (offer.waitlist_id if offer else None)
        owner = offer or waitlist or challenge
        website = owner.website_id
        if website.company_id not in self.env.companies:
            raise AccessError('Company unavailable.')
        if offer:
            offer.bucket_id._lock()
        elif waitlist:
            waitlist.bucket_id._lock()
        key = '%s:%s:%s' % (kind, owner._name, owner.id)
        existing = self.search([('notification_key', '=', key)], limit=1)
        if existing:
            return existing
        record = self.create(dict(company_id=website.company_id.id, website_id=website.id,
            waitlist_id=waitlist.id if waitlist else False, offer_id=offer.id if offer else False,
            challenge_id=challenge.id if challenge else False,
            recipient=waitlist.email_normalized if waitlist else challenge.email_normalized,
            notification_type=kind, notification_key=key))
        record._queue(code=code)
        return record

    def _eligible(self):
        self.ensure_one()
        now = fields.Datetime.now()
        if self.notification_type == 'purchase_confirmation':
            offer = self.offer_id
            return bool(offer.state == 'purchased' and offer.sale_order_id.state == 'sale'
                        and not offer.payment_exception and not offer.sale_order_id.gt_bis_financial_exception
                        and not offer.allocation_held and offer.sale_order_id._bis_payment_complete())
        if self.notification_type == 'identity_verification':
            return bool(self.challenge_id and self.challenge_id.state == 'pending' and now < self.challenge_id.expires_at)
        if self.notification_type in ('offer_invitation', 'expiry_reminder'):
            o = self.offer_id
            if (not o or o.state != 'active' or now >= o.expires_at or not o.allocation_held
                    or o.payment_obligation or o.order_status_uncertain or o.sale_order_id or o.bucket_id.shortage_open):
                return False
            try:
                product, policy, bucket = self.env['gt.bis.website.service']._scope(o.website_id, o.product_id.id,
                    o.allocated_qty, require_out=False, lock=False, existing_offer=True)
                if bucket._availability()['shortage']:
                    return False
            except (ValidationError, AccessError):
                return False
            if self.notification_type == 'expiry_reminder':
                return bool(o.policy_id.reminder_enabled and
                    o.expires_at - timedelta(hours=o.policy_id.reminder_before_expiry_hours) <= now)
        return True

    def _queue(self, code=None):
        if not self.env.su:
            raise AccessError('Internal service required.')
        self.ensure_one()
        if not self._eligible():
            raise ValidationError('Notification no longer eligible.')
        context = {}
        if self.notification_type == 'identity_verification':
            if not code:
                raise ValidationError('Request a new verification challenge.')
            context['bis_code'] = code
        if self.notification_type in ('offer_invitation', 'expiry_reminder'):
            raw = self.offer_id._rotate_token()
            context['bis_url'] = self.website_id._bis_base_url() + '/priority-stock/offer#' + self.offer_id.public_reference + '.' + raw
            self._service_write({'token_revision': self.offer_id.token_digest})
        template = self.env.ref('gt_back_in_stock_priority_offers.mail_' + self.notification_type)
        # Queue insertion shares the offer transaction: no SMTP before commit.
        # Do not link mail.message to the notification/business record/chatter.
        mail_id = template.with_company(self.company_id).with_context(**context).send_mail(
            self.id, force_send=False, email_values=dict(email_to=self.recipient,
                recipient_ids=[(5, 0, 0)], auto_delete=False, model=False, res_id=False,
                bis_notification_id=self.id))
        self._service_write(dict(mail_id=mail_id, state='queued', queued_at=fields.Datetime.now(),
            sent_at=False, failed_at=False, next_retry_at=False, failure_reason=False))
        if self.offer_id and self.notification_type in ('offer_invitation', 'expiry_reminder'):
            models.Model.write(self.offer_id, {'notification_status': 'queued'})
            self.env['gt.bis.website.service']._audit(
                'invitation_queued' if self.notification_type == 'offer_invitation' else 'reminder_queued',
                self.waitlist_id, self.offer_id)
        return self

    def action_retry(self):
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError('Priority manager required.')
        self.check_access('read')
        if any(n.company_id not in self.env.companies for n in self):
            raise AccessError('Company unavailable.')
        for notification in self:
            notification.website_id._bis_existing_ready()
            notification.sudo()._retry()

    def _retry(self):
        if not self.env.su:
            raise AccessError('Internal service required.')
        self.ensure_one()
        if self.offer_id:
            self.offer_id.bucket_id._lock()
        self.env.cr.execute('UPDATE gt_bis_notification SET retry_count=retry_count WHERE id=%s', [self.id])
        self.invalidate_recordset()
        if (self.state != 'failed' or self.retry_count >= 3 or self.notification_type == 'identity_verification'
                or self.next_retry_at and fields.Datetime.now() < self.next_retry_at):
            raise ValidationError('Notification retry unavailable.')
        if self.mail_id:
            self.mail_id.sudo().write({'state': 'cancel', 'body_html': ''})
        self._service_write({'retry_count': self.retry_count + 1})
        self._queue()
        if self.waitlist_id:
            self.env['gt.bis.website.service']._audit('notification_retry', self.waitlist_id, self.offer_id)

    @api.model
    def _process(self, limit=100):
        if not self.env.su:
            raise AccessError('Internal service required.')
        now = fields.Datetime.now()
        for n in self.search([('state', '=', 'queued'), ('company_id', 'in', self.env.companies.ids)],
                order='queued_at, id', limit=min(limit, 200)):
            n = n.with_company(n.company_id)
            mail = n.mail_id
            if mail and mail.state == 'sent':
                n._record_result('sent')
            elif mail and mail.state == 'exception':
                n._record_result('failed')
            elif not mail:
                n._service_write({'state': 'unknown', 'failure_reason': 'Mail record unavailable; transmission unknown.'})
            elif not n._eligible():
                mail.sudo().write({'state': 'cancel', 'body_html': ''})
                n._service_write({'state': 'cancelled'})
        for o in self.env['gt.bis.offer'].search([('state', '=', 'active'), ('expires_at', '>', now),
                ('policy_id.reminder_enabled', '=', True), ('company_id', 'in', self.env.companies.ids),
                ('notification_ids', 'not any', [('notification_type', '=', 'expiry_reminder')])],
                order='expires_at, id', limit=min(limit, 200)):
            if o.expires_at - timedelta(hours=o.policy_id.reminder_before_expiry_hours) <= now:
                # Eligibility checked before creating any reminder outbox row.
                if not o.payment_obligation and not o.order_status_uncertain and not o.sale_order_id and not o.bucket_id.shortage_open:
                    self._prepare('expiry_reminder', offer=o)

    def _record_result(self, state):
        if not self.env.su:
            raise AccessError('Internal service required.')
        self.ensure_one()
        if self.state != 'queued':
            return
        now = fields.Datetime.now()
        values = {'state': state}
        if state == 'sent':
            values['sent_at'] = now
        else:
            values.update(failed_at=now, next_retry_at=now + timedelta(minutes=5),
                failure_reason='Odoo mail transmission failed; review server configuration. Offer deadline unchanged.')
        self._service_write(values)
        if self.offer_id and self.notification_type in ('offer_invitation', 'expiry_reminder'):
            models.Model.write(self.offer_id, {'notification_status': state,
                **({'notification_sent_at': now} if state == 'sent' else {'failure_reason': values['failure_reason']})})
            kind = ('reminder_sent' if self.notification_type == 'expiry_reminder' else 'invitation_sent') if state == 'sent' else 'invitation_failed'
            self.env['gt.bis.website.service']._audit(kind, self.waitlist_id, self.offer_id)

    @api.model
    def _cron_notifications(self):
        scheduler = self.env.ref('gt_back_in_stock_priority_offers.user_bis_scheduler')
        if self.env.uid != scheduler.id:
            raise AccessError('Restricted scheduler identity required.')
        sites = self.env['website'].sudo().search([
            ('company_id', 'in', self.env.companies.ids), ('bis_existing_enabled', '=', True)])
        if not sites:
            self.env['gt.bis.stock.bucket']._assert_production_ready()
        for site in sites:
            site._bis_existing_ready()
        self.sudo()._process()


class Mail(models.Model):
    _inherit = 'mail.mail'
    bis_notification_id = fields.Many2one('gt.bis.notification', groups='base.group_system', ondelete='set null')

    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if not self.env.su and not self.env.user.has_group('base.group_system'):
            domain &= Domain('bis_notification_id', '=', False)
        return domain

    def _send(self, *args, **kwargs):
        allowed = self.browse()
        for mail in self:
            n = mail.sudo().bis_notification_id
            if not n:
                allowed |= mail
                continue
            n = n.with_company(n.company_id)
            # Standard queue processing cannot bypass the application code gate.
            try:
                n.website_id._bis_existing_ready()
            except UserError:
                mail.sudo().write({'state': 'cancel', 'body_html': ''})
                n.sudo()._service_write({'state': 'cancelled'})
                continue
            if n.offer_id:
                n.offer_id.bucket_id.sudo().with_company(n.company_id)._lock()
            if n.mail_id != mail or not n._eligible() or (n.token_revision and n.token_revision != n.offer_id.token_digest):
                mail.sudo().write({'state': 'cancel', 'body_html': ''})
                n.sudo()._service_write({'state': 'cancelled'})
                continue
            allowed |= mail
        result = super(Mail, allowed)._send(*args, **kwargs) if allowed else True
        # Native availability templates may auto-delete a successfully sent mail.
        # Never re-read deleted native rows while applying our outbox callbacks.
        for mail in allowed.exists():
            n = mail.sudo().bis_notification_id
            if n and mail.state in ('sent', 'exception'):
                n._record_result('sent' if mail.state == 'sent' else 'failed')
                # Remove raw code/link payload after transmission outcome.
                mail.sudo().write({'body_html': ''})
        return result


class Allocation(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    def _can_release_offer_state(self, offer):
        authority=self.env.context.get('_bis_delivery_review')
        reviewed=(isinstance(authority,tuple) and len(authority)==2
            and authority[0] is DELIVERY_REVIEW_AUTHORITY and authority[1]==offer.id
            and offer.state=='exception' and offer.failure_reason==UNCONFIRMED_INVITATION_EXPIRY)
        return super()._can_release_offer_state(offer) or reviewed

    def _release_offer(self, offer, target='expired', now=None, reason=None):
        self._lock()
        offer.invalidate_recordset()
        invitation = offer.notification_ids.filtered(lambda n: n.notification_type == 'offer_invitation')[:1]
        current_transmission = offer.notification_ids.filtered(lambda n:
            n.notification_type in ('offer_invitation', 'expiry_reminder')
            and n.token_revision == offer.token_digest and n.sent_at)
        if (target == 'expired' and offer.state == 'active' and invitation and not current_transmission
                and (now or fields.Datetime.now()) >= offer.expires_at):
            offer._engine_write({'state': 'exception', 'failure_reason': UNCONFIRMED_INVITATION_EXPIRY})
            self._event('allocation_exception_detected',
                'Invitation window exhausted without confirmed Odoo transmission. Hold retained; deadline unchanged.', offer)
            return False
        had_token = bool(offer.token_digest)
        released = super()._release_offer(offer, target=target, now=now, reason=reason)
        if released and had_token:
            self.env['gt.bis.website.service']._audit('token_revoked', offer.waitlist_id, offer)
        if released and target == 'expired':
            try:
                offer.website_id._bis_existing_ready()
            except UserError:
                return released
            self.env['gt.bis.notification']._prepare('offer_expired', offer=offer)
        return released

    def _allocate(self, *args, **kwargs):
        issued = super()._allocate(*args, **kwargs)
        for offer in issued:
            try:
                self._assert_production_ready(offer.website_id)
            except UserError:
                continue
            self.env['gt.bis.notification']._prepare('offer_invitation', offer=offer)
        return issued

    def _allocate_notified(self):
        self._require_internal()
        issued = self._allocate()
        for offer in issued:
            self.env['gt.bis.notification']._prepare('offer_invitation', offer=offer)
        return issued

    def _issue_customer_offers(self):
        self._assert_production_ready()
        return self.sudo()._allocate_notified()
