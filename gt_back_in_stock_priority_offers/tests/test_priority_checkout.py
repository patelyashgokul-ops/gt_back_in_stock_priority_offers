"""Real ORM/stock and native demo-provider integration; no terminal-state writes."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields, models
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tests import tagged
from psycopg2.errors import UniqueViolation

from .common import BisCase


@tagged('post_install', '-at_install', 'bis_phase04')
class PriorityCheckoutCase(BisCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site.write({'domain': 'https://priority.example.test'})
        cls.product.write({'list_price': 25, 'is_published': True, 'taxes_id': [(5, 0, 0)]})
        cls.provider = cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'is_live': False, 'active': True, 'company_id': cls.a.id})
        cls.method = cls.env.ref('payment_demo.payment_method_demo')

    def setUp(self):
        super().setUp()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 10)

    def accept(self, offer=None):
        offer = offer or self.offer()
        offer._rotate_token()
        order = self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {})
        return offer, order

    def ordinary_order(self, qty=1, website=None, product=None):
        site = website or self.site
        return self.env['sale.order'].create(dict(partner_id=self.partner.id, website_id=site.id,
            warehouse_id=site.warehouse_id.id, company_id=site.company_id.id,
            order_line=[(0, 0, {'product_id': (product or self.product).id, 'product_uom_qty': qty})]))

    def payment(self, order, **kwargs):
        values = dict(provider_id=self.provider.id, payment_method_id=self.method.id,
            amount=order.amount_total, currency_id=order.currency_id.id,
            partner_id=order.partner_invoice_id.id, operation='online_direct',
            sale_order_ids=[(6, 0, order.ids)])
        values.update(kwargs)
        return self.env['payment.transaction'].sudo().create(values)

    def process(self, tx, state='done', **kw):
        tx.with_context(payment_safe_write=True)._process(dict(reference=tx.reference,
            simulated_state=state, **kw))
        tx._post_process_with_lock()

    def future(self, offer):
        return patch.object(fields.Datetime, 'now', return_value=offer.expires_at + timedelta(seconds=1))

    def test_T190_acceptance(self):
        offer, order = self.accept()
        self.assertEqual(offer.state, 'claimed')
        self.assertEqual(order.gt_bis_offer_id, offer)
        self.assertEqual(order.order_line.product_uom_qty, offer.allocated_qty)

    def test_T191_resume(self):
        offer, order = self.accept()
        again = self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {})
        self.assertEqual(order, again)
        self.assertEqual(self.env['sale.order'].search_count([('gt_bis_offer_id', '=', offer.id)]), 1)

    def test_T194_identity(self):
        offer = self.offer(); offer._rotate_token()
        self.invalid(lambda: self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
            'intruder@example.com', offer.token_digest, self.partner, {}), AccessError)

    def test_T195_expired(self):
        offer = self.offer(); offer._rotate_token()
        with self.future(offer):
            self.invalid(lambda: self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
                offer.customer_identity_snapshot, offer.token_digest, self.partner, {}), AccessError)

    def test_T196_substitution(self):
        offer, order = self.accept()
        self.invalid(lambda: order.order_line.write({'product_id': self.service.id}), AccessError)

    def test_T197_increase(self):
        offer, order = self.accept()
        self.invalid(lambda: order.order_line.write({'product_uom_qty': 2}), AccessError)

    def test_T198_reduction(self):
        offer, order = self.accept()
        self.invalid(lambda: order.order_line.write({'product_uom_qty': 0}), AccessError)
        self.invalid(lambda: order.order_line.unlink(), AccessError)

    def test_T199_insertion(self):
        offer, order = self.accept()
        self.invalid(lambda: self.env['sale.order.line'].create(dict(order_id=order.id,
            product_id=self.product.id, product_uom_qty=1)), AccessError)

    def test_T200_scope(self):
        offer, order = self.accept()
        for name, value in [('company_id', self.b.id), ('warehouse_id', self.wa2.id), ('website_id', self.site2.id)]:
            self.invalid(lambda: order.write({name: value}), AccessError)

    def test_T201_identity_immutable(self):
        offer, order = self.accept()
        self.invalid(lambda: order.write({'partner_id': self.portal.partner_id.id}), AccessError)

    def test_T202_pricing(self):
        offer, order = self.accept()
        self.assertEqual(order.order_line.price_unit, 25)
        self.assertEqual(order.amount_total, 25)
        self.invalid(lambda: order.order_line.write({'price_unit': 0}), AccessError)
        self.product.list_price = 30
        order._recompute_prices()
        self.assertEqual(order.amount_total, 30)

    def test_native_tax_calculation(self):
        tax = self.env['account.tax'].create(dict(name='Priority test 10 percent', amount=10,
            amount_type='percent', type_tax_use='sale', company_id=self.a.id))
        self.product.taxes_id = [(6, 0, tax.ids)]
        offer, order = self.accept()
        self.assertAlmostEqual(order.amount_untaxed, 25)
        self.assertAlmostEqual(order.amount_tax, 2.5)
        self.assertAlmostEqual(order.amount_total, 27.5)

    def test_native_pricelist(self):
        pricelist = self.env['product.pricelist'].create(dict(name='Priority native pricelist',
            currency_id=self.a.currency_id.id, item_ids=[(0, 0, dict(applied_on='1_product',
                product_tmpl_id=self.product.product_tmpl_id.id, compute_price='fixed', fixed_price=20))]))
        offer = self.offer(); offer._rotate_token()
        order = self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {'pricelist_id': pricelist.id})
        self.assertEqual(order.order_line.price_unit, 20)
        self.assertEqual(order.amount_total, 20)

    def test_complete_two_unit_allocation(self):
        self.policy.offer_quantity = 2
        offer = self.offer(self.registration(requested_qty=2), allocated_qty=2)
        offer, order = self.accept(offer)
        self.assertEqual(order.order_line.product_uom_qty, 2)
        self.assertEqual(self.bucket._availability()['allocatable'], 8)
        self.process(self.payment(order))
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(self.bucket._availability()['allocatable'], 8)

    def test_ordinary_negative_demand_cannot_offset_stock(self):
        order = self.ordinary_order(10)
        self.invalid(lambda: self.env['sale.order.line'].create(dict(order_id=order.id,
            product_id=self.product.id, product_uom_qty=-1)))

    def test_amount_frozen_after_initiation(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.product.list_price = 30
        self.invalid(lambda: order._recompute_prices())
        self.assertEqual(tx.amount, 25)
        self.assertEqual(order.amount_total, 25)

    def test_T203_allocated_stock(self):
        self.offer(allocated_qty=1)
        self.invalid(lambda: self.ordinary_order(10))

    def test_T204_unallocated_stock(self):
        self.offer()
        order = self.ordinary_order(9)
        self.assertTrue(order._bis_validate())

    def test_T205_own_hold(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -9)
        offer, order = self.accept()
        self.assertTrue(order._bis_validate())
        self.assertEqual(self.site._get_product_available_qty(self.product, sale_order=order), 1)

    def test_T206_no_double_deduction(self):
        offer, order = self.accept()
        self.assertEqual(self.bucket._availability()['allocatable'], 9)
        self.assertEqual(self.site._get_product_available_qty(self.product), 9)

    def test_T207_cart_revalidation(self):
        order = self.ordinary_order(10)
        self.offer()
        self.invalid(lambda: self.payment(order))
        self.assertFalse(order.transaction_ids)
        self.assertFalse(order.gt_bis_hold_ids)

    def test_T210_shared_website(self):
        self.offer()
        self.assertEqual(self.site2._get_product_available_qty(self.product), 9)
        self.invalid(lambda: self.ordinary_order(10, website=self.site2))

    def test_T212_unrelated_product(self):
        order = self.ordinary_order(product=self.service)
        self.assertFalse(order._bis_buckets())
        order.action_confirm()
        self.assertEqual(order.state, 'sale')

    def test_T213_independent_warehouse(self):
        self.offer()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa2.lot_stock_id, 4)
        self.assertEqual(self.site3._get_product_available_qty(self.product), 4)

    def test_T214_shortage(self):
        offer, order = self.accept()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -10)
        self.invalid(lambda: self.payment(order))
        self.assertTrue(offer.allocation_held)

    def test_T215_payment_holds(self):
        offer, order = self.accept()
        tx = self.payment(order)
        self.assertEqual(offer.state, 'payment_pending')
        self.assertTrue(offer.payment_obligation)
        self.assertEqual(tx.gt_bis_order_id, order)
        self.assertEqual(offer.expires_at, offer.issued_at + timedelta(hours=24))

    def test_T216_pending_expiry(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx, 'pending')
        with self.future(offer):
            self.bucket._expire()
            offer._reconcile_purchase()
        self.assertEqual(offer.state, 'payment_pending')
        self.assertTrue(offer.allocation_held)

    def test_T217_completion(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx)
        self.assertEqual(tx.state, 'done')
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(offer.waitlist_id.state, 'purchased')
        self.assertFalse(offer.allocation_held)
        self.assertTrue(offer.token_consumed_at)
        self.assertFalse(offer.token_digest)

    def test_T218_failed_retry(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx, 'error')
        self.assertEqual(offer.state, 'claimed')
        self.assertTrue(offer.allocation_held)
        retry = self.payment(order)
        self.assertNotEqual(retry, tx)
        self.assertEqual(retry.gt_bis_order_id, order)

    def test_pending_failure_resumes_same_draft(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx, 'pending')
        self.assertEqual(order.state, 'sent')
        self.process(tx, 'error')
        self.assertEqual(order.state, 'draft')
        self.assertEqual(offer.state, 'claimed')
        resumed = self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {})
        self.assertEqual(resumed, order)
        self.assertEqual(self.payment(order).gt_bis_order_id, order)

    def test_T219_failed_expired(self):
        offer, order = self.accept(); tx = self.payment(order)
        with self.future(offer):
            self.process(tx, 'error')
        self.assertEqual(offer.state, 'expired')
        self.assertEqual(order.state, 'cancel')
        self.assertFalse(offer.allocation_held)

    def test_T220_cancelled(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx, 'cancel')
        self.assertEqual(offer.state, 'claimed')
        self.assertFalse(offer.payment_obligation)

    def test_T221_uncertain(self):
        offer, order = self.accept(); self.payment(order)
        with self.future(offer):
            offer._reconcile_purchase()
        self.assertTrue(offer.allocation_held)
        self.assertTrue(offer.payment_exception)

    def test_T222_duplicate_callback(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx); self.process(tx)
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(self.env['gt.bis.event'].search_count([('offer_id', '=', offer.id),
            ('event_type', '=', 'purchase_completed')]), 1)

    def test_T223_amount(self):
        offer, order = self.accept()
        self.invalid(lambda: self.payment(order, amount=1))

    def test_T224_currency(self):
        offer, order = self.accept()
        other = self.env['res.currency'].search([('id', '!=', order.currency_id.id)], limit=1)
        self.invalid(lambda: self.payment(order, currency_id=other.id))

    def test_T225_transaction_ownership(self):
        offer, order = self.accept(); tx = self.payment(order)
        unrelated = self.ordinary_order(product=self.service)
        self.assertFalse(tx._bis_matches_order(unrelated))
        self.invalid(lambda: tx.write({'sale_order_ids': [(6, 0, unrelated.ids)]}), AccessError)

    def test_T227_late_valid_payment(self):
        offer, order = self.accept(); tx = self.payment(order)
        with self.future(offer):
            self.process(tx)
        self.assertEqual(offer.state, 'purchased')

    def test_T228_late_conflicting_success(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -9)
        offer, order = self.accept(); tx = self.payment(order)
        partner = self.env['res.partner'].create(dict(name='Next customer', email='next@example.com'))
        waiter = self.registration(email=partner.email, customer_identity_key=partner.email, partner_id=partner.id)
        with self.future(offer):
            self.process(tx, 'error')
            self.assertEqual(offer.state, 'expired')
            next_offer = self.bucket._allocate()
            self.assertEqual(next_offer.waitlist_id, waiter)
            self.process(tx, 'done')
        self.assertEqual(tx.state, 'done')
        self.assertEqual(offer.state, 'expired')
        self.assertEqual(order.state, 'cancel')
        self.assertFalse(offer.allocation_held)
        self.assertTrue(offer.payment_exception)
        self.assertTrue(next_offer.allocation_held)
        self.assertEqual(next_offer.state, 'active')

    def test_T229_unsupported(self):
        offer, order = self.accept()
        unsupported = self.env['payment.provider'].create(dict(name='Unverified method', code='none', company_id=self.a.id))
        self.invalid(lambda: self.payment(order, provider_id=unsupported.id))
        self.invalid(lambda: self.payment(order, operation='validation'))
        self.invalid(lambda: self.payment(order, operation='offline'))
        self.assertFalse(offer.payment_obligation)

    def test_T230_zero_total(self):
        self.product.list_price = 0
        offer, order = self.accept()
        self.assertTrue(order.currency_id.is_zero(order.amount_total))
        order.action_confirm()
        self.assertFalse(order.transaction_ids)
        self.assertEqual(offer.state, 'purchased')

    def test_T231_authorization(self):
        self.provider.capture_manually = True
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx)
        self.assertEqual(tx.state, 'authorized')
        self.assertNotEqual(order.state, 'sale')
        self.assertTrue(offer.allocation_held)
        self.assertNotEqual(offer.state, 'purchased')

    def test_native_authorization_capture(self):
        self.provider.capture_manually = True
        offer, order = self.accept(); tx = self.payment(order)
        self.process(tx)
        self.assertEqual(tx.state, 'authorized')
        capture = tx._capture()
        capture.with_context(payment_safe_write=True)._process(dict(reference=capture.reference,
            simulated_state='done', manual_capture=True))
        (capture | tx)._post_process_with_lock()
        self.assertEqual(tx.state, 'done')
        self.assertEqual(offer.state, 'purchased')

    def test_T235_reservation_transfer(self):
        offer, order = self.accept(); tx = self.payment(order)
        before = self.bucket._availability()['allocatable']
        self.process(tx)
        self.assertTrue(order.order_line.move_ids)
        self.assertEqual(self.bucket._availability()['allocatable'], before)
        order.order_line.move_ids._do_unreserve()
        stock = self.bucket._availability()
        self.assertEqual(stock['commitments'], 1)
        self.assertEqual(stock['holds'], 0)
        self.assertEqual(stock['allocatable'], before)

    def test_T240_paid_shortage(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -10)
        self.process(tx)
        self.assertEqual(tx.state, 'done')
        self.assertNotEqual(order.state, 'sale')
        self.assertNotEqual(offer.state, 'purchased')
        self.assertTrue(offer.allocation_held)
        self.assertTrue(offer.payment_exception)

    def test_paid_stock_exception_recovery(self):
        offer, order = self.accept(); tx = self.payment(order)
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -10)
        self.process(tx)
        self.assertEqual(tx.state, 'done')
        self.assertTrue(tx.is_post_processed)
        self.assertTrue(offer.payment_exception)
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        offer._reconcile_purchase()
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'purchased')
        self.assertFalse(offer.payment_exception)

    def test_T241_cancellation_history(self):
        offer, order = self.accept(); tx = self.payment(order); self.process(tx)
        order.action_cancel()
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(offer.state, 'purchased')
        self.assertTrue(offer.token_consumed_at)
        self.assertFalse(offer.token_digest)

    def test_T243_abandoned_cart(self):
        offer, order = self.accept()
        with self.future(offer):
            self.assertTrue(self.bucket._release_offer(offer))
        self.assertEqual(order.state, 'cancel')
        self.assertEqual(offer.state, 'expired')

    def test_T244_expired_order(self):
        offer, order = self.accept()
        with self.future(offer):
            self.invalid(lambda: order._bis_validate())
            self.invalid(lambda: self.payment(order))

    def test_T245_cannot_release_payment(self):
        offer, order = self.accept(); self.payment(order)
        self.assertFalse(self.bucket._release_offer(offer, 'cancelled'))
        self.assertTrue(offer.allocation_held)

    def test_T247_idempotent_reconcile(self):
        offer, order = self.accept(); tx = self.payment(order); self.process(tx)
        offer._reconcile_purchase(); offer._reconcile_purchase()
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(self.env['gt.bis.notification'].search_count([('offer_id', '=', offer.id),
            ('notification_type', '=', 'purchase_confirmation')]), 1)

    def test_T246_recover_order_confirmation(self):
        offer, order = self.accept(); tx = self.payment(order)
        original = type(order)._bis_finalize
        with patch.object(type(order), '_bis_finalize', return_value=False):
            self.process(tx)
        self.assertEqual(order.state, 'sale')
        self.assertNotEqual(offer.state, 'purchased')
        self.assertTrue(offer.allocation_held)
        offer._reconcile_purchase()
        self.assertEqual(offer.state, 'purchased')

    def test_T267_business_scenario_A_and_mail(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -8)
        first = self.registration()
        for name in ('b', 'c'):
            partner = self.env['res.partner'].create(dict(name=name, email=name + '@example.com'))
            self.registration(email=partner.email, customer_identity_key=partner.email, partner_id=partner.id)
        offers = self.bucket._allocate()
        self.assertEqual(len(offers), 2)
        offer = offers.filtered(lambda o: o.waitlist_id == first)
        offer, order = self.accept(offer)
        tx = self.payment(order); self.process(tx)
        self.assertEqual(offer.state, 'purchased')
        self.assertTrue((offers - offer).allocation_held)
        self.assertEqual(self.env['gt.bis.waitlist'].search_count([('bucket_id', '=', self.bucket.id), ('state', '=', 'waiting')]), 1)
        self.assertEqual(self.bucket._availability()['allocatable'], 0)
        notification = self.env['gt.bis.notification'].search([('offer_id', '=', offer.id), ('notification_type', '=', 'purchase_confirmation')])
        self.assertEqual(len(notification), 1)
        self.assertEqual(notification.state, 'queued')
        self.assertIn(order.name, notification.mail_id.body_html)
        self.assertNotIn('/priority-stock/offer#', notification.mail_id.body_html)
        self.assertEqual(self.env['gt.bis.notification']._prepare('purchase_confirmation', offer=offer), notification)

    def test_T270_stop_intake_preserves_offer(self):
        offer, order = self.accept()
        self.policy.write({'allow_waitlist': False})
        offer._authorize_customer(self.site, offer.customer_identity_snapshot, offer.token_digest, action=False)
        self.assertTrue(offer.allocation_held)
        self.assertEqual(self.site2._get_product_available_qty(self.product), 9)
        self.invalid(lambda: self.policy.write({'active': False}))

    def test_T249_activity_deduplication(self):
        self.policy.shortage_manager_id = self.manager
        offer, order = self.accept(); self.payment(order)
        with self.future(offer):
            offer._reconcile_purchase(); first = offer.payment_activity_id
            offer._reconcile_purchase()
        self.assertTrue(first)
        self.assertEqual(first, offer.payment_activity_id)

    def test_T250_ordinary_commitment(self):
        order = self.ordinary_order(2); tx = self.payment(order)
        hold = order.gt_bis_hold_ids
        self.assertEqual(hold.quantity, 2)
        self.assertEqual(self.bucket._availability()['allocatable'], 8)
        with patch.object(fields.Datetime, 'now', return_value=hold.expires_at + timedelta(days=1)):
            hold._release_resolved()
            self.assertTrue(hold.active)
            self.process(tx, 'cancel')
            hold._release_resolved()
        self.assertFalse(hold.active)
        self.assertEqual(self.bucket._availability()['allocatable'], 10)

    def test_T258_accept_rollback(self):
        offer = self.offer(); offer._rotate_token()
        with self.assertRaises(RuntimeError), self.cr.savepoint():
            self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site,
                offer.customer_identity_snapshot, offer.token_digest, self.partner, {})
            raise RuntimeError('rollback')
        self.assertFalse(offer.sale_order_id)
        self.assertEqual(offer.state, 'active')

    def test_T259_forged_linkage(self):
        offer = self.offer()
        self.invalid(lambda: self.env['sale.order'].sudo().create(dict(partner_id=self.partner.id,
            gt_bis_offer_id=offer.id)), AccessError)

    def test_T260_forged_context(self):
        offer, order = self.accept()
        self.invalid(lambda: order.sudo().with_context(_bis_authority=True).write({'gt_bis_offer_id': False}), AccessError)
        self.invalid(lambda: order.sudo().with_context(_bis_authority=True).order_line.write({'product_uom_qty': 9}), AccessError)

    def test_T261_orm_confirmation(self):
        offer, order = self.accept()
        self.invalid(lambda: order.action_confirm())
        self.invalid(lambda: order.write({'state': 'sale'}), AccessError)

    def test_T262_cross_company(self):
        offer, order = self.accept()
        provider = self.env['payment.provider'].create(dict(name='Other company demo', code='demo', company_id=self.b.id))
        self.invalid(lambda: self.payment(order, provider_id=provider.id))

    def test_T263_cross_website(self):
        offer = self.offer(); offer._rotate_token()
        self.invalid(lambda: self.env['gt.bis.checkout.service'].sudo()._accept(offer, self.site2,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {}), AccessError)

    def test_T264_operator(self):
        offer, order = self.accept()
        self.invalid(lambda: offer.with_user(self.operator).write({'state': 'purchased'}), AccessError)
        self.invalid(lambda: offer.with_user(self.operator).action_recheck_purchase(), AccessError)

    def test_T266_public_acl(self):
        public = self.site.user_id
        self.invalid(lambda: self.env['gt.bis.checkout.hold'].with_user(public).search([]), AccessError)

    def test_T268_disabled_default(self):
        self.assertFalse(self.policy.automation_enabled)
        self.assertFalse(self.site.bis_registration_enabled)
        self.assertFalse(self.env.ref('gt_back_in_stock_priority_offers.cron_payment_reconciliation').active)
        self.invalid(lambda: self.bucket._assert_production_ready(), UserError)

    def test_T271_native_notification_stock(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, -9)
        self.offer()
        self.assertTrue(self.product.with_context(website_id=self.site.id)._is_sold_out())
        self.assertTrue(self.product.with_context(website_id=self.site2.id)._is_sold_out())

