import re
import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged
from .common import BisCase, BrowserCleanupMixin


@tagged('post_install', '-at_install')
class WebsiteHttp(BrowserCleanupMixin, BisCase, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site = cls.env['website'].search([], order='id', limit=1)
        cls.site.write({'warehouse_id': cls.wa.id, 'bis_registration_enabled': True})
        cls.policy.write({'website_id': cls.site.id})
        cls.product.product_tmpl_id.write({'is_published': True})

    def gate(self):
        return patch.object(type(self.env['gt.bis.stock.bucket']), '_assert_production_ready', return_value=None)

    def page(self):
        return self.url_open('/priority-stock/join?product=' + str(self.product.id))

    def csrf(self, response):
        return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)

    def test_T177_csrf(self):
        with self.gate():
            page = self.page()
            self.assertIn('Verify my email', page.text)
            for path in ('join', 'verify', 'resend', 'cancel', 'offer/exchange', 'offer/identity', 'offer/decline'):
                response = self.url_open('/priority-stock/' + path, data={'product': str(self.product.id)})
                self.assertEqual(response.status_code, 400)

    def test_T179_enumeration(self):
        with self.gate():
            token = self.csrf(self.page())
            texts = []
            for email in ('unknown@example.com', self.partner.email):
                response = self.url_open('/priority-stock/join', data=dict(product=str(self.product.id),
                    quantity='1', email=email, consent='yes', csrf_token=token))
                self.assertEqual(response.status_code, 200)
                texts.append('If this request is eligible' in response.text)
            self.assertEqual(texts, [True, True])

    def test_T182_malformed(self):
        with self.gate():
            token = self.csrf(self.page())
            for product in ('nan', '-1', '9' * 100):
                response = self.url_open('/priority-stock/join', data=dict(product=product,
                    email='a@example.com', consent='yes', quantity='1', csrf_token=token))
                self.assertEqual(response.status_code, 200)
                self.assertIn('Priority registration is unavailable', response.text)

    def test_T183_escaping(self):
        self.product.name = '<script>alert("customer")</script>'
        with self.gate():
            response = self.page()
            self.assertIn('&lt;script&gt;', response.text)
            self.assertNotIn('<script>alert', response.text)

    def test_T147_get_readonly(self):
        with self.gate():
            before = self.env['gt.bis.waitlist'].search_count([])
            for _ in range(2):
                self.assertEqual(self.url_open('/priority-stock/offer').status_code, 200)
            self.assertEqual(self.env['gt.bis.waitlist'].search_count([]), before)
            self.assertEqual(self.url_open('/priority-stock/offer/decline').status_code, 405)

    def test_T148_scanner(self):
        o = self.offer()
        raw = o._rotate_token()
        with self.gate():
            response = self.url_open('/priority-stock/offer#' + o.public_reference + '.' + raw)
            self.assertNotIn(o.waitlist_id.email, response.text)
        self.assertFalse(o.token_consumed_at)
        self.assertEqual(o.state, 'active')

    def test_T188_headers(self):
        response = self.url_open('/priority-stock/offer')
        self.assertEqual(response.headers['Cache-Control'], 'no-store, private')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertNotIn('google', response.text.lower())

    def test_native_store_disabled_gate(self):
        from lxml import html
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 2)
        page = self.url_open(self.product.website_url)
        self.assertEqual(page.status_code, 200)
        tree = html.fromstring(page.content)
        self.assertTrue(tree.xpath('//button[@name="add_to_cart"]'))
        cards = tree.xpath('//*[contains(@class,"gt_bis_product")]')
        self.assertEqual(len(cards), 1)
        self.assertIn('d-none', cards[0].get('class'))
        cart = self.url_open('/shop/cart')
        self.assertEqual(cart.status_code, 200)
        checkout = self.url_open('/shop/checkout')
        self.assertEqual(checkout.status_code, 200)
        self.assertNotIn('Priority registration is unavailable', checkout.text)

    def test_http_registration_end_to_end(self):
        with self.gate():
            token = self.csrf(self.page())
            response = self.url_open('/priority-stock/join', data=dict(product=str(self.product.id),
                quantity='1', email='http-guest@example.com', consent='yes', csrf_token=token))
            self.assertIn('Verify your email', response.text)
            challenge = self.env['gt.bis.identity.challenge'].search([('email_normalized', '=', 'http-guest@example.com')])
            self.assertEqual(challenge.state, 'pending')
            self.assertFalse(self.env['gt.bis.waitlist'].search([('email_normalized', '=', 'http-guest@example.com')]))
            n = self.env['gt.bis.notification'].search([('challenge_id', '=', challenge.id)])
            code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', n.mail_id.body_html).group(1)
            verified = self.url_open('/priority-stock/verify', data={'code': code, 'csrf_token': token})
            self.assertIn('Your waitlist registration has been confirmed', verified.text)
            waiter = self.env['gt.bis.waitlist'].search([('email_normalized', '=', 'http-guest@example.com')])
            self.assertEqual(waiter.product_id, self.product)
            self.assertEqual(waiter.state, 'waiting')

    def test_authenticated_registration(self):
        self.authenticate(self.portal.login, self.portal.login)
        self.test_http_registration_end_to_end()

    def test_http_rate_limit(self):
        with self.gate():
            token = self.csrf(self.page())
            before = self.env['gt.bis.notification'].search_count([('notification_type', '=', 'identity_verification')])
            for number in range(12):
                response = self.url_open('/priority-stock/join', data=dict(product=str(self.product.id),
                    quantity='1', email='bounded%s@example.com' % number, consent='yes', csrf_token=token))
                self.assertIn('If this request is eligible', response.text)
            after = self.env['gt.bis.notification'].search_count([('notification_type', '=', 'identity_verification')])
            self.assertEqual(after-before, 10)

    def test_cross_website_offer_http(self):
        o = self.offer()
        raw = o._rotate_token()
        self.site2.domain = 'https://other-bis.example.test'
        self.site2.bis_registration_enabled = True
        with self.gate():
            response = self.url_open('/priority-stock/verify', headers={'Host': 'other-bis.example.test'})
            token = self.csrf(response)
            response = self.url_open('/priority-stock/offer/exchange', headers={'Host': 'other-bis.example.test'},
                data={'invitation': o.public_reference + '.' + raw, 'csrf_token': token})
            self.assertIn('Offer unavailable', response.text)
            self.assertNotIn('Allocated Quantity', response.text)
            self.assertTrue(o.allocation_held)

    def test_T184_desktop(self):
        with self.gate():
            self.browser_js('/priority-stock/join?product=' + str(self.product.id), """
                if (!document.querySelector('#bis_email')) throw new Error('Email input missing');
                if (document.documentElement.scrollWidth > innerWidth) throw new Error('Overflow');
                if (!document.querySelector('label[for="bis_email"]')) throw new Error('Label missing');
                console.log('test successful');
            """, ready='Boolean(document.querySelector("#bis_email"))')

    def test_T185_mobile(self):
        self.browser_size = '390x844'
        with self.gate():
            self.browser_js('/priority-stock/join?product=' + str(self.product.id), """
                if (document.documentElement.scrollWidth > innerWidth) throw new Error('Mobile overflow');
                if (!document.querySelector('meta[name="viewport"]')) throw new Error('Viewport missing');
                console.log('test successful');
            """, ready='Boolean(document.querySelector("#bis_email"))')

    def test_browser_guest_registration(self):
        # Deterministic synthetic code only. Production randomness/digests are
        # independently exercised by the identity suite; no mailbox or success
        # response is mocked in this actual browser/HTTP journey.
        with self.gate(), patch('odoo.addons.gt_back_in_stock_priority_offers.models.bis_identity_challenge.secrets.randbelow', return_value=0):
            self.browser_js('/priority-stock/join?product=' + str(self.product.id), """
                (async () => {
                    const form = document.querySelector('form');
                    form.elements.email.value = 'browser-guest@example.com';
                    form.elements.consent.checked = true;
                    const submit = async (f) => {
                        if (!f.checkValidity()) throw new Error('Invalid browser form');
                        const response = await fetch(f.action, { method: 'POST', body: new FormData(f), credentials: 'same-origin' });
                        if (!response.ok) throw new Error('HTTP registration failed');
                        return new DOMParser().parseFromString(await response.text(), 'text/html');
                    };
                    const verification = await submit(form);
                    const codeForm = verification.querySelector('form[action="/priority-stock/verify"]');
                    if (!codeForm) throw new Error('Verification form missing');
                    codeForm.elements.code.value = '00000000';
                    const confirmed = await submit(codeForm);
                    if (!confirmed.body.textContent.includes('Your waitlist registration has been confirmed')) throw new Error('Registration not confirmed');
                    if (!confirmed.querySelector('form[action="/priority-stock/cancel"]')) throw new Error('Verified management unavailable');
                    console.log('test successful');
                })();
            """, ready='document.readyState === "complete" && Boolean(document.querySelector("#bis_email"))')
        waiter = self.env['gt.bis.waitlist'].search([('email_normalized', '=', 'browser-guest@example.com')])
        self.assertEqual(len(waiter), 1)
        self.assertEqual(waiter.product_id, self.product)
        self.assertEqual(waiter.state, 'waiting')

    def authorized_offer(self):
        o = self.offer()
        raw = o._rotate_token()
        token = self.csrf(self.page())
        self.url_open('/priority-stock/offer/exchange', data={'invitation': o.public_reference + '.' + raw, 'csrf_token': token})
        self.url_open('/priority-stock/offer/identity', data={'csrf_token': token})
        n = self.env['gt.bis.notification'].search([('offer_id', '=', False), ('challenge_id.offer_id', '=', o.id)])
        code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', n.mail_id.body_html).group(1)
        response = self.url_open('/priority-stock/verify', data={'code': code, 'csrf_token': token})
        self.assertIn('Allocated Quantity', response.text)
        self.assertNotIn('Continue to Checkout', response.text)
        return o

    def test_T187_countdown(self):
        with self.gate():
            o = self.authorized_offer()
            cookies = {'session_id': self.opener.cookies.get('session_id')}
            self.browser_js('/priority-stock/offer', """
                const timer = document.querySelector('[data-expires]');
                if (!timer || timer.textContent.includes('-')) throw new Error('Invalid countdown');
                const realNow = performance.now.bind(performance);
                performance.now = () => realNow() + 25 * 3600 * 1000;
                document.dispatchEvent(new Event('visibilitychange'));
                if (timer.textContent !== 'Offer Expired') throw new Error('Expiry boundary not rendered');
                if (document.querySelector('form button:not([disabled])')) throw new Error('Expired action enabled');
                console.log('test successful');
            """, ready='document.readyState === "complete" && Boolean(document.querySelector("[data-expires]"))', cookies=cookies)
            self.assertEqual(o.state, 'active')
            self.assertTrue(o.allocation_held)

    def test_T186_variant_selector(self):
        template = self.variant_template
        template.write({'is_published': True})
        template.attribute_line_ids.attribute_id.write({'display_type': 'select'})
        self.make_policy(product_tmpl_id=template.id)
        variants = template.product_variant_ids.sorted('id')
        self.env['stock.quant']._update_available_quantity(variants[0], self.wa.lot_stock_id, 1)
        selected = variants[1]
        ptav = selected.product_template_attribute_value_ids.id
        code = """(async () => {
            const select = document.querySelector('select.js_variant_change');
            if (!select) throw new Error('Variant selector missing');
            select.value = %s;
            select.dispatchEvent(new Event('change', { bubbles: true }));
            const wait = () => new Promise(resolve => setTimeout(resolve, 100));
            for (let i = 0; i < 100; i++) {
                const link = document.querySelector('.gt_bis_product:not(.d-none) .gt_bis_join');
                if (link && link.href.endsWith('product=%s')) {
                    console.log('test successful');
                    return;
                }
                await wait();
            }
            throw new Error('Waitlist did not update to selected variant');
        })();""" % (json.dumps(str(ptav)), selected.id)
        with self.gate():
            self.browser_js(template.website_url, code,
                ready='document.body.getAttribute("is-ready") === "true" && Boolean(document.querySelector("select.js_variant_change"))')

    def test_offer_forwarded_http(self):
        with self.gate():
            o = self.offer()
            raw = o._rotate_token()
            token = self.csrf(self.page())
            response = self.url_open('/priority-stock/offer/exchange', data={
                'invitation': o.public_reference + '.' + raw, 'csrf_token': token})
            self.assertIn('Verification Required', response.text)
            self.assertNotIn('Allocated Quantity', response.text)
            response = self.url_open('/priority-stock/offer/decline', data={'confirm': 'yes', 'csrf_token': token})
            self.assertIn('Offer unavailable', response.text)
            self.assertTrue(o.allocation_held)

    def test_offer_decline_http(self):
        with self.gate():
            o = self.authorized_offer()
            page = self.url_open('/priority-stock/offer')
            response = self.url_open('/priority-stock/offer/decline', data={
                'confirm': 'yes', 'csrf_token': self.csrf(page)})
            self.assertIn('Your priority offer has been declined', response.text)
            o.invalidate_recordset()
            self.assertEqual(o.state, 'declined')
