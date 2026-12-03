import re
from unittest.mock import patch

from odoo.tests import HttpCase, tagged
from .common import BisCase


@tagged('post_install', '-at_install')
class WebsiteHttp(BisCase, HttpCase):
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

    def test_T184_desktop(self):
        with self.gate():
            self.browser_js('/priority-stock/join?product=' + str(self.product.id), """
                if (!document.querySelector('#bis_email')) throw new Error('Email input missing');
                if (document.documentElement.scrollWidth > innerWidth) throw new Error('Overflow');
                if (!document.querySelector('label[for="bis_email"]')) throw new Error('Label missing');
                console.log('test successful');
            """, ready='document.querySelector("#bis_email")')

    def test_T185_mobile(self):
        self.browser_size = '390x844'
        with self.gate():
            self.browser_js('/priority-stock/join?product=' + str(self.product.id), """
                if (document.documentElement.scrollWidth > innerWidth) throw new Error('Mobile overflow');
                if (!document.querySelector('meta[name="viewport"]')) throw new Error('Viewport missing');
                console.log('test successful');
            """, ready='document.querySelector("#bis_email")')
