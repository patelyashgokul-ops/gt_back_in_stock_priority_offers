"""Actual inventory, native isolated payment and supported test-time rotation."""
from datetime import timedelta
import json
from pathlib import Path
import re
from unittest.mock import patch
from odoo import fields, models
from odoo.tests import HttpCase, tagged
from odoo.addons.base.tests.common import MockSmtplibCase
from .common import BisCase, BrowserCleanupMixin
from .test_priority_checkout import PriorityCheckoutCase


@tagged('post_install', '-at_install', 'bis_reporting', 'bis_sales_demo')
class SalesDemonstration(BrowserCleanupMixin, BisCase, HttpCase, MockSmtplibCase):
    payment = PriorityCheckoutCase.payment
    process = PriorityCheckoutCase.process

    def accept(self, offer):
        if not offer.token_digest:
            offer._rotate_token()
        order = self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, offer.partner_id, {})
        return offer, order

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        color = cls.env['product.attribute'].create({'name':'Demo Color'})
        size = cls.env['product.attribute'].create({'name':'Demo Size'})
        black = cls.env['product.attribute.value'].create({'attribute_id':color.id,'name':'Black'})
        size9 = cls.env['product.attribute.value'].create({'attribute_id':size.id,'name':'Size 9'})
        template = cls.env['product.template'].create({'name':'Limited Edition Sneakers', 'list_price':99,
            'type':'consu','is_storable':True,'allow_out_of_stock_order':False,'is_published':True,
            'taxes_id':[(5,0,0)], 'attribute_line_ids':[
                (0,0,dict(attribute_id=color.id,value_ids=[(6,0,black.ids)])),
                (0,0,dict(attribute_id=size.id,value_ids=[(6,0,size9.ids)]))]})
        cls.product = template.product_variant_id
        cls.policy.product_tmpl_id = template
        cls.bucket = cls.env['gt.bis.stock.bucket'].create(dict(company_id=cls.a.id,
            warehouse_id=cls.wa.id,product_id=cls.product.id))
        cls.site.domain = 'https://limited-edition.example.test'
        cls.site.name = 'Limited Edition Retail [DEMO]'
        cls.site.bis_registration_enabled = True
        cls.provider = cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'is_live': False, 'active': True, 'company_id': cls.a.id})
        cls.method = cls.env.ref('payment_demo.payment_method_demo')

    def test_T365_complete_sales_demonstration(self):
        with patch.object(type(self.bucket), '_assert_production_ready', return_value=None):
            self._run_release_demo()

    def _run_release_demo(self):
        waiters = self.env['gt.bis.waitlist']
        for letter in 'ABCDE':
            email = 'customer-%s@example.invalid' % letter.lower()
            partner = self.env['res.partner'].create(dict(name='Demo Customer '+letter, email=email))
            session = 'release-demo-'+letter
            challenge, selector = self.env['gt.bis.identity.challenge']._issue(
                self.site, self.product, email, 'waitlist_registration', session, consent=True)
            mail = self.env['gt.bis.notification'].search([('challenge_id','=',challenge.id)],limit=1).mail_id
            code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', mail.body_html).group(1)
            verified = self.env['gt.bis.identity.challenge']._verify(
                selector, code, self.site, 'waitlist_registration', session)
            self.assertEqual(verified, challenge)
            waiter = self.env['gt.bis.website.service']._register_verified(verified, self.site)
            self.assertEqual(self.env['gt.bis.website.service']._register_verified(verified, self.site), waiter)
            # Same one-time binding used by the verified guest checkout controller.
            models.Model.write(waiter, {'partner_id': partner.id})
            waiters |= waiter
        self.assertEqual(self.bucket._availability()['free'], 0)
        self.assertEqual(len(self.bucket._eligible_waiters()), 5)
        receipt = self.env['stock.picking'].create({
            'picking_type_id': self.wa.in_type_id.id,
            'location_id': self.env.ref('stock.stock_location_suppliers').id,
            'location_dest_id': self.wa.lot_stock_id.id,
            'move_ids': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 2,
                'uom_id': self.product.uom_id.id,
                'location_id': self.env.ref('stock.stock_location_suppliers').id,
                'location_dest_id': self.wa.lot_stock_id.id})],
        })
        receipt.action_confirm()
        self.assertEqual(self.bucket._availability()['allocatable'], 0)
        self.assertFalse(self.bucket._allocate(), 'Unreceived stock must not allocate')
        receipt.move_ids.write({'quantity': 2, 'picked': True})
        receipt.button_validate()
        self.assertEqual(receipt.state, 'done')
        self.assertEqual(self.bucket._availability()['free'], 2)
        offers = self.bucket._allocate_notified()
        self.assertEqual(offers.waitlist_id, waiters[:2])
        self.assertEqual(waiters.mapped('state'), ['offered', 'offered', 'waiting', 'waiting', 'waiting'])
        self.assertEqual(self.bucket._availability()['allocatable'], 0)
        self.assertEqual(self.site._get_product_available_qty(self.product), 0)
        invitations = self.env['gt.bis.notification'].search([
            ('offer_id','in',offers.ids),('notification_type','=','offer_invitation')])
        self.assertEqual(len(invitations), 2)
        for invitation in invitations:
            self.assertEqual(invitation.recipient, invitation.offer_id.customer_identity_snapshot)
            self.assertIn('Limited Edition Sneakers', invitation.mail_id.body_html)
            self.assertIn('/priority-stock/offer#', invitation.mail_id.body_html)
            self.assertEqual(invitation.offer_id.expires_at-invitation.offer_id.issued_at, timedelta(hours=24))
        with self.mock_smtplib_connection():
            invitations.mail_id.send()
        self.assertEqual(invitations.mapped('state'), ['sent', 'sent'])
        first, order = self.accept(offers[0])
        self.process(self.payment(order))
        self.assertEqual(first.state, 'purchased')
        self.assertFalse(first.token_digest)
        self.assertTrue(first.token_consumed_at)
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
            action = self.env.ref('gt_back_in_stock_priority_offers.action_dashboard')
            self.browser_js('/odoo/action-%s' % action.id, """
                (async () => {
                    const root = document.querySelector('.gt_bis_dashboard');
                    const period = root.querySelector('select[name=period]');
                    period.value = 'all';
                    period.dispatchEvent(new Event('change', {bubbles:true}));
                    root.querySelector('form').dispatchEvent(new Event('submit', {bubbles:true,cancelable:true}));
                    await new Promise(resolve => setTimeout(resolve, 250));
                    for (let i=0;i<100 && root.getAttribute('aria-busy')!=='false';i++)
                        await new Promise(resolve => setTimeout(resolve,100));
                    for (const [key, value] of Object.entries({purchased:'1',expired:'1',active:'1',waiting:'2'})) {
                        if (root.querySelector(`[data-kpi=${key}] strong`).textContent.trim() !== value)
                            throw new Error('Demo KPI mismatch: '+key);
                    }
                    console.log('test successful');
                })();
            """, ready="Boolean(document.querySelector('.gt_bis_dashboard [data-kpi=waiting]'))",
                login=self.operator.login, timeout=90)
            output = Path(__file__).resolve().parents[1]/'.test/release'
            output.mkdir(parents=True, exist_ok=True)
            (output/'demo_result.json').write_text(json.dumps({
                'database': self.env.cr.dbname,
                'receipt_state': receipt.state,
                'verified_registrations': len(waiters),
                'invitations_transmitted_to_mock_smtp': len(invitations.filtered(lambda n:n.state=='sent')),
                'completed': counts['purchased'], 'expired': counts['expired'],
                'active': counts['active'], 'waiting': counts['waiting'],
                'logical_units': self.bucket._availability()['holds'],
                'availability': self.bucket._availability(),
                'order_state': order.state,
                'native_moves': order.order_line.move_ids.read(['state','product_uom_qty','quantity']),
                'authorization_consumed': bool(first.token_consumed_at and not first.token_digest),
                'browser_dashboard_verified': True,
                'external_smtp_or_gateway_used': False,
            }, indent=2, default=str), encoding='utf-8')
