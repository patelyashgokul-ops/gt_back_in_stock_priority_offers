import re
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tests import tagged
from odoo.addons.base.tests.common import MockSmtplibCase
from .common import BisCase


@tagged('post_install', '-at_install')
class CustomerExperience(BisCase, MockSmtplibCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site.write({'domain': 'https://priority.example.test', 'bis_registration_enabled': True})
        cls.product.product_tmpl_id.write({'is_published': True})

    def challenge(self, email='CUSTOMER@example.com', purpose='waitlist_registration', session='synthetic-session', offer=None):
        challenge, selector = self.env['gt.bis.identity.challenge'].sudo()._issue(
            self.site, self.product, email, purpose, session, consent=True, offer=offer)
        notification = self.env['gt.bis.notification'].sudo().search([('challenge_id', '=', challenge.id)], limit=1)
        code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', notification.mail_id.body_html).group(1)
        return challenge, selector, code

    def verify(self, selector, code, purpose='waitlist_registration', session='synthetic-session', website=None):
        return self.env['gt.bis.identity.challenge'].sudo()._verify(selector, code, website or self.site, purpose, session)

    def registered(self):
        c, selector, code = self.challenge()
        self.verify(selector, code)
        return self.env['gt.bis.website.service'].sudo()._register_verified(c, self.site)

    def notification_offer(self, **kwargs):
        offer = self.offer(**kwargs)
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        n = self.env['gt.bis.notification'].sudo()._prepare('offer_invitation', offer=offer)
        return offer, n

    def test_T105_out_of_stock(self):
        self.assertEqual(self.env['gt.bis.website.service'].sudo()._scope(self.site, self.product.id)[0], self.product)

    def test_T106_available(self):
        self.env['stock.quant'].sudo()._update_available_quantity(self.product, self.wa.lot_stock_id, 2)
        self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site, self.product.id))

    def test_T107_disabled_policy(self):
        self.policy.write({'allow_waitlist': False})
        self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site, self.product.id))

    def test_T108_variant(self):
        self.variant_template.is_published = True
        self.make_policy(product_tmpl_id=self.variant_template.id)
        p = self.variant_template.product_variant_ids[-1]
        self.assertEqual(self.env['gt.bis.website.service'].sudo()._scope(self.site, p.id)[0], p)

    def test_T109_unpublished(self):
        self.product.is_published = False
        self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site, self.product.id))

    def test_T110_website(self):
        self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site2, self.product.id))

    def test_T111_service(self):
        self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site, self.service.id))

    def test_T112_gate(self):
        self.invalid(lambda: self.site._bis_ready(), UserError)

    def test_T113_guest(self):
        c, selector, code = self.challenge()
        self.assertEqual(c.state, 'pending')
        self.assertFalse(self.env['gt.bis.waitlist'].search([('email_normalized', '=', c.email_normalized)]))
        self.assertNotIn(code, c.secret_digest)

    def test_T114_authenticated(self):
        c, selector, code = self.challenge(self.partner.email)
        self.assertFalse(c.verified_at)
        self.assertTrue(self.verify(selector, code))

    def test_T115_email(self):
        self.invalid(lambda: self.env['gt.bis.identity.challenge'].sudo()._issue(self.site, self.product, 'bad', 'waitlist_registration', 's'))

    def test_T116_normalization(self):
        self.assertEqual(self.challenge()[0].email_normalized, 'customer@example.com')

    def test_T117_incorrect(self):
        c, selector, code = self.challenge()
        self.assertFalse(self.verify(selector, 'incorrect'))
        self.assertEqual(c.attempt_count, 1)

    def test_T118_expiry(self):
        c, selector, code = self.challenge()
        with patch.object(fields.Datetime, 'now', return_value=c.expires_at):
            self.assertFalse(self.verify(selector, code))

    def test_T119_attempts(self):
        c, selector, code = self.challenge()
        for _ in range(5):
            self.assertFalse(self.verify(selector, 'bad'))
        self.assertFalse(self.verify(selector, code))
        self.assertEqual(c.state, 'locked')

    def test_T120_cooldown(self):
        self.challenge()
        c, selector = self.env['gt.bis.identity.challenge'].sudo()._issue(self.site, self.product, 'customer@example.com', 'waitlist_registration', 'synthetic-session')
        self.assertFalse(c)

    def test_T121_superseded(self):
        c, selector, code = self.challenge()
        with patch.object(fields.Datetime, 'now', return_value=c.issued_at + timedelta(seconds=61)):
            self.challenge()
        self.assertFalse(self.verify(selector, code))
        self.assertEqual(c.state, 'superseded')

    def test_T122_single_use(self):
        c, selector, code = self.challenge()
        self.assertTrue(self.verify(selector, code))
        self.assertFalse(self.verify(selector, code))

    def test_T123_purpose(self):
        c, selector, code = self.challenge()
        self.assertFalse(self.verify(selector, code, purpose='offer_identity_verification'))

    def test_T124_website(self):
        c, selector, code = self.challenge()
        self.assertFalse(self.verify(selector, code, website=self.site2))

    def test_T125_company(self):
        c, selector, code = self.challenge()
        self.assertFalse(self.verify(selector, code, website=self.siteb))

    def test_T126_partner(self):
        before = self.env['res.partner'].search_count([])
        self.challenge()
        self.assertEqual(before, self.env['res.partner'].search_count([]))

    def test_T128_registration(self):
        w = self.registered()
        self.assertEqual(w.state, 'waiting')
        self.assertEqual(w.bucket_id, self.bucket)
        self.assertEqual(w.product_id, self.product)
        self.assertTrue(w.verified_at)

    def test_T129_unverified(self):
        c = self.challenge()[0]
        self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._register_verified(c, self.site), AccessError)

    def test_T130_duplicate(self):
        w = self.registered()
        with patch.object(fields.Datetime, 'now', return_value=fields.Datetime.now() + timedelta(minutes=2)):
            self.assertEqual(self.registered(), w)

    def test_T131_shared_identity(self):
        w = self.registration(email='customer@example.com', customer_identity_key='customer@example.com')
        self.assertEqual(self.registered(), w)

    def test_T132_fifo(self):
        w = self.registered()
        original = w.registered_at
        with patch.object(fields.Datetime, 'now', return_value=fields.Datetime.now() + timedelta(minutes=2)):
            self.registered()
        self.assertEqual(w.registered_at, original)

    def test_T133_quantity(self):
        for qty in ('0', '-1', '1.2', '999999', 'nan'):
            self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site, self.product.id, qty))

    def test_T134_scope(self):
        for product in ('bad', '-1', '999999999999999', True):
            self.invalid(lambda: self.env['gt.bis.website.service'].sudo()._scope(self.site, product))

    def test_T135_consent(self):
        w = self.registered()
        self.assertTrue(w.consent_at)
        self.assertEqual(w.consent_version, 'transactional-v1')

    def test_T136_cancel(self):
        w = self.registered()
        w._cancel_verified(self.site, w.customer_identity_key)
        self.assertEqual(w.state, 'cancelled')
        self.assertTrue(w.cancelled_at)

    def test_T137_cancel_ownership(self):
        w = self.registered()
        self.invalid(lambda: w._cancel_verified(self.site, 'other@example.com'), AccessError)

    def test_T138_token(self):
        o = self.offer()
        raw = o._rotate_token()
        self.assertTrue(o._check_token(raw, o.customer_identity_snapshot))
        self.assertEqual(o._authorize_customer(self.site, o.customer_identity_snapshot, o.token_digest), o)

    def test_T139_invalid(self):
        o = self.offer()
        o._rotate_token()
        self.assertFalse(o._check_token('invalid', o.customer_identity_snapshot))

    def test_T140_expired(self):
        o = self.offer()
        raw = o._rotate_token()
        with patch.object(fields.Datetime, 'now', return_value=o.expires_at):
            self.assertFalse(o._check_token(raw, o.customer_identity_snapshot))
            self.invalid(lambda: o._authorize_customer(self.site, o.customer_identity_snapshot, o.token_digest), AccessError)

    def test_T141_revoked(self):
        o = self.offer()
        raw = o._rotate_token()
        o._revoke_token()
        self.assertFalse(o._check_token(raw, o.customer_identity_snapshot))

    def test_T142_consumed(self):
        o = self.offer()
        raw = o._rotate_token()
        o._consume_token(raw, o.customer_identity_snapshot)
        self.assertFalse(o._check_token(raw, o.customer_identity_snapshot))

    def test_T143_forwarded(self):
        o = self.offer()
        o._rotate_token()
        self.invalid(lambda: o._authorize_customer(self.site, 'other@example.com', o.token_digest), AccessError)

    def test_T144_unauthorized(self):
        o = self.offer()
        o._rotate_token()
        self.invalid(lambda: o.with_user(self.portal)._authorize_customer(self.site, o.customer_identity_snapshot, 'fake'), AccessError)

    def test_T145_website(self):
        o = self.offer()
        o._rotate_token()
        self.invalid(lambda: o._authorize_customer(self.site2, o.customer_identity_snapshot, o.token_digest), AccessError)

    def test_T146_company(self):
        o = self.offer()
        o._rotate_token()
        self.invalid(lambda: o._authorize_customer(self.siteb, o.customer_identity_snapshot, o.token_digest), AccessError)

    def test_T149_idempotent(self):
        o = self.offer()
        o._rotate_token()
        for _ in range(3):
            o._authorize_customer(self.site, o.customer_identity_snapshot, o.token_digest)
        self.assertEqual(o.state, 'active')
        self.assertFalse(o.token_consumed_at)

    def test_T150_audit(self):
        o, n = self.notification_offer()
        raw = re.search(r'/priority-stock/offer#[^.]+\.([A-Za-z0-9_-]+)', n.mail_id.body_html).group(1)
        for event in self.env['gt.bis.event'].search([('offer_id', '=', o.id)]):
            self.assertNotIn(raw, str(event.read(['name', 'reason', 'message'])))
            self.assertNotIn(o.token_digest, str(event.read(['name', 'reason', 'message'])))

    def test_T151_redirect(self):
        self.site.domain = 'https://trusted.test@evil.test/path'
        self.invalid(lambda: self.site._bis_base_url())

    def test_T152_decline(self):
        o = self.offer()
        o._rotate_token()
        o._decline_verified(self.site, o.customer_identity_snapshot, o.token_digest)
        self.assertEqual(o.state, 'declined')

    def test_T153_decline_ownership(self):
        o = self.offer()
        o._rotate_token()
        self.invalid(lambda: o._decline_verified(self.site, 'other@example.com', o.token_digest), AccessError)
        self.assertTrue(o.allocation_held)

    def test_T154_release_once(self):
        o = self.offer()
        o._rotate_token()
        digest = o.token_digest
        o._decline_verified(self.site, o.customer_identity_snapshot, digest)
        self.invalid(lambda: o._decline_verified(self.site, o.customer_identity_snapshot, digest), AccessError)
        self.assertEqual(self.env['gt.bis.event'].search_count([('offer_id', '=', o.id), ('event_type', '=', 'allocation_released')]), 1)

    def test_T155_waitlist_declined(self):
        o = self.offer()
        o._rotate_token()
        o._decline_verified(self.site, o.customer_identity_snapshot, o.token_digest)
        self.assertEqual(o.waitlist_id.state, 'declined')

    def test_T156_decline_revokes(self):
        o = self.offer()
        raw = o._rotate_token()
        o._decline_verified(self.site, o.customer_identity_snapshot, o.token_digest)
        self.assertFalse(o._check_token(raw, o.customer_identity_snapshot))
        self.assertTrue(o.token_revoked_at)

    def test_T157_rotation(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        o = self.offer()
        w = self.registration(email='next@example.com', customer_identity_key='next@example.com')
        o._rotate_token()
        o._decline_verified(self.site, o.customer_identity_snapshot, o.token_digest)
        self.assertEqual(w.state, 'offered')

    def test_T158_payment_pending(self):
        o = self.offer()
        o._rotate_token()
        digest = o.token_digest
        o._transition('claimed')
        o._transition('payment_pending')
        self.invalid(lambda: o._decline_verified(self.site, o.customer_identity_snapshot, digest), AccessError)
        self.assertTrue(o.allocation_held)

    def test_T160_verification_mail(self):
        c, selector, code = self.challenge()
        n = self.env['gt.bis.notification'].search([('challenge_id', '=', c.id)])
        self.assertEqual(n.state, 'queued')
        self.assertEqual(n.mail_id.state, 'outgoing')
        self.assertIn(code, n.mail_id.body_html)

    def test_T161_confirmation(self):
        w = self.registered()
        self.assertEqual(self.env['gt.bis.notification'].search_count([('waitlist_id', '=', w.id), ('notification_type', '=', 'waitlist_confirmation')]), 1)

    def test_T162_invitation(self):
        o, n = self.notification_offer()
        self.assertIn('/priority-stock/offer#', n.mail_id.body_html)
        self.assertTrue(o.token_digest)
        self.assertFalse(o.sale_order_id)

    def test_T163_duplicate_invitation(self):
        o, n = self.notification_offer()
        self.assertEqual(self.env['gt.bis.notification']._prepare('offer_invitation', offer=o), n)

    def test_T164_branding(self):
        o, n = self.notification_offer()
        self.assertIn(self.site.name, n.mail_id.body_html)

    def test_T165_company(self):
        o, n = self.notification_offer()
        self.assertEqual(n.company_id, self.a)
        self.assertEqual(n.recipient, o.customer_identity_snapshot)

    def test_T166_trusted_domain(self):
        o, n = self.notification_offer()
        self.assertIn('https://priority.example.test/priority-stock/offer#', n.mail_id.body_html)

    def test_T167_failure(self):
        o, n = self.notification_offer()
        from odoo.addons.base.models.ir_mail_server import MailDeliveryException
        with self.mock_smtplib_connection(), patch.object(type(self.bucket), '_assert_production_ready', return_value=None), \
                patch.object(type(self.env['ir.mail_server']), 'send_email', side_effect=MailDeliveryException('Synthetic SMTP failure')):
            n.mail_id.send()
        self.assertEqual(n.state, 'failed')
        self.assertEqual(n.mail_id.state, 'exception')
        self.assertFalse(n.sent_at)

    def test_mail_sent_is_transmission_only(self):
        o, n = self.notification_offer()
        with self.mock_smtplib_connection(), patch.object(type(self.bucket), '_assert_production_ready', return_value=None):
            n.mail_id.send()
        self.assertEqual(n.state, 'sent')
        self.assertTrue(n.sent_at)
        self.assertFalse(n.mail_id.body_html)
        self.assertEqual(len(self.emails), 1)

    def test_T173_purchased_reminder(self):
        self.policy.write({'reminder_enabled': True})
        order = self.env['sale.order'].create(dict(partner_id=self.partner.id, company_id=self.a.id,
            website_id=self.site.id, warehouse_id=self.wa.id, order_line=[(0, 0, dict(
                product_id=self.product.id, product_uom_qty=1, price_unit=10))]))
        order.action_confirm()
        o = self.offer(state='purchased', allocation_held=False, sale_order_id=order.id, sale_order_line_id=order.order_line.id)
        self.env['gt.bis.notification']._process()
        self.assertFalse(self.env['gt.bis.notification'].search([('offer_id', '=', o.id), ('notification_type', '=', 'expiry_reminder')]))

    def test_T168_retry(self):
        o, n = self.notification_offer()
        deadline = o.expires_at
        n._record_result('failed')
        with patch.object(fields.Datetime, 'now', return_value=fields.Datetime.now() + timedelta(minutes=6)):
            n._retry()
        self.assertEqual(n.retry_count, 1)
        self.assertEqual(n.state, 'queued')
        self.assertEqual(o.expires_at, deadline)

    def test_T169_superseded_token(self):
        o, n = self.notification_offer()
        old = o.token_digest
        oldmail = n.mail_id
        n._record_result('failed')
        with patch.object(fields.Datetime, 'now', return_value=fields.Datetime.now() + timedelta(minutes=6)):
            n._retry()
        self.assertNotEqual(o.token_digest, old)
        self.assertEqual(oldmail.state, 'cancel')
        self.assertFalse(oldmail.body_html)

    def reminder(self, state='active', expired=False):
        self.policy.write({'reminder_enabled': True})
        now = fields.Datetime.now()
        o = self.offer(issued_at=now-timedelta(hours=23), expires_at=now+timedelta(hours=1))
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        if state != 'active':
            o._transition('claimed')
            o._transition(state)
        with patch.object(fields.Datetime, 'now', return_value=o.expires_at if expired else now):
            self.env['gt.bis.notification']._process()
        return o, self.env['gt.bis.notification'].search([('offer_id', '=', o.id), ('notification_type', '=', 'expiry_reminder')])

    def test_T170_reminder(self):
        self.assertEqual(self.reminder()[1].state, 'queued')

    def test_T171_reminder_duplicate(self):
        o, n = self.reminder()
        self.env['gt.bis.notification']._process()
        self.assertEqual(self.env['gt.bis.notification'].search_count([('offer_id', '=', o.id), ('notification_type', '=', 'expiry_reminder')]), 1)

    def test_T172_reminder_expired(self):
        self.assertFalse(self.reminder(expired=True)[1])

    def test_T174_reminder_pending(self):
        self.assertFalse(self.reminder(state='payment_pending')[1])

    def test_T175_rollback(self):
        before = self.env['mail.mail'].search_count([])
        try:
            with self.cr.savepoint():
                self.notification_offer()
                raise ValidationError('rollback fixture')
        except ValidationError:
            pass
        self.assertEqual(self.env['mail.mail'].search_count([]), before)

    def test_T176_native_isolation(self):
        native = self.env['mail.mail'].create({'subject': 'Native unrelated queue', 'email_to': 'native@example.com', 'body_html': 'test'})
        self.assertFalse(native.bis_notification_id)

    def test_T178_limits(self):
        limiter = self.env['gt.bis.rate.limit']
        self.assertTrue(limiter._take(self.site, 'test', 'identity', 2))
        self.assertTrue(limiter._take(self.site, 'test', 'identity', 2))
        self.assertFalse(limiter._take(self.site, 'test', 'identity', 2))

    def test_T180_public_access(self):
        public = self.env.ref('base.public_user')
        for model in ('gt.bis.identity.challenge', 'gt.bis.notification', 'gt.bis.rate.limit', 'gt.bis.waitlist', 'gt.bis.offer'):
            self.assertFalse(self.env[model].with_user(public).has_access('read'))

    def test_T181_portal_access(self):
        for model in ('gt.bis.identity.challenge', 'gt.bis.notification', 'gt.bis.rate.limit', 'gt.bis.waitlist', 'gt.bis.offer'):
            self.assertFalse(self.env[model].with_user(self.portal).has_access('read'))

    def test_T189_checkout_closed(self):
        self.invalid(lambda: self.bucket._issue_customer_offers(), UserError)
        o = self.offer()
        self.assertFalse(o.sale_order_id)

    def test_shared_website_registration_identity(self):
        original = self.registered()
        stamp = original.registered_at
        self.make_policy(website_id=self.site2.id)
        c, selector = self.env['gt.bis.identity.challenge']._issue(self.site2, self.product,
            'customer@example.com', 'waitlist_registration', 'second-site-session', consent=True)
        n = self.env['gt.bis.notification'].search([('challenge_id', '=', c.id)])
        code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', n.mail_id.body_html).group(1)
        self.env['gt.bis.identity.challenge']._verify(selector, code, self.site2, 'waitlist_registration', 'second-site-session')
        self.assertEqual(self.env['gt.bis.website.service']._register_verified(c, self.site2), original)
        self.assertEqual(original.registered_at, stamp)

    def test_failure_window_preserves_hold(self):
        o, n = self.notification_offer()
        n._record_result('failed')
        deadline = o.expires_at
        with patch.object(fields.Datetime, 'now', return_value=deadline):
            self.assertFalse(o.bucket_id._release_offer(o))
        self.assertEqual(o.state, 'exception')
        self.assertTrue(o.allocation_held)
        self.assertEqual(o.expires_at, deadline)

    def test_pending_review_read_only(self):
        o = self.offer()
        o._rotate_token()
        digest = o.token_digest
        o._transition('claimed')
        o._transition('payment_pending')
        with patch.object(fields.Datetime, 'now', return_value=o.expires_at):
            self.assertEqual(o._authorize_customer(self.site, o.customer_identity_snapshot, digest, action=False), o)
            self.invalid(lambda: o._acceptance_contract(self.site, o.customer_identity_snapshot, digest), AccessError)

    def test_sensitive_mail_acl(self):
        o, n = self.notification_offer()
        self.invalid(lambda: n.mail_id.with_user(self.operator).read(['body_html']), AccessError)

    def test_session_binding(self):
        c, selector, code = self.challenge()
        self.assertFalse(self.verify(selector, code, session='another-session'))

    def test_cleanup_bounded(self):
        c, selector, code = self.challenge()
        before = self.env['gt.bis.identity.challenge'].search_count([])
        before_ids = set(self.env['gt.bis.identity.challenge'].search([]).ids)
        notifications = self.env['gt.bis.notification'].search([('notification_type', '=', 'identity_verification')])
        links = {n.id: n.challenge_id.id for n in notifications}
        with patch.object(fields.Datetime, 'now', return_value=c.expires_at + timedelta(days=2)):
            self.env['gt.bis.identity.challenge']._cleanup(limit=1)
        self.assertEqual(self.env['gt.bis.identity.challenge'].search_count([]), before - 1)
        deleted_ids = before_ids - set(self.env['gt.bis.identity.challenge'].search([]).ids)
        scrubbed = notifications.filtered(lambda n: links[n.id] in deleted_ids)
        self.assertTrue(scrubbed)
        self.assertTrue(all(n.recipient == 'erased@example.invalid' for n in scrubbed))

    def test_offer_publication_revalidated(self):
        o = self.offer()
        o._rotate_token()
        self.product.is_published = False
        self.invalid(lambda: o._authorize_customer(self.site, o.customer_identity_snapshot, o.token_digest))
        self.invalid(lambda: self.env['gt.bis.notification']._prepare('offer_invitation', offer=o))

    def test_company_b_mail_context(self):
        self.siteb.domain = 'https://company-b.example.test'
        self.b.email = 'store-b@example.com'
        policy = self.make_policy(company_id=self.b.id, website_id=self.siteb.id)
        env = self.env['gt.bis.website.service'].with_company(self.b).env
        bucket = env['gt.bis.stock.bucket']._get_or_create(self.b, self.wb, self.product)
        waiter = env['gt.bis.waitlist'].create(dict(company_id=self.b.id, website_id=self.siteb.id,
            warehouse_id=self.wb.id, policy_id=policy.id, bucket_id=bucket.id, product_id=self.product.id,
            email='company-b-customer@example.com', customer_identity_key='company-b-customer@example.com',
            verified_at=fields.Datetime.now(), consent_at=fields.Datetime.now(), state='waiting'))
        o = self.offer(waitlist=waiter)
        env['stock.quant']._update_available_quantity(self.product, self.wb.lot_stock_id, 1)
        n = env['gt.bis.notification']._prepare('offer_invitation', offer=o)
        self.assertEqual(n.company_id, self.b)
        self.assertIn('store-b@example.com', n.mail_id.email_from)
        self.assertIn(self.siteb.name, n.mail_id.body_html)
        self.assertIn('https://company-b.example.test/', n.mail_id.body_html)
        with self.mock_smtplib_connection(), patch.object(type(self.bucket), '_assert_production_ready', return_value=None):
            n.mail_id.send()
        self.assertEqual(n.state, 'sent')

    def test_reminder_batch_progress(self):
        self.policy.write({'reminder_enabled': True})
        now = fields.Datetime.now()
        offers = self.env['gt.bis.offer']
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 3)
        for number in range(3):
            email = 'reminder%s@example.com' % number
            waiter = self.registration(email=email, customer_identity_key=email)
            offers |= self.offer(waitlist=waiter, issued_at=now-timedelta(hours=23), expires_at=now+timedelta(hours=1))
        for _ in range(3):
            self.env['gt.bis.notification']._process(limit=1)
        self.assertEqual(self.env['gt.bis.notification'].search_count([
            ('offer_id', 'in', offers.ids), ('notification_type', '=', 'expiry_reminder')]), 3)

    def test_invitation_revalidates_current_stock(self):
        o, n = self.notification_offer()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -1)
        self.assertFalse(n._eligible())

    def test_failed_rotated_reminder_preserves_hold(self):
        self.policy.write({'reminder_enabled': True})
        o, invitation = self.notification_offer()
        with self.mock_smtplib_connection(), patch.object(type(self.bucket), '_assert_production_ready', return_value=None):
            invitation.mail_id.send()
        self.assertTrue(invitation.sent_at)
        deadline = o.expires_at
        with patch.object(fields.Datetime, 'now', return_value=deadline - timedelta(hours=1)):
            reminder = self.env['gt.bis.notification']._prepare('expiry_reminder', offer=o)
            reminder._record_result('failed')
        self.assertNotEqual(invitation.token_revision, o.token_digest)
        with patch.object(fields.Datetime, 'now', return_value=deadline):
            self.assertFalse(o.bucket_id._release_offer(o))
        self.assertEqual(o.state, 'exception')
        self.assertTrue(o.allocation_held)
        self.assertEqual(o.expires_at, deadline)
