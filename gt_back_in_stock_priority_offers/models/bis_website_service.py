"""Scope resolution and customer operations. All entry points are private."""
import hmac
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError, UserError


class Website(models.Model):
    _inherit = 'website'

    bis_registration_enabled = fields.Boolean(default=False, groups='gt_back_in_stock_priority_offers.group_manager')

    def _bis_ready(self):
        self.ensure_one()
        self.env['gt.bis.stock.bucket']._assert_production_ready(self)
        if not self.sudo().bis_registration_enabled:
            raise UserError('Priority registration is unavailable.')

    def _bis_base_url(self):
        self.ensure_one()
        # Deliberately never use request Host or web.base.url fallback.
        domain = self.sudo().domain or ''
        parsed = urlsplit(domain)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
            raise ValidationError('Configure a trusted HTTPS website domain.')
        return domain.rstrip('/')


class Waitlist(models.Model):
    _inherit = 'gt.bis.waitlist'

    cancelled_at = fields.Datetime(readonly=True)
    consent_version = fields.Char(readonly=True)

    def _cancel_verified(self, website, identity):
        self.ensure_one()
        self.bucket_id._require_internal()
        self.bucket_id._lock()
        self.invalidate_recordset()
        if self.website_id != website or self.company_id != website.company_id or self.customer_identity_key != identity:
            raise AccessError('Registration unavailable.')
        if self.state != 'waiting' or self.offer_ids.filtered('allocation_held'):
            raise ValidationError('Use the authorized offer workflow for outstanding offers.')
        super(Waitlist, self)._service_write({'state': 'cancelled', 'cancellation_reason': 'Verified customer withdrawal'})
        # Identity and FIFO remain immutable; add only lifecycle evidence.
        models.Model.write(self, {'cancelled_at': fields.Datetime.now()})
        self.env['gt.bis.website.service']._audit('registration_cancelled', self)
        self.env['gt.bis.notification']._prepare('waitlist_cancelled', waitlist=self)
        return True


class Offer(models.Model):
    _inherit = 'gt.bis.offer'

    public_reference = fields.Char(copy=False, groups='base.group_system', index=True)
    _public_reference_unique = models.Constraint('UNIQUE(public_reference)', 'Offer reference already exists.')
    notification_status = fields.Selection(selection_add=[('queued', 'Queued'), ('unknown', 'Transmission unknown')],
        ondelete={'queued': 'set default', 'unknown': 'set default'})
    notification_ids = fields.One2many('gt.bis.notification', 'offer_id')
    token_valid = fields.Boolean(compute='_compute_token_valid')
    invitation_queued_at = fields.Datetime(compute='_compute_notification_info')
    notification_retry_count = fields.Integer(compute='_compute_notification_info')
    reminder_status = fields.Char(compute='_compute_notification_info')

    @api.private
    def init(self):
        super().init()
        # Field defaults during schema upgrades can be evaluated once for many
        # historical rows. Backfill separately without touching FIFO/snapshots.
        self.env.cr.execute('''SELECT id FROM gt_bis_offer WHERE public_reference IS NULL
            OR public_reference IN (SELECT public_reference FROM gt_bis_offer
                GROUP BY public_reference HAVING count(*) > 1)''')
        for (offer_id,) in self.env.cr.fetchall():
            self.env.cr.execute('UPDATE gt_bis_offer SET public_reference=%s WHERE id=%s',
                                [secrets.token_urlsafe(24), offer_id])

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError('Internal service required.')
        vals_list = [dict(vals, public_reference=secrets.token_urlsafe(24),
                         name=vals.get('name') or self.env['ir.sequence'].next_by_code('gt.bis.offer') or 'Priority Offer')
                     for vals in vals_list]
        return super().create(vals_list)

    def _compute_notification_info(self):
        for offer in self:
            invitations = offer.notification_ids.filtered(lambda n: n.notification_type == 'offer_invitation')
            offer.invitation_queued_at = invitations[:1].queued_at
            offer.notification_retry_count = sum(invitations.mapped('retry_count'))
            offer.reminder_status = offer.notification_ids.filtered(lambda n: n.notification_type == 'expiry_reminder')[:1].state or 'not_queued'

    def _compute_token_valid(self):
        for offer in self:
            elevated = offer.sudo()
            offer.token_valid = bool(elevated.token_digest and not elevated.token_revoked_at
                and not elevated.token_consumed_at and offer.state == 'active' and offer.expires_at > fields.Datetime.now())

    def _authorize_customer(self, website, identity, digest, action=True):
        self.ensure_one()
        self.bucket_id._require_internal()
        if (self.website_id != website or self.company_id != website.company_id
                or self.customer_identity_snapshot != identity or not self.token_digest
                or not isinstance(digest, str) or not hmac.compare_digest(self.token_digest, digest)
                or self.token_revoked_at or self.token_consumed_at
                or self.state not in (('active',) if action else ('active', 'claimed', 'payment_pending', 'exception'))
                or (fields.Datetime.now() >= self.expires_at and self.state not in ('payment_pending', 'exception'))
                or not self.allocation_held):
            raise AccessError('Offer unavailable.')
        self._check_scope()
        product, policy, bucket = self.env['gt.bis.website.service']._scope(
            website, self.product_id.id, self.allocated_qty, require_out=False, lock=False, existing_offer=True)
        if policy != self.policy_id or bucket != self.bucket_id:
            raise AccessError('Offer scope unavailable.')
        return self

    def _acceptance_contract(self, website, identity, digest):
        """Read-only validation foundation; creates no cart and consumes nothing."""
        self.bucket_id._lock()
        self._authorize_customer(website, identity, digest)
        self.policy_id._validate()
        stock = self.bucket_id._availability()
        if stock['shortage'] or self.payment_obligation or self.order_status_uncertain or self.sale_order_id:
            raise ValidationError('Availability requires review.')
        return dict(product=self.product_id, quantity=self.allocated_qty, offer=self)

    def _decline_verified(self, website, identity, digest):
        self.bucket_id._lock()
        self._authorize_customer(website, identity, digest, action=False)
        if self.state not in ('active', 'claimed'):
            raise AccessError('An unresolved purchase obligation prevents decline.')
        if not self.bucket_id._release_offer(self, 'declined'):
            raise ValidationError('This offer requires order or payment review.')
        self.env['gt.bis.notification']._prepare('offer_declined', offer=self)
        self.bucket_id._allocate_notified()
        return True

    def _token_scope(self, raw):
        return hashlib.sha256(('%s:%s:%s' % (
            self.company_id.id, self.bucket_id.id, super()._token_scope(raw))).encode()).hexdigest()

    def _rotate_token(self):
        self.bucket_id._lock()
        return super()._rotate_token()

    def _revoke_token(self):
        self.bucket_id._lock()
        result = super()._revoke_token()
        self.env['gt.bis.website.service']._audit('token_revoked', self.waitlist_id, self)
        return result


class Service(models.AbstractModel):
    _name = 'gt.bis.website.service'
    _description = 'Scoped priority customer service'

    @api.model
    def _scope(self, website, product_id, quantity=1, require_out=True, lock=True, existing_offer=False):
        if not self.env.su:
            raise AccessError('Internal service required.')
        if isinstance(product_id, bool) or not str(product_id).isdigit() or len(str(product_id)) > 12:
            raise ValidationError('Invalid selection.')
        if not str(quantity).isdigit() or not 1 <= int(quantity) <= 100:
            raise ValidationError('Invalid quantity.')
        product = self.env['product.product'].browse(int(product_id)).exists()
        if not product or not product.active:
            raise ValidationError('Product unavailable.')
        template = product.product_tmpl_id.with_context(website_id=website.id)
        if (not template.is_published or template.website_id and template.website_id != website
                or not product.sale_ok or product.company_id and product.company_id != website.company_id
                or not template._is_combination_possible(product.product_template_attribute_value_ids)):
            raise ValidationError('Product unavailable.')
        domain = [('website_id', '=', website.id),
            ('company_id', '=', website.company_id.id), ('product_tmpl_id', '=', template.id),
            ('active', '=', True)]
        if not existing_offer:
            domain.append(('allow_waitlist', '=', True))
        policy = self.env['gt.bis.policy'].search(domain, limit=1)
        if not policy or int(quantity) > policy.offer_quantity:
            raise ValidationError('Priority registration unavailable.')
        policy._validate()
        if lock:
            bucket = self.env['gt.bis.stock.bucket']._get_or_create(website.company_id, website.warehouse_id, product)
        else:
            bucket = self.env['gt.bis.stock.bucket'].search([('company_id', '=', website.company_id.id),
                ('warehouse_id', '=', website.warehouse_id.id), ('product_id', '=', product.id)], limit=1)
        available = bucket._availability()['allocatable'] if bucket else website._get_product_available_qty(product)
        if require_out and available >= 1:
            raise ValidationError('Product is currently available.')
        return product, policy, bucket

    @api.model
    def _register_verified(self, challenge, website):
        if not self.env.su:
            raise AccessError('Internal service required.')
        if (challenge.state != 'consumed' or not challenge.verified_at
                or challenge.purpose != 'waitlist_registration' or challenge.website_id != website
                or challenge.company_id != website.company_id or not challenge.consent_at):
            raise AccessError('Verified consent required.')
        product, policy, bucket = self._scope(website, challenge.product_id.id, challenge.requested_qty)
        existing = self.env['gt.bis.waitlist'].search([('bucket_id', '=', bucket.id),
            ('customer_identity_key', '=', challenge.email_normalized), ('state', 'in', ('waiting', 'offered'))], limit=1)
        if existing:
            return existing
        # Bucket lock serializes duplicate registrations across websites/workers.
        # One challenge cannot create a second registration even after withdrawal.
        if self.env['gt.bis.notification'].search_count([('challenge_id', '=', challenge.id),
                ('notification_type', '=', 'waitlist_confirmation')]):
            raise AccessError('Verification already used.')
        now = fields.Datetime.now()
        waiter = self.env['gt.bis.waitlist'].create(dict(company_id=website.company_id.id,
            website_id=website.id, warehouse_id=website.warehouse_id.id, product_id=product.id,
            policy_id=policy.id, bucket_id=bucket.id, email=challenge.email_normalized,
            customer_identity_key=challenge.email_normalized, requested_qty=challenge.requested_qty,
            registered_at=now, verified_at=challenge.verified_at, consent_at=challenge.consent_at,
            consent_version='transactional-v1', state='waiting'))
        self._audit('identity_verified', waiter)
        self._audit('waitlist_registered', waiter)
        self.env['gt.bis.notification']._prepare('waitlist_confirmation', waitlist=waiter, challenge=challenge)
        return waiter

    @api.model
    def _audit(self, kind, waiter, offer=None):
        if not self.env.su:
            raise AccessError('Internal service required.')
        return self.env['gt.bis.event'].create(dict(name=kind, event_type=kind,
            company_id=waiter.company_id.id, website_id=waiter.website_id.id,
            bucket_id=waiter.bucket_id.id, waitlist_id=waiter.id,
            offer_id=offer.id if offer else False, actor_id=self.env.uid, actor_type='user',
            reason='Scoped priority customer service.'))


class Event(models.Model):
    _inherit = 'gt.bis.event'
    event_type = fields.Selection(selection_add=[(s, s.replace('_', ' ').title()) for s in (
        'identity_verified', 'waitlist_registered', 'registration_cancelled', 'invitation_queued',
        'invitation_sent', 'invitation_failed', 'reminder_queued', 'reminder_sent',
        'offer_access_authorized', 'token_revoked', 'notification_retry')], ondelete={s: 'cascade' for s in (
        'identity_verified', 'waitlist_registered', 'registration_cancelled', 'invitation_queued',
        'invitation_sent', 'invitation_failed', 'reminder_queued', 'reminder_sent',
        'offer_access_authorized', 'token_revoked', 'notification_retry')})
