"""Actual inventory, native isolated payment and supported test-time rotation."""
from datetime import timedelta
from unittest.mock import patch
from odoo import fields
from odoo.tests import tagged
from .common import BisCase
from .test_priority_checkout import PriorityCheckoutCase


@tagged('post_install', '-at_install', 'bis_reporting', 'bis_sales_demo')
class SalesDemonstration(BisCase):
    payment = PriorityCheckoutCase.payment
    process = PriorityCheckoutCase.process

    def accept(self, offer):
        offer._rotate_token()
        order = self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, offer.partner_id, {})
        return offer, order

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product.write({'name': 'Limited Edition Sneakers — Black / Size 9', 'list_price': 99,
            'is_published': True, 'taxes_id': [(5, 0, 0)]})
        cls.site.domain = 'https://limited-edition.example.test'
        cls.provider = cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'is_live': False, 'active': True, 'company_id': cls.a.id})
        cls.method = cls.env.ref('payment_demo.payment_method_demo')

    def test_T365_complete_sales_demonstration(self):
        waiters = self.env['gt.bis.waitlist']
        for letter in 'ABCDE':
            email = 'customer-%s@example.invalid' % letter.lower()
            partner = self.env['res.partner'].create(dict(name='Demo Customer '+letter, email=email))
            waiters |= self.registration(email=email, customer_identity_key=email, partner_id=partner.id)
        self.assertEqual(self.bucket._availability()['free'], 0)
        self.assertEqual(len(self.bucket._eligible_waiters()), 5)
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 2)
        offers = self.bucket._allocate()
        self.assertEqual(offers.waitlist_id, waiters[:2])
        self.assertEqual(waiters.mapped('state'), ['offered', 'offered', 'waiting', 'waiting', 'waiting'])
        self.assertEqual(self.bucket._availability()['allocatable'], 0)
        self.assertEqual(self.site._get_product_available_qty(self.product), 0)
        first, order = self.accept(offers[0])
        self.process(self.payment(order))
        self.assertEqual(first.state, 'purchased')
        self.assertEqual(order.state, 'sale')
        self.assertEqual(order.order_line.move_ids.product_uom_qty, 1)
        with patch.object(fields.Datetime, 'now', return_value=offers[1].expires_at+timedelta(seconds=1)):
            self.assertEqual(self.bucket._expire(), 1)
            rotated = self.bucket._allocate()
            self.assertEqual(rotated.waitlist_id, waiters[2])
            self.assertEqual(offers[1].state, 'expired')
            self.assertEqual(waiters[3:].mapped('state'), ['waiting', 'waiting'])
            data = self.env['gt.bis.dashboard'].with_user(self.operator).get_dashboard({'website_id':self.site.id, 'period':'all'})
            counts = {c['key']: c['value'] for c in data['cards']}
            self.assertEqual((counts['purchased'], counts['expired'], counts['active'], counts['waiting']), (1, 1, 1, 2))
            self.assertEqual(counts['holds'], '1 Units')
            self.assertEqual(self.bucket._availability()['holds'], 1)
            self.assertEqual(self.bucket._availability()['shortage'], 0)
            self.assertEqual(self.env['gt.bis.offer'].search_count([('bucket_id','=',self.bucket.id)]), 3)
            events = self.env['gt.bis.event'].search([('bucket_id','=',self.bucket.id)])
            self.assertEqual(len(events.filtered(lambda e:e.event_type=='purchase_completed')), 1)
            self.assertEqual(len(events.filtered(lambda e:e.event_type=='offer_expired')), 1)
