import json
import re
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from .common import BisCase


@tagged('post_install', '-at_install', 'bis_phase04')
class PriorityCheckoutHttp(BisCase, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site = cls.env['website'].search([], order='id', limit=1)
        cls.site.write({'warehouse_id': cls.wa.id, 'bis_registration_enabled': True})
        cls.policy.website_id = cls.site
        cls.product.is_published = True
        cls.service.is_published = True

    def gate(self):
        return patch.object(type(self.env['gt.bis.stock.bucket']), '_assert_production_ready', return_value=None)

    def csrf(self, page):
        return re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)

    def proof(self, offer):
        raw = offer._rotate_token()
        page = self.url_open('/priority-stock/offer')
        token = self.csrf(page)
        page = self.url_open('/priority-stock/offer/exchange', data=dict(csrf_token=token,
            invitation=offer.public_reference + '.' + raw))
        self.assertIn('Verification Required', page.text)
        page = self.url_open('/priority-stock/offer/identity', data=dict(csrf_token=token))
        challenge = self.env['gt.bis.identity.challenge'].search([('offer_id', '=', offer.id)], order='id desc', limit=1)
        notification = self.env['gt.bis.notification'].search([('challenge_id', '=', challenge.id)])
        code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', notification.mail_id.body_html).group(1)
        page = self.url_open('/priority-stock/verify', data=dict(csrf_token=token, code=code))
        self.assertIn('Continue to Checkout', page.text)
        return token

    def stock(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 2)

    def test_T272_guest_checkout(self):
        self.stock()
        offer = self.offer()
        with self.gate():
            token = self.proof(offer)
            self.assertEqual(offer.state, 'active')
            page = self.url_open('/priority-stock/offer/accept', data=dict(csrf_token=token))
            self.assertEqual(page.status_code, 200)
            self.assertIn('exclusive priority', page.text)
            self.assertEqual(offer.state, 'claimed')
            first = offer.sale_order_id
            self.url_open('/priority-stock/offer/accept', data=dict(csrf_token=token))
            self.assertEqual(offer.sale_order_id, first)

    def test_T273_authenticated_checkout(self):
        self.portal.partner_id.email = self.partner.email
        self.partner = self.portal.partner_id
        self.authenticate(self.portal.login, self.portal.login)
        self.test_T272_guest_checkout()

    def test_T193_ordinary_cart_preserved(self):
        self.stock()
        result = self.url_open('/shop/cart/add', data=json.dumps(dict(jsonrpc='2.0', method='call',
            params=dict(product_template_id=self.service.product_tmpl_id.id, product_id=self.service.id, quantity=1))),
            headers={'Content-Type': 'application/json'}).json()
        self.assertNotIn('error', result)
        ordinary = self.env['sale.order'].search([('website_id', '=', self.site.id),
            ('order_line.product_id', '=', self.service.id)], order='id desc', limit=1)
        self.assertTrue(ordinary)
        offer = self.offer()
        with self.gate():
            token = self.proof(offer)
            self.url_open('/priority-stock/offer/accept', data=dict(csrf_token=token))
            self.assertNotEqual(offer.sale_order_id, ordinary)
            self.assertEqual(ordinary.order_line.product_id, self.service)
            self.url_open('/priority-stock/ordinary-cart', data=dict(csrf_token=token))
            self.assertEqual(ordinary.state, 'draft')
            self.assertEqual(offer.state, 'claimed')

    def test_T226_browser_cannot_complete_payment(self):
        self.stock(); offer = self.offer()
        with self.gate():
            token = self.proof(offer)
            self.url_open('/priority-stock/offer/accept', data=dict(csrf_token=token))
            self.url_open('/shop/payment/validate?sale_order_id=' + str(offer.sale_order_id.id))
        self.assertNotEqual(offer.state, 'purchased')
        self.assertNotEqual(offer.sale_order_id.state, 'sale')

    def test_acceptance_post_and_csrf(self):
        self.assertEqual(self.url_open('/priority-stock/offer/accept').status_code, 405)
        self.assertEqual(self.url_open('/priority-stock/offer/accept', data={'invalid': 'request'}).status_code, 400)

    def test_T274_mobile_offer_action(self):
        # Odoo's real Chromium harness; no HTTP response is replaced.
        with self.gate():
            self.browser_js('/priority-stock/offer', """
                window.resizeTo(390, 844);
                const form = document.querySelector('#bis_exchange');
                if (!form || document.documentElement.scrollWidth > window.innerWidth + 1) {
                    throw new Error('Priority offer layout is unavailable or overflows');
                }
                console.log('test successful');
            """, ready="!!document.querySelector('#bis_exchange')")

