"""Phase 5 business assertions, with native isolated payment/stock fixtures."""
from datetime import datetime, timedelta
import json
from unittest.mock import patch

from odoo import fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import BisCase
from .test_priority_checkout import PriorityCheckoutCase


@tagged('post_install', '-at_install', 'bis_reporting')
class ReportingCase(BisCase):
    payment = PriorityCheckoutCase.payment
    process = PriorityCheckoutCase.process

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product.write({'list_price': 25, 'is_published': True, 'taxes_id': [(5, 0, 0)]})
        cls.site.domain = 'https://reporting.example.test'
        cls.provider = cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'is_live': False, 'active': True, 'company_id': cls.a.id})
        cls.method = cls.env.ref('payment_demo.payment_method_demo')
        cls.financial = cls.manager.copy({'login': 'bis_financial', 'group_ids': [(4, cls.env.ref('gt_back_in_stock_priority_offers.group_financial_reporting').id), (4, cls.env.ref('sales_team.group_sale_manager').id)]})

    def setUp(self):
        super().setUp()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 10)

    def dashboard(self, user=None, **filters):
        filters.setdefault('website_id', self.site.id)
        return self.env['gt.bis.dashboard'].with_user(user or self.operator).get_dashboard(filters)

    def cards(self, **filters):
        return {c['key']: c for c in self.dashboard(**filters)['cards']}

    def customer(self, index, **kw):
        email = 'reporting-%s@example.invalid' % index
        partner = self.env['res.partner'].create(dict(name='Synthetic reporting customer %s' % index, email=email))
        return self.registration(email=email, customer_identity_key=email, partner_id=partner.id, **kw)

    def accept(self, offer=None):
        offer = offer or self.offer()
        offer._rotate_token()
        order = self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, offer.partner_id, {})
        return offer, order

    def complete(self, index=0):
        offer, order = self.accept(self.offer(self.customer(index)))
        self.process(self.payment(order))
        self.assertEqual(offer.state, 'purchased')
        return offer, order

    def test_T280_T289_authorized_empty(self):
        data = self.dashboard()
        self.assertEqual(len(data['cards']), 9)  # financial card intentionally absent
        self.assertTrue(all(c['value'] in (0, '0', 'N/A') for c in data['cards']))
        self.assertEqual(data['cohort']['conversion'], None)
        self.assertFalse(data['events'])

    def test_T281_T349_T350_access(self):
        for user in (self.ordinary, self.portal, self.env.ref('base.public_user')):
            with self.assertRaises(AccessError):
                self.dashboard(user=user)
            with self.assertRaises(AccessError):
                self.env['gt.bis.dashboard'].with_user(user).get_filter_options()

    def test_T282_T348_company_filter(self):
        self.customer(1)
        self.assertEqual(self.cards(company_id=self.a.id)['waiting']['value'], 1)
        with self.assertRaises(AccessError):
            self.dashboard(company_id=self.b.id)

    def test_T283_T285_scope_filters(self):
        self.customer(1)
        self.assertEqual(self.cards(website_id=self.site2.id)['waiting']['value'], 0)
        self.assertEqual(self.cards(warehouse_id=self.wa2.id)['waiting']['value'], 0)
        self.assertEqual(self.cards(product_id=self.variant_template.product_variant_ids[0].id)['waiting']['value'], 0)
        self.assertEqual(self.cards(product_tmpl_id=self.product.product_tmpl_id.id)['waiting']['value'], 1)

    def test_T286_T288_snapshot_dates(self):
        self.customer(1, registered_at=fields.Datetime.now()-timedelta(days=200))
        self.offer(self.customer(2), issued_at=fields.Datetime.now()-timedelta(days=100), expires_at=fields.Datetime.now()-timedelta(days=99))
        data = self.dashboard(period='today')
        self.assertEqual(next(c['value'] for c in data['cards'] if c['key']=='waiting'), 1)
        self.assertEqual(data['cohort']['unresolved'], 0)

    def test_T287_invalid_filter_inputs(self):
        for filters in ({'model': 'res.users'}, {'company_id': '1'}, {'product_id': [1]}, {'period': 'bogus'},
                        {'period': 'custom', 'date_from': '2026-03-10', 'date_to': '2026-03-01'}):
            with self.assertRaises((ValidationError, AccessError)):
                self.dashboard(**filters)

    def test_T290_T291_registration_identity_counts(self):
        self.customer(1)
        other = self.make_policy(website_id=self.site3.id)
        bucket = self.env['gt.bis.stock.bucket'].sudo().create(dict(company_id=self.a.id, warehouse_id=self.wa2.id, product_id=self.product.id))
        self.customer(1, policy_id=other.id, website_id=self.site3.id, warehouse_id=self.wa2.id, bucket_id=bucket.id)
        data = self.env['gt.bis.dashboard'].with_user(self.operator).get_dashboard({'product_id':self.product.id})
        self.assertEqual(next(c['value'] for c in data['cards'] if c['key']=='waiting'), 2)
        self.assertEqual(data['unique_customers'], 1)

    def test_T292_T293_T296_expiry_eligibility(self):
        self.offer(self.customer(1))
        old = fields.Datetime.now()-timedelta(days=2)
        self.offer(self.customer(2), issued_at=old, expires_at=old+timedelta(days=1))
        cards = self.cards()
        self.assertEqual(cards['active']['value'], 1)
        self.assertEqual(cards['expiring']['value'], 1)
        self.assertEqual(cards['expired']['value'], 0)

    def test_T294_T295_hold_overlap(self):
        offer, order = self.complete()
        state = self.bucket._availability()
        self.assertEqual(state['holds'], 0)
        self.assertEqual(self.bucket._report_hold_quantities(offer)[self.bucket.id], 0)
        self.assertEqual(self.cards()['holds']['value'], '0')

    def test_T297_pending_snapshot_includes_old(self):
        offer, order = self.accept(self.offer(self.customer(1)))
        self.process(self.payment(order), 'pending')
        with patch.object(fields.Datetime, 'now', return_value=offer.expires_at+timedelta(days=100)):
            cards = self.cards(period='today')
            self.assertEqual(cards['pending']['value'], 1)
            self.assertEqual(cards['active']['value'], 0)
            self.assertEqual(cards['expiring']['value'], 0)

    def test_T298_T311_completed_sales(self):
        offer, order = self.complete()
        data = self.dashboard(user=self.financial)
        self.assertEqual(next(c['value'] for c in data['cards'] if c['key']=='purchased'), 1)
        self.assertEqual(data['sales']['original'][0]['amount'], order.order_line.price_subtotal)
        self.assertEqual(data['sales']['companies'][0]['amount'], 25)
        report = self.env['gt.bis.sales.report'].with_user(self.financial).search([('offer_id','=',offer.id)])
        self.assertEqual(len(report), 1)
        self.assertEqual(report.untaxed_value, 25)

    def test_T299_terminal_expiry(self):
        offer = self.offer(self.customer(1))
        with patch.object(fields.Datetime, 'now', return_value=offer.expires_at+timedelta(seconds=1)):
            self.bucket._expire()
            self.assertEqual(self.cards(period='all')['expired']['value'], 1)

    def test_T301_T310_conversion_counts(self):
        self.complete(1)
        declined = self.offer(self.customer(2)); declined._transition('declined')
        cancelled = self.offer(self.customer(3)); cancelled._transition('cancelled')
        self.offer(self.customer(4))
        offer, order = self.accept(self.offer(self.customer(5)))
        self.process(self.payment(order), 'pending')
        data = self.dashboard()
        self.assertEqual(data['cohort'], dict(purchased=1, resolved=3, unresolved=2, conversion=33.33))
        counts = self.env['gt.bis.offer']._read_group([('website_id','=',self.site.id)], ['website_id'], ['purchased_count:sum','resolved_count:sum'])
        self.assertEqual(counts[0][1:], (1, 3))

    def test_T304_unresolved_terminal_payment(self):
        offer = self.offer(self.customer(1)); offer._transition('cancelled')
        offer._payment_exception('Synthetic late payment review', 'late_payment')
        data = self.dashboard()
        self.assertEqual(data['cohort']['resolved'], 0)
        self.assertEqual(data['cohort']['unresolved'], 1)

    def test_T306_T308_later_cohort_resolution(self):
        offer = self.offer(self.customer(1))
        before = self.dashboard()
        self.assertIsNone(before['cohort']['conversion'])
        self.complete(2)
        after = self.dashboard()
        self.assertEqual(after['cohort']['conversion'], 100)
        self.assertEqual(after['cohort']['unresolved'], 1)
        offer._transition('declined')
        self.assertEqual(self.dashboard()['cohort']['conversion'], 50)

    def test_T307_issuance_cohort(self):
        old = fields.Datetime.now()-timedelta(days=60)
        offer = self.offer(self.customer(1), issued_at=old, expires_at=old+timedelta(days=1))
        self.bucket._expire()
        self.assertEqual(self.dashboard()['cohort']['resolved'], 0)
        self.assertEqual(self.dashboard(period='all')['cohort']['resolved'], 1)

    def test_T312_T314_no_uncompleted_sales(self):
        offer, order = self.accept(self.offer(self.customer(1)))
        tx = self.payment(order)
        self.assertFalse(self.dashboard(user=self.financial)['sales']['original'])
        self.process(tx, 'pending')
        self.assertFalse(self.dashboard(user=self.financial)['sales']['original'])
        self.process(tx, 'error')
        self.assertFalse(self.dashboard(user=self.financial)['sales']['original'])

    def test_T315_T318_native_discount_delivery(self):
        carrier = self.env['delivery.carrier'].create(dict(name='Reporting delivery', product_id=self.service.id, delivery_type='fixed', fixed_price=7, website_id=self.site.id))
        offer, order = self.accept(self.offer(self.customer(1)))
        order._set_delivery_method(carrier)
        self.process(self.payment(order))
        self.assertEqual(order.amount_untaxed, 32)
        self.assertEqual(self.dashboard(user=self.financial)['sales']['original'][0]['amount'], 25)
        self.assertEqual(self.env['gt.bis.sales.report'].with_user(self.financial).search_count([('offer_id','=',offer.id)]), 1)

    def test_T319_T320_cancellation_history(self):
        offer, order = self.complete()
        order.action_cancel()
        data = self.dashboard(user=self.financial)
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(next(c['value'] for c in data['cards'] if c['key']=='purchased'), 1)
        self.assertFalse(data['sales']['original'])
        report = self.env['gt.bis.sales.report'].with_user(self.financial).search([('offer_id','=',offer.id)])
        self.assertEqual(report.untaxed_value, 0)
        self.assertEqual(report.purchased_count, 1)

    def foreign_purchase(self, currency):
        pricelist = self.env['product.pricelist'].create(dict(name='Synthetic historical currency pricing',
            currency_id=currency.id, item_ids=[(0,0,dict(applied_on='1_product',
                product_tmpl_id=self.product.product_tmpl_id.id, compute_price='fixed', fixed_price=100))]))
        offer = self.offer(self.customer('foreign')); offer._rotate_token()
        order = self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, offer.partner_id, {'pricelist_id':pricelist.id})
        self.process(self.payment(order))
        return offer, order

    def test_T321_T322_historical_currency(self):
        currency = self.env['res.currency'].create(dict(name='XTS', symbol='T', rounding=0.01))
        yesterday = fields.Date.today()-timedelta(days=1)
        self.env['res.currency.rate'].create([
            dict(currency_id=currency.id, company_id=self.a.id, name=yesterday, rate=0.5),
            dict(currency_id=self.a.currency_id.id, company_id=self.a.id, name=yesterday, rate=1),
            dict(currency_id=currency.id, company_id=self.a.id, name=fields.Date.today()+timedelta(days=1), rate=0.25)])
        offer, order = self.foreign_purchase(currency)
        data = self.dashboard(user=self.financial)['sales']
        self.assertEqual(data['original'][0]['currency_id'], currency.id)
        self.assertEqual(data['original'][0]['amount'], 100)
        self.assertEqual(data['companies'][0]['amount'], 200)
        self.assertFalse(data['missing_rate_companies'])

    def test_T323_missing_rate_explicit(self):
        currency = self.env['res.currency'].create(dict(name='XTS', symbol='T', rounding=0.01))
        self.foreign_purchase(currency)
        data = self.dashboard(user=self.financial)['sales']
        self.assertEqual(data['original'][0]['amount'], 100)
        self.assertEqual(data['missing_rate_companies'], [self.a.display_name])
        self.assertFalse(data['companies'])

    def test_T316_native_pricelist_discount(self):
        pricelist = self.env['product.pricelist'].create(dict(name='Reporting native discount',
            currency_id=self.a.currency_id.id, item_ids=[(0,0,dict(applied_on='1_product',
                product_tmpl_id=self.product.product_tmpl_id.id, compute_price='discount', price_discount=20))]))
        offer = self.offer(self.customer('discount')); offer._rotate_token()
        order = self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, offer.partner_id, {'pricelist_id':pricelist.id})
        self.process(self.payment(order))
        self.assertEqual(order.order_line.price_subtotal, 20)
        self.assertEqual(self.dashboard(user=self.financial)['sales']['original'][0]['amount'], 20)

    def test_T325_T351_financial_permissions(self):
        offer, order = self.complete()
        row = self.env['gt.bis.sales.report'].with_user(self.financial).search([('offer_id','=',offer.id)])
        self.assertIsNone(self.dashboard()['sales'])
        self.assertNotIn('sales', self.cards())
        with self.assertRaises(AccessError):
            self.env['gt.bis.dashboard'].with_user(self.operator)._sales([])
        with self.assertRaises(AccessError):
            self.env['gt.bis.sales.report'].with_user(self.operator).search([])
        with self.assertRaises(AccessError):
            row.with_user(self.operator).read(['untaxed_value'])
        self.manager.group_ids = [(4, self.env.ref('gt_back_in_stock_priority_offers.group_financial_reporting').id)]
        self.assertIsNone(self.dashboard(user=self.manager)['sales'])
        with self.assertRaises(AccessError):
            row.with_user(self.manager).read(['untaxed_value'])

    def test_T324_T346_T347_separate_companies(self):
        first, first_order = self.complete('company-a')
        second_currency = self.env.ref('base.USD') if self.a.currency_id != self.env.ref('base.USD') else self.env.ref('base.EUR')
        # Native isolated company setup supplies receivable/outstanding accounts
        # required by Community payment posting; no addon accounting entries.
        self.env['account.chart.template'].try_loading('generic_coa',self.b,install_demo=False)
        self.b.currency_id = second_currency
        self.siteb.domain = 'https://reporting-b.example.test'
        policy = self.make_policy(company_id=self.b.id, website_id=self.siteb.id)
        scoped = self.env['gt.bis.stock.bucket'].with_company(self.b)
        bucket = scoped._get_or_create(self.b,self.wb,self.product)
        self.env['stock.quant']._update_available_quantity(self.product,self.wb.lot_stock_id,2)
        email = 'company-b@example.invalid'
        partner = self.env['res.partner'].create(dict(name='Synthetic B customer',email=email))
        waiter = self.registration(company_id=self.b.id,website_id=self.siteb.id,warehouse_id=self.wb.id,
            policy_id=policy.id,bucket_id=bucket.id,email=email,customer_identity_key=email,partner_id=partner.id)
        offer = self.offer(waiter); offer._rotate_token()
        pricelist = self.env['product.pricelist'].create(dict(name='Company B price',currency_id=second_currency.id,
            company_id=self.b.id,item_ids=[(0,0,dict(applied_on='1_product',product_tmpl_id=self.product.product_tmpl_id.id,compute_price='fixed',fixed_price=100))]))
        order = self.env['gt.bis.checkout.service'].with_company(self.b)._accept(offer,self.siteb,
            email,offer.token_digest,partner,{'pricelist_id':pricelist.id})
        journal = self.env['account.journal'].with_company(self.b).create(dict(name='Synthetic B payment journal',
            company_id=self.b.id,type='bank',code='BISB'))
        provider = self.env['payment.provider'].with_company(self.b).create(dict(name='Synthetic B demo',code='demo',
            company_id=self.b.id,active=True,is_live=False,journal_id=journal.id,payment_method_ids=[(6,0,self.method.ids)]))
        tx = self.env['payment.transaction'].with_company(self.b).create(dict(provider_id=provider.id,
            payment_method_id=self.method.id,amount=order.amount_total,currency_id=order.currency_id.id,
            partner_id=partner.id,operation='online_direct',sale_order_ids=[(6,0,order.ids)]))
        self.process(tx)
        self.assertEqual(offer.state,'purchased')
        # Native allowed-company context and reporting grant are independent.
        self.financial.company_ids = [(4,self.b.id)]
        dashboard = self.env['gt.bis.dashboard'].with_user(self.financial).with_context(allowed_company_ids=[self.a.id,self.b.id])
        data = dashboard.get_dashboard({'product_id':self.product.id})
        self.assertEqual(len(data['sales']['companies']),2)
        self.assertEqual({r['company_id'] for r in data['sales']['companies']},{self.a.id,self.b.id})
        self.assertEqual({r['currency_id'] for r in data['sales']['companies']},{self.a.currency_id.id,second_currency.id})
        self.assertEqual(self.dashboard(user=self.financial)['sales']['original'][0]['company_id'],self.a.id)
        self.operator.group_ids = [(4,self.env.ref('base.group_allow_export').id)]
        rows = self.env['gt.bis.offer'].with_user(self.operator).search([('product_id','=',self.product.id)])
        self.assertEqual(rows,first.with_user(self.operator))
        exported = rows.export_data(['company_id/name','name'])
        self.assertEqual(len(exported['datas']),1)
        with self.assertRaises(AccessError):
            offer.with_user(self.operator).read(['name'])

    def test_T326_T329_variant_demand_oldest(self):
        oldest = fields.Datetime.now()-timedelta(days=12)
        self.customer(1, registered_at=oldest, requested_qty=3)
        self.customer(2)
        product = self.dashboard()['demand'][0]
        self.assertEqual(product['id'], self.product.id)
        self.assertEqual(product['quantity'], 4)
        self.assertEqual(product['oldest'], oldest)

    def test_T331_T334_native_report_export(self):
        offer = self.offer(self.customer(1))
        self.operator.group_ids = [(4, self.env.ref('base.group_allow_export').id)]
        exported = offer.with_user(self.operator).export_data(['name','product_id/name','state'])
        self.assertEqual(exported['datas'][0][2], 'Active')
        fields_meta = offer.with_user(self.operator).fields_get()
        self.assertNotIn('token_digest', fields_meta)
        self.assertNotIn('token_consumed_at', fields_meta)
        with self.assertRaises(AccessError):
            offer.with_user(self.operator).export_data(['token_digest'])

    def test_T335_all_count_drilldowns(self):
        self.offer(self.customer(1))
        self.customer(2)
        for card in self.dashboard()['cards']:
            if isinstance(card['value'], int):
                action = card['action']
                self.assertEqual(self.env[action['res_model']].with_user(self.operator).search_count(action['domain']), card['value'])

    def test_T336_T340_incident_deduplication(self):
        offer, order = self.accept(self.offer(self.customer(1)))
        self.process(self.payment(order), 'pending')
        offer._payment_exception('Synthetic late payment incident with updated review facts', 'late_payment')
        activity = offer.payment_activity_id
        offer._payment_exception('Synthetic late payment incident', 'late_payment')
        self.assertTrue(activity)
        self.assertEqual(offer.payment_activity_id, activity)
        report = self.env['gt.bis.exception.report'].search([('offer_id','=',offer.id)])
        self.assertEqual(len(report), 1)
        self.assertEqual(report.severity, '1_critical')
        self.assertEqual(self.cards()['exceptions']['value'], 1)

    def test_T338_notification_review_activities(self):
        offer = self.offer(self.customer('mail'))
        notification = self.env['gt.bis.notification'].create(dict(company_id=self.a.id,website_id=self.site.id,
            waitlist_id=offer.waitlist_id.id,offer_id=offer.id,notification_type='offer_invitation',
            notification_key='reporting-synthetic-failure',recipient=offer.email,state='failed',retry_count=2,
            failed_at=fields.Datetime.now()))
        notification._sync_review_activity()
        activity = notification.review_activity_id
        self.assertTrue(activity)
        notification._sync_review_activity()
        self.assertEqual(notification.review_activity_id,activity)
        incident = self.env['gt.bis.exception.report'].search([('notification_id','=',notification.id)])
        self.assertEqual(len(incident),1)
        self.assertEqual(incident.severity,'3_normal')
        activity.action_feedback(feedback='Review started; transmission remains unresolved.')
        self.assertTrue(incident.exists())
        notification._sync_review_activity()
        self.assertTrue(notification.review_activity_id)
        notification._service_write({'state':'queued'})
        notification._record_result('sent')
        self.assertFalse(notification.review_activity_id)
        self.assertFalse(incident.exists())
        self.assertTrue(offer.allocation_held)

    def test_T336_unflushed_stock_incident(self):
        self.offer(self.customer('stock'))
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,-10)
        self.bucket._reconcile()
        self.assertTrue(self.bucket.shortage_open)
        # Deliberately no manual flush: the native SQL-view dependencies must
        # expose this incident inside the same business transaction.
        incidents = self.env['gt.bis.exception.report'].search([('bucket_id','=',self.bucket.id)])
        self.assertEqual(len(incidents),1)
        self.assertEqual(incidents.category,'stock_shortage')
        self.assertEqual(self.cards()['exceptions']['value'],1)

    def test_T327_shared_bucket_demand(self):
        self.customer(1,requested_qty=2)
        policy = self.make_policy(website_id=self.site2.id)
        self.customer(2,website_id=self.site2.id,policy_id=policy.id,requested_qty=3)
        row = self.bucket.with_user(self.operator).read(['waiting_registrations','unique_waiting_customers',
            'requested_demand','oldest_waiting_at','live_allocatable_qty','live_shortage_qty'])[0]
        self.assertEqual(row['waiting_registrations'],2)
        self.assertEqual(row['unique_waiting_customers'],2)
        self.assertEqual(row['requested_demand'],5)
        self.assertEqual(row['live_allocatable_qty'],10)
        self.assertEqual(row['live_shortage_qty'],0)

    def test_T328_demand_sorting(self):
        self.customer(1,requested_qty=4)
        product = self.variant_template.product_variant_ids[0]
        policy = self.make_policy(product_tmpl_id=product.product_tmpl_id.id)
        bucket = self.env['gt.bis.stock.bucket'].create(dict(company_id=self.a.id,warehouse_id=self.wa.id,product_id=product.id))
        self.customer(2,product_id=product.id,policy_id=policy.id,bucket_id=bucket.id,requested_qty=9)
        demand = self.dashboard()['demand']
        self.assertEqual([row['id'] for row in demand],[product.id,self.product.id])
        self.assertEqual([row['quantity'] for row in demand],[9,4])

    def test_T341_T345_safe_review(self):
        offer, order = self.accept(self.offer(self.customer(1)))
        self.process(self.payment(order), 'pending')
        offer._payment_exception('Retain financial hold for verification', 'late_payment')
        incident = self.env['gt.bis.exception.report'].search([('offer_id','=',offer.id)])
        with self.assertRaises(AccessError):
            incident.with_user(self.operator).action_safe_recheck()
        incident.with_user(self.manager).action_safe_recheck()
        self.assertTrue(offer.allocation_held)
        self.assertTrue(offer.payment_exception)
        self.assertEqual(len(incident.exists()), 1)
        with self.assertRaises(AccessError):
            incident.with_user(self.manager).write({'business_status':'resolved'})
        offer.payment_activity_id.action_feedback(feedback='Review completed; financial facts remain unresolved.')
        self.assertTrue(incident.exists())
        incident.with_user(self.manager).action_safe_recheck()
        self.assertFalse(self.bucket._release_offer(offer, 'cancelled'))
        event = self.env['gt.bis.event'].search([('offer_id','=',offer.id),('event_type','=','payment_exception')],limit=1)
        self.assertIn('Retain financial hold', event.reason)

    def test_T354_immutable_history(self):
        self.offer(self.customer(1))._transition('declined')
        event = self.env['gt.bis.event'].search([('bucket_id','=',self.bucket.id)],limit=1)
        with self.assertRaises(AccessError):
            event.write({'reason':'hidden'})
        with self.assertRaises(AccessError):
            event.unlink()

    def test_T352_sensitive_dashboard_and_export(self):
        offer = self.offer(self.customer('secrets'))
        raw=offer._rotate_token()
        data = json.dumps(self.dashboard(),default=str)
        self.assertNotIn(offer.email,data)
        self.assertNotIn(offer.token_digest,data)
        self.assertNotIn(offer.public_reference,data)
        with self.assertRaises(AccessError):
            offer.export_data(['token_digest'])
        with self.assertRaises(AccessError):
            offer.waitlist_id.export_data(['offer_ids/token_digest'])
        notification=self.env['gt.bis.notification'].create(dict(company_id=self.a.id,website_id=self.site.id,
            waitlist_id=offer.waitlist_id.id,offer_id=offer.id,notification_type='offer_invitation',
            notification_key='private-export-fixture',recipient=offer.email))
        mail=self.env['mail.mail'].create(dict(subject='Synthetic private payload',body_html='Private test link '+raw,
            email_to=offer.email,state='cancel',bis_notification_id=notification.id))
        notification._service_write({'mail_id':mail.id})
        self.assertIn(raw,mail.body_html)
        with self.assertRaises(AccessError):
            notification.export_data(['mail_id/body_html'])

    def test_T286_completion_event_range(self):
        old = fields.Datetime.now()-timedelta(days=12)
        with patch.object(fields.Datetime,'now',return_value=old):
            offer, order = self.complete('old-completion')
        self.assertEqual(self.cards(period='last7')['purchased']['value'],0)
        self.assertEqual(self.cards(period='last30')['purchased']['value'],1)
        day = fields.Date.to_string(fields.Date.context_today(self,offer.purchased_at))
        self.assertEqual(self.cards(period='custom',date_from=day,date_to=day)['purchased']['value'],1)

    def test_T286_reporting_timezone(self):
        service = self.env['gt.bis.dashboard'].with_user(self.operator).with_context(tz='Asia/Calcutta')
        data = service.get_dashboard(dict(website_id=self.site.id,period='custom',date_from='2026-12-03',date_to='2026-12-03'))
        self.assertEqual(data['period_start'],datetime(2026,12,2,18,30))
        self.assertEqual(data['period_end'],datetime(2026,12,3,18,30))
        self.assertEqual(data['cards'][0]['action']['context']['tz'],'Asia/Calcutta')

    def test_T330_incompatible_uom_rejected(self):
        other = self.env.ref('uom.product_uom_kgm')
        self.invalid(lambda:self.product.write({'uom_id':other.id}))
        self.customer('unit',requested_qty=2)
        self.assertEqual(self.dashboard()['demand'][0]['uom'],self.env.ref('uom.product_uom_unit').display_name)
