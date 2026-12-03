"""Narrow email proof; never creates a partner or authenticates an account."""
import hashlib
import hmac
import secrets
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import email_normalize


class RateLimit(models.Model):
    _name = 'gt.bis.rate.limit'
    _inherit = 'gt.bis.protected'
    _description = 'Temporary priority abuse counter'

    key = fields.Char(required=True, index=True)
    window = fields.Integer(required=True)
    count = fields.Integer(default=0)
    expires_at = fields.Datetime(required=True, index=True)
    _key_unique = models.Constraint('UNIQUE(key, "window")', 'Counter already exists.')

    @api.model
    def _take(self, website, category, identity, limit=5, seconds=900):
        if not self.env.su:
            raise AccessError('Internal service required.')
        now = fields.Datetime.now()
        configured = self.env['ir.config_parameter'].sudo().get_int('gt_bis.rate_' + category, limit)
        limit = min(max(configured, 1), limit)
        window = int(now.timestamp()) // seconds
        key = self.env['gt.bis.identity.challenge']._digest(
            '%s:%s:%s' % (website.id, category, identity))
        # Conflicting repeatable-read writers raise serialization errors, handled
        # by Odoo's whole-request transaction retry. No process-local counters.
        self.env.cr.execute('''INSERT INTO gt_bis_rate_limit (key, "window", count, expires_at)
            VALUES (%s,%s,1,%s) ON CONFLICT (key, "window") DO UPDATE
            SET count=gt_bis_rate_limit.count+1 RETURNING count''',
            [key, window, now + timedelta(seconds=seconds * 2)])
        return self.env.cr.fetchone()[0] <= limit


class Challenge(models.Model):
    _name = 'gt.bis.identity.challenge'
    _inherit = 'gt.bis.protected'
    _description = 'Restricted priority identity proof'

    company_id = fields.Many2one('res.company', required=True)
    website_id = fields.Many2one('website', required=True)
    product_id = fields.Many2one('product.product', required=True)
    offer_id = fields.Many2one('gt.bis.offer')
    email_normalized = fields.Char(required=True)
    purpose = fields.Selection([('waitlist_registration', 'Registration'),
                               ('offer_identity_verification', 'Offer identity')], required=True)
    selector = fields.Char(required=True, index=True, groups='base.group_system')
    secret_digest = fields.Char(required=True, groups='base.group_system')
    session_digest = fields.Char(required=True, groups='base.group_system')
    issued_at = fields.Datetime(required=True)
    expires_at = fields.Datetime(required=True, index=True)
    resend_available_at = fields.Datetime(required=True)
    attempt_count = fields.Integer(default=0)
    maximum_attempts = fields.Integer(default=5)
    verified_at = fields.Datetime()
    consumed_at = fields.Datetime()
    requested_qty = fields.Integer(default=1)
    consent_at = fields.Datetime()
    state = fields.Selection([(s, s.title()) for s in
                             ('pending', 'consumed', 'superseded', 'locked', 'expired')], default='pending')
    _selector_unique = models.Constraint('UNIQUE(selector)', 'Challenge already exists.')

    @api.model
    def _digest(self, value):
        if not self.env.su:
            raise AccessError('Internal service required.')
        key = self.env['ir.config_parameter'].sudo().get_str('database.secret')
        if not key:
            raise ValidationError('Database secret must be configured.')
        return hmac.new(key.encode(), value.encode(), hashlib.sha256).hexdigest()

    @api.model
    def _issue(self, website, product, email, purpose, session, quantity=1, consent=False, offer=None):
        if not self.env.su:
            raise AccessError('Internal service required.')
        normalized = email_normalize(email) if isinstance(email, str) and len(email) <= 254 else False
        if not normalized or purpose not in dict(self._fields['purpose'].selection):
            raise ValidationError('Valid email and purpose required.')
        if not session or len(session) > 128 or website.company_id not in self.env.companies:
            raise AccessError('Invalid verification scope.')
        if purpose == 'offer_identity_verification' and (not offer or offer.website_id != website
                or offer.company_id != website.company_id or offer.product_id != product
                or offer.customer_identity_snapshot != normalized):
            raise AccessError('Invalid verification scope.')
        if not self.env['gt.bis.rate.limit']._take(website, 'global', 'all', 200):
            return self.browse(), None
        if not self.env['gt.bis.rate.limit']._take(website, 'session', session, 10):
            return self.browse(), None
        if not self.env['gt.bis.rate.limit']._take(website, 'email', normalized):
            return self.browse(), None
        now = fields.Datetime.now()
        sd = self._digest(session)
        previous = self.search([('website_id', '=', website.id), ('email_normalized', '=', normalized),
            ('purpose', '=', purpose), ('session_digest', '=', sd), ('state', '=', 'pending')], limit=10)
        if any(c.resend_available_at > now for c in previous):
            return self.browse(), None
        previous._service_write({'state': 'superseded'})
        selector, code = secrets.token_urlsafe(32), '%08d' % secrets.randbelow(100000000)
        record = self.create(dict(company_id=website.company_id.id, website_id=website.id,
            product_id=product.id, offer_id=offer.id if offer else False,
            email_normalized=normalized, purpose=purpose, selector=selector,
            session_digest=sd, secret_digest=self._digest(selector + ':' + code),
            issued_at=now, expires_at=now + timedelta(minutes=15),
            resend_available_at=now + timedelta(seconds=60), requested_qty=quantity,
            consent_at=now if consent else False))
        self.env['gt.bis.notification']._prepare('identity_verification', challenge=record, code=code)
        return record, selector

    @api.model
    def _verify(self, selector, code, website, purpose, session):
        if not self.env.su:
            raise AccessError('Internal service required.')
        if not isinstance(selector, str) or len(selector) > 64 or not isinstance(code, str) or len(code) > 32:
            return self.browse()
        if not self.env['gt.bis.rate.limit']._take(website, 'verify_global', 'all', 1000):
            return self.browse()
        if not self.env['gt.bis.rate.limit']._take(website, 'verify', session, 20):
            return self.browse()
        challenge = self.search([('selector', '=', selector), ('website_id', '=', website.id),
            ('company_id', '=', website.company_id.id), ('purpose', '=', purpose),
            ('session_digest', '=', self._digest(session))], limit=1)
        if not challenge:
            return challenge
        # A write, rather than only a row lock, forces stale concurrent readers
        # to retry the transaction before they can consume the same proof.
        self.env.cr.execute('UPDATE gt_bis_identity_challenge SET attempt_count=attempt_count+1 WHERE id=%s', [challenge.id])
        challenge.invalidate_recordset()
        now = fields.Datetime.now()
        if challenge.state != 'pending':
            return self.browse()
        if now >= challenge.expires_at:
            challenge._service_write({'state': 'expired'})
            return self.browse()
        if challenge.attempt_count > challenge.maximum_attempts:
            challenge._service_write({'state': 'locked'})
            return self.browse()
        if not hmac.compare_digest(challenge.secret_digest, self._digest(selector + ':' + code)):
            if challenge.attempt_count >= challenge.maximum_attempts:
                challenge._service_write({'state': 'locked'})
            return self.browse()
        challenge._service_write({'state': 'consumed', 'verified_at': now, 'consumed_at': now})
        return challenge

    @api.model
    def _cleanup(self, limit=200):
        if not self.env.su:
            raise AccessError('Internal service required.')
        now = fields.Datetime.now()
        notifications = self.env['gt.bis.notification'].search([
            ('queued_at', '<', now - timedelta(days=1)), ('mail_id', '!=', False)],
            order='queued_at, id', limit=min(limit, 500))
        for notification in notifications:
            mail = notification.mail_id.sudo()
            if mail.state == 'outgoing':
                mail.write({'state': 'cancel'})
                notification._service_write({'state': 'cancelled'})
            # Native message records are unlinked with the outbound mail. No
            # business/chatter link exists; status evidence stays in the outbox.
            mail.unlink()
        self.env['gt.bis.waitlist']._expire_unverified(limit=limit)
        # Challenges are temporary proof data; notification rows retain sanitized
        # business evidence. Deleting a proof cannot remove waitlist/audit history.
        for model, domain in [('gt.bis.identity.challenge', [('expires_at', '<', now - timedelta(days=1))]),
                              ('gt.bis.rate.limit', [('expires_at', '<', now)])]:
            records = self.env[model].search(domain, limit=min(limit, 500))
            if model == 'gt.bis.identity.challenge':
                self.env['gt.bis.notification'].search([
                    ('challenge_id', 'in', records.ids),
                    ('notification_type', '=', 'identity_verification'),
                ])._service_write({'recipient': 'erased@example.invalid'})
            models.Model.unlink(records)
