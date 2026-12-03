import json
import re
from unittest.mock import patch
from datetime import timedelta

from odoo import fields
from odoo.tests import HttpCase, tagged

from .common import BisCase, BrowserCleanupMixin


@tagged('post_install', '-at_install', 'bis_phase04')
class PriorityCheckoutHttp(BrowserCleanupMixin, BisCase, HttpCase):
    def url_open(self, *args, **kwargs):
        kwargs.setdefault('timeout', 30)
        return super().url_open(*args, **kwargs)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site = cls.env['website'].search([], order='id', limit=1)
        cls.site.write({'warehouse_id': cls.wa.id, 'bis_registration_enabled': True,
                        'domain': 'https://priority-http.example.test'})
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
            response = self.url_open('/shop/payment/validate?sale_order_id=' + str(offer.sale_order_id.id))
            self.assertEqual(response.status_code, 404)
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

    def begin_purchase(self):
        self.stock()
        offer = self.offer()
        token = self.proof(offer)
        self.url_open('/priority-stock/offer/accept', data=dict(csrf_token=token))
        self.assertTrue(offer.sale_order_id)
        return offer

    def process_payment(self, offer, state):
        order = offer.sale_order_id
        provider = self.env.ref('payment.payment_provider_demo')
        provider.write({'is_live': False, 'active': True})
        tx = self.env['payment.transaction'].create(dict(provider_id=provider.id,
            payment_method_id=self.env.ref('payment_demo.payment_method_demo').id,
            amount=order.amount_total, currency_id=order.currency_id.id,
            partner_id=order.partner_invoice_id.id, operation='online_direct',
            sale_order_ids=[(6, 0, order.ids)]))
        tx.with_context(payment_safe_write=True)._process(dict(reference=tx.reference, simulated_state=state))
        tx._post_process_with_lock()
        return tx

    def test_T276_expired_experience(self):
        with self.gate():
            offer = self.begin_purchase()
            with patch.object(fields.Datetime, 'now', return_value=offer.expires_at + timedelta(seconds=1)):
                offer.bucket_id._release_offer(offer)
                page = self.url_open('/priority-stock/purchase')
                self.assertIn('This purchase offer has expired', page.text)
                page = self.url_open('/shop/checkout')
                self.assertNotIn('exclusive priority purchase allocation', page.text)

    def test_T277_pending_experience(self):
        with self.gate():
            offer = self.begin_purchase()
            tx = self.process_payment(offer, 'pending')
            page = self.url_open('/priority-stock/purchase')
        self.assertIn('Your payment is being processed', page.text)
        self.assertIn('allocation remains protected', page.text)
        self.assertTrue(offer.allocation_held)
        self.assertEqual(tx.state, 'pending')

    def test_T278_completed_experience(self):
        with self.gate():
            offer = self.begin_purchase()
            tx = self.process_payment(offer, 'done')
            page = self.url_open('/priority-stock/purchase')
        self.assertEqual(tx.state, 'done')
        self.assertEqual(offer.state, 'purchased')
        self.assertIn('Your priority purchase is complete', page.text)
        self.assertIn(offer.sale_order_id.name, page.text)

    def test_T279_stock_review_experience(self):
        with self.gate():
            offer = self.begin_purchase()
            self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -2)
            offer.bucket_id._reconcile()
            page = self.url_open('/priority-stock/purchase')
        self.assertIn('We are reviewing product availability', page.text)
        self.assertTrue(offer.allocation_held)

