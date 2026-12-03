"""Mandatory remaining Phase 4 cases: native browser, gateway and inventory."""
import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from odoo import fields, models
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tests import HttpCase, tagged
from odoo.addons.base.tests.common import MockSmtplibCase

from .common import BisCase, BrowserCleanupMixin
from .test_priority_checkout import PriorityCheckoutCase
from .test_priority_checkout_http import PriorityCheckoutHttp


@tagged('post_install', '-at_install', 'bis_completion')
class CompletionModels(BisCase, MockSmtplibCase):
    accept = PriorityCheckoutCase.accept
    ordinary_order = PriorityCheckoutCase.ordinary_order
    payment = PriorityCheckoutCase.payment
    process = PriorityCheckoutCase.process

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site.domain = 'https://completion.example.test'
        cls.product.write({'list_price': 25, 'is_published': True, 'taxes_id': [(5, 0, 0)]})
        cls.provider = cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'is_live': False, 'active': True})
        cls.method = cls.env.ref('payment_demo.payment_method_demo')

    def setUp(self):
        super().setUp()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 10)

    def test_T237_partial_priority_reservation(self):
        self.policy.offer_quantity = 2
        offer = self.offer(self.registration(requested_qty=2), allocated_qty=2)
        offer, order = self.accept(offer)
        self.process(self.payment(order))
        moves = order.order_line.move_ids
        moves._do_unreserve()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -9)
        moves._action_assign()
        state = self.bucket._availability()
        self.assertEqual(sum(moves.move_line_ids.mapped('quantity_product_uom')), 1)
        self.assertEqual(state['free'], 0)
        self.assertEqual(state['commitments'], 1)
        self.assertEqual(state['holds'], 0)
        self.assertEqual(state['shortage'], 1)
        self.assertEqual(offer.state, 'purchased')

    def test_T242_refund_without_return(self):
        offer, order = self.accept()
        tx = self.payment(order); self.process(tx)
        for move in order.order_line.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        order.picking_ids.button_validate()
        self.assertEqual(order.order_line.filtered(lambda l: not l.is_delivery).qty_delivered, 1)
        before = self.bucket._availability()
        refund = tx._refund()
        refund.with_context(payment_safe_write=True)._process(dict(reference=refund.reference, simulated_state='done'))
        (refund | tx)._post_process_with_lock()
        after = self.bucket._availability()
        self.assertEqual(refund.state, 'done')
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(after['free'], before['free'])
        self.assertEqual(after['allocatable'], before['allocatable'])

    def test_calculated_totals_cannot_fabricate_free_purchase(self):
        offer, order = self.accept()
        self.invalid(lambda: order.write({'amount_total': 0}), AccessError)
        self.invalid(lambda: order.order_line.write({'price_total': 0}), AccessError)
        self.invalid(lambda: order.order_line.write({'qty_delivered': 1}), AccessError)
        self.assertEqual(order.amount_total, 25)
        self.invalid(lambda: order.action_confirm())

    def test_confirmed_ordinary_demand_cannot_bypass_checkout(self):
        order = self.ordinary_order(1)
        self.process(self.payment(order))
        self.assertEqual(order.state, 'sale')
        self.invalid(lambda: order.order_line.write({'product_uom_qty': 10}), AccessError)
        self.invalid(lambda: self.env['sale.order.line'].create(dict(order_id=order.id,
            product_id=self.product.id, product_uom_qty=10)), AccessError)
        manual = self.env['sale.order'].create(dict(partner_id=self.partner.id,
            warehouse_id=self.wa.id, order_line=[(0, 0, dict(product_id=self.product.id, product_uom_qty=1))]))
        manual.action_confirm()
        manual.order_line.product_uom_qty = 2
        self.assertEqual(manual.order_line.product_uom_qty, 2)

    def test_client_context_cannot_fabricate_payment_success(self):
        offer, order = self.accept()
        self.invalid(lambda: self.payment(order, state='done'), AccessError)
        tx = self.payment(order)
        self.invalid(lambda: tx.with_context(payment_safe_write=True).write({'state': 'done'}), AccessError)
        self.assertEqual(tx.state, 'draft')
        self.assertTrue(offer.allocation_held)
        self.process(tx)
        self.assertEqual(offer.state, 'purchased')

    def test_native_delivery_cannot_fabricate_free_purchase(self):
        carrier = self.env['delivery.carrier'].create(dict(name='Verified fixed delivery',
            product_id=self.service.id, delivery_type='fixed', fixed_price=5, website_id=self.site.id))
        offer, order = self.accept()
        self.invalid(lambda: self.env['sale.order.line'].create(dict(order_id=order.id,
            product_id=self.service.id, is_delivery=True, product_uom_qty=1, price_unit=-25)), AccessError)
        self.invalid(lambda: order.set_delivery_line(carrier, -25), AccessError)
        order._set_delivery_method(carrier)
        delivery = order.order_line.filtered('is_delivery')
        self.assertEqual(len(delivery), 1)
        self.assertEqual(delivery.price_unit, 5)
        self.invalid(lambda: delivery.unlink(), AccessError)
        tx = self.payment(order)
        self.invalid(lambda: order._remove_delivery_line())
        self.process(tx)
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(tx.amount, order.amount_total)

    def test_T271_native_outbound_notifications(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -9)
        offer = self.offer()
        notification = self.env['product.stock.notification'].create(dict(
            partner_id=self.partner.id, website_id=self.site.id, product_id=self.product.id))
        with patch.object(type(self.env['ir.cron']), '_commit_progress', return_value=60), self.mock_smtplib_connection():
            self.product._send_availability_email()
            self.assertTrue(notification.exists())
            self.assertEqual(len(self.emails), 0)
            self.policy.write({'allow_waitlist': False})
            self.product._send_availability_email()
            self.assertTrue(notification.exists())
            self.bucket._release_offer(offer, 'declined')
            self.product._send_availability_email()
            self.assertFalse(notification.exists())
            self.assertEqual(len(self.emails), 1)
            self.policy.active = False
            self.env['product.stock.notification'].create(dict(partner_id=self.partner.id,
                website_id=self.site.id, product_id=self.product.id))
            self.product._send_availability_email()
            self.assertEqual(len(self.emails), 2)

    def hosted_provider(self):
        provider = self.env.ref('payment.payment_provider_buckaroo')
        provider.write(dict(active=True, is_live=True, is_published=True,
            buckaroo_website_key='synthetic-website', buckaroo_secret_key=secrets.token_urlsafe(32)))
        return provider

    def test_T269_operational_activation(self):
        self.invalid(lambda: self.site.with_user(self.manager).action_bis_enable())
        provider = self.hosted_provider()
        self.site.bis_payment_provider_id = provider
        self.a.email = 'store@example.test'
        self.env['ir.mail_server'].create(dict(name='Isolated SMTP', smtp_host='127.0.0.1', smtp_port=2525))
        self.site.with_user(self.manager).action_bis_enable()
        self.assertTrue(self.site.bis_production_enabled)
        self.policy.automation_enabled = True
        self.assertTrue(self.policy.automation_enabled)
        offer, order = self.accept()
        self.invalid(lambda: self.payment(order))  # Demo cannot satisfy production payment.
        self.site.with_user(self.manager).action_bis_disable()
        self.assertFalse(self.site.bis_production_enabled)
        self.assertFalse(self.policy.automation_enabled)
        self.assertFalse(self.policy.allow_waitlist)
        self.assertTrue(offer.allocation_held)
        self.assertTrue(self.site._bis_existing_ready())
        self.invalid(lambda: self.site.write({'bis_production_enabled': True}), AccessError)
        self.invalid(lambda: self.env['website'].create(dict(name='Forged activation',
            bis_production_enabled=True, bis_existing_enabled=True)), AccessError)


@tagged('post_install', '-at_install', 'bis_completion')
class CompletionHttp(BrowserCleanupMixin, BisCase, HttpCase):
    gate = PriorityCheckoutHttp.gate
    csrf = PriorityCheckoutHttp.csrf
    proof = PriorityCheckoutHttp.proof
    stock = PriorityCheckoutHttp.stock
    begin_purchase = PriorityCheckoutHttp.begin_purchase
    process_payment = PriorityCheckoutHttp.process_payment

    def url_open(self, *args, **kwargs):
        kwargs.setdefault('timeout', 30)
        return super().url_open(*args, **kwargs)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site = cls.env['website'].search([], order='id', limit=1)
        cls.site.write({'warehouse_id': cls.wa.id, 'bis_registration_enabled': True,
                        'domain': 'https://browser-completion.example.test'})
        cls.policy.website_id = cls.site
        cls.product.write({'is_published': True, 'list_price': 25, 'taxes_id': [(5, 0, 0)]})
        cls.service.is_published = True
        cls.carrier = cls.env['delivery.carrier'].create(dict(name='Local fixed shipping',
            delivery_type='fixed', product_id=cls.service.id, fixed_price=0, website_id=cls.site.id))
        provider = cls.env.ref('payment.payment_provider_demo')
        provider.write({'active': True, 'is_live': False, 'is_published': True})

    def customer_address(self):
        self.partner.write(dict(name='Verified checkout customer', street='1 Test Road', city='Brussels',
            zip='1000', country_id=self.env.ref('base.be').id, phone='+3225550100'))

    def full_purchase(self, authenticated=False, mobile=False, address=True):
        if authenticated:
            self.portal.partner_id.email = self.partner.email
            self.partner = self.portal.partner_id
            self.authenticate(self.portal.login, self.portal.login)
        if address:
            self.customer_address()
        self.stock()
        offer = self.offer()
        with self.gate():
            token = self.proof(offer)
            response = self.url_open('/priority-stock/offer/accept', data={'csrf_token': token})
            self.assertEqual(response.status_code, 200)
            order = offer.sale_order_id
            if address:
                self.assertTrue(order.carrier_id)
            cookies = {c.name: c.value for c in self.opener.cookies}
            self.browser_size = '390x844' if mobile else '1280x900'
            # Hand the existing verified HTTP session to Chromium. HttpCase's
            # automatic authenticate() otherwise deletes that session before
            # installing the supplied cookies, destroying the cart and proof.
            self.session = None
            self.start_tour('/shop/checkout', 'bis_priority_purchase' if address else 'bis_guest_address_purchase', cookies=cookies)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'purchased')
        self.assertTrue(offer.token_consumed_at)
        self.assertEqual(len(order.transaction_ids), 1)
        self.assertEqual(order.transaction_ids.state, 'done')

    def test_T272_guest_full_checkout(self):
        self.full_purchase()

    def test_T273_authenticated_full_checkout(self):
        self.full_purchase(authenticated=True)

    def test_T274_mobile_full_checkout(self):
        self.full_purchase(mobile=True)

    def test_guest_native_address_creation(self):
        self.full_purchase(address=False)

    def status_in_browser(self, message):
        cookies = {c.name: c.value for c in self.opener.cookies}
        self.session = None
        self.browser_js('/priority-stock/purchase',
            "if (!document.body.innerText.includes(" + json.dumps(message) + ")) {"
            "throw new Error('Incorrect customer status'); } console.log('test successful');",
            ready="document.readyState === 'complete'", cookies=cookies)

    def test_T276_expired_browser(self):
        with self.gate():
            offer = self.begin_purchase()
            with patch.object(fields.Datetime, 'now', return_value=offer.expires_at + timedelta(seconds=1)):
                offer.bucket_id._release_offer(offer)
                self.status_in_browser('This purchase offer has expired')

    def test_T277_pending_browser(self):
        with self.gate():
            offer = self.begin_purchase()
            self.process_payment(offer, 'pending')
            self.status_in_browser('Your payment is being processed')
        self.assertTrue(offer.allocation_held)

    def test_T279_shortage_browser(self):
        with self.gate():
            offer = self.begin_purchase()
            self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -2)
            offer.bucket_id._reconcile()
            self.status_in_browser('We are reviewing product availability')
        self.assertTrue(offer.allocation_held)

    def test_T208_buy_now_protection(self):
        self.stock(); self.offer(allocated_qty=1)
        result = self.url_open('/shop/cart/add', data=json.dumps(dict(jsonrpc='2.0', method='call',
            params=dict(product_template_id=self.product.product_tmpl_id.id, product_id=self.product.id,
                        quantity=2, buy_now=True))), headers={'Content-Type': 'application/json'}).json()
        order = self.env['sale.order'].search([('website_id', '=', self.site.id),
            ('order_line.product_id', '=', self.product.id)], order='id desc', limit=1)
        self.assertLessEqual(sum(order.order_line.mapped('product_uom_qty')), 1)
        self.assertNotIn('error', result)

    def test_T209_express_protection(self):
        self.stock()
        self.url_open('/shop/cart/add', data=json.dumps(dict(jsonrpc='2.0', method='call',
            params=dict(product_template_id=self.product.product_tmpl_id.id,
                        product_id=self.product.id, quantity=2))), headers={'Content-Type': 'application/json'})
        offer = self.offer()
        result = self.url_open('/shop/express_checkout', data=json.dumps(dict(jsonrpc='2.0', method='call',
            params=dict(billing_address={'name': 'Guest', 'email': 'guest@example.test', 'country_code': 'BE'}))),
            headers={'Content-Type': 'application/json'}).json()
        self.assertIn('error', result)
        self.assertTrue(offer.allocation_held)
        self.assertFalse(self.env['payment.transaction'].search([('sale_order_ids.website_id', '=', self.site.id)]))

    def test_T275_unrelated_native_checkout(self):
        self.partner = self.portal.partner_id
        self.customer_address()
        self.authenticate(self.portal.login, self.portal.login)
        plain = self.env['product.product'].create(dict(name='Unrelated physical item', type='consu',
            is_storable=True, is_published=True, list_price=12, taxes_id=[(5, 0, 0)], allow_out_of_stock_order=False))
        self.env['stock.quant']._update_available_quantity(plain, self.wa.lot_stock_id, 1)
        self.url_open('/shop/cart/add', data=json.dumps(dict(jsonrpc='2.0', method='call',
            params=dict(product_template_id=plain.product_tmpl_id.id, product_id=plain.id, quantity=1))),
            headers={'Content-Type': 'application/json'})
        self.url_open('/shop/checkout')
        order = self.env['sale.order'].search([('website_id', '=', self.site.id),
            ('order_line.product_id', '=', plain.id)], order='id desc', limit=1)
        self.assertTrue(order)
        self.assertFalse(order._bis_buckets())
        cookies = {c.name: c.value for c in self.opener.cookies}
        self.session = None
        self.start_tour('/shop/checkout', 'bis_ordinary_purchase', cookies=cookies)
        self.assertEqual(order.state, 'sale')
        self.assertFalse(order.gt_bis_offer_id)
        self.assertEqual(order.transaction_ids.state, 'done')
        self.assertTrue(order.order_line.move_ids)

