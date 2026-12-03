from datetime import timedelta
import json
from unittest.mock import patch

from psycopg2.errors import UniqueViolation
from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from .common import BisCase


@tagged('post_install', '-at_install')
class TestAllocation(BisCase):
    def stock(self, quantity, location=None, product=None, owner=None):
        return self.env['stock.quant']._update_available_quantity(
            product or self.product, location or self.wa.lot_stock_id, quantity, owner_id=owner)

    def queue(self, count=1, **kw):
        records = self.env['gt.bis.waitlist']
        for index in range(count):
            email = 'fifo%s-%s@example.com' % (index, self.env['gt.bis.waitlist'].search_count([]))
            records |= self.registration(**dict(kw, email=email, customer_identity_key=email))
        return records

    def sale(self, qty, reserve=False, website=True):
        order = self.env['sale.order'].create(dict(partner_id=self.partner.id,
            company_id=self.a.id, warehouse_id=self.wa.id, website_id=self.site.id if website else False,
            order_line=[(0, 0, dict(product_id=self.product.id, product_uom_qty=qty))]))
        order.action_confirm()
        moves = order.order_line.move_ids
        moves._do_unreserve()
        if reserve:
            moves._action_assign()
        return order

    def events(self, kind):
        return self.env['gt.bis.event'].search([('bucket_id', '=', self.bucket.id), ('event_type', '=', kind)])

    def test_T49_zero(self):
        self.queue(); self.assertFalse(self.bucket._allocate())

    def test_T50_actual(self):
        self.stock(4); self.assertEqual(self.bucket._availability()['free'], 4)

    def test_T51_reserved(self):
        self.stock(4); self.sale(2, reserve=True)
        self.assertEqual(self.bucket._availability()['free'], 2)

    def test_T52_incoming(self):
        self.env['stock.move'].create(dict(product_id=self.product.id,
            product_uom_qty=10, uom_id=self.product.uom_id.id, company_id=self.a.id,
            location_id=self.env.ref('stock.stock_location_suppliers').id,
            location_dest_id=self.wa.lot_stock_id.id))._action_confirm()
        self.assertEqual(self.bucket._availability()['allocatable'], 0)

    def test_T53_warehouse(self):
        self.stock(5, self.wa2.lot_stock_id)
        self.assertEqual(self.bucket._availability()['free'], 0)

    def test_T54_variant(self):
        self.stock(5, product=self.variant_template.product_variant_ids[0])
        self.assertEqual(self.bucket._availability()['free'], 0)

    def test_T55_unreserved(self):
        self.stock(4); self.sale(3)
        result = self.bucket._availability()
        self.assertEqual((result['free'], result['commitments'], result['allocatable']), (4, 3, 1))

    def test_T56_partial(self):
        # Unrelated manual sales can consume more stock than is currently free.
        # Website checkout now correctly rejects that demand in Phase 4.
        self.stock(2); order = self.sale(3, reserve=True, website=False)
        self.assertEqual(order.order_line.move_ids.state, 'partially_available')
        result = self.bucket._availability()
        self.assertEqual((result['free'], result['commitments'], result['shortage']), (0, 1, 1))

    def test_T57_no_double_reservation(self):
        self.stock(5); self.sale(3, reserve=True)
        result = self.bucket._availability()
        self.assertEqual((result['free'], result['commitments'], result['allocatable']), (2, 0, 2))

    def test_T58_rounding(self):
        self.stock(1.75); self.queue(2)
        offers = self.bucket._allocate()
        self.assertEqual(offers.mapped('allocated_qty'), [1])
        self.assertAlmostEqual(self.bucket._availability()['allocatable'], .75)

    def test_T59_shared_websites(self):
        policy = self.make_policy(website_id=self.site2.id)
        first = self.queue()
        second = self.queue(website_id=self.site2.id, policy_id=policy.id)
        third = self.queue()
        self.stock(2)
        offers = self.bucket._allocate()
        self.assertEqual(offers.waitlist_id, first | second)
        self.assertEqual(third.state, 'waiting')
        self.assertEqual(self.bucket._availability()['allocatable'], 0)

    def test_T60_overlap(self):
        self.wa2.view_location_id.write({'location_id':self.wa.view_location_id.id})
        self.invalid(lambda:self.bucket._allocate())

    def test_T61_fifo(self):
        first = self.queue(); self.queue(); self.stock(1)
        self.assertEqual(self.bucket._allocate().waitlist_id, first)

    def test_T62_tie(self):
        queue = self.queue(2, registered_at=fields.Datetime.now())
        self.stock(1); self.assertEqual(self.bucket._allocate().waitlist_id, queue[0])

    def test_T63_unverified(self):
        self.registration(state='unverified', verified_at=False, customer_identity_key=False)
        verified = self.queue(); self.stock(1)
        self.assertEqual(self.bucket._allocate().waitlist_id, verified)

    def test_T64_cancelled(self):
        self.queue(state='cancelled'); verified = self.queue(); self.stock(1)
        self.assertEqual(self.bucket._allocate().waitlist_id, verified)

    def test_T65_duplicate_offer(self):
        waiter = self.queue(); self.offer(waiter)
        self.stock(2); self.assertFalse(self.bucket._allocate())
        self.invalid(lambda:self.offer(waiter), UniqueViolation)

    def test_T66_scenario_A(self):
        queue = self.queue(5); self.stock(3)
        offers = self.bucket._allocate()
        self.assertEqual(offers.waitlist_id, queue[:3])
        self.assertEqual(queue[3:].mapped('state'), ['waiting', 'waiting'])
        self.assertEqual((self.bucket.last_hold_qty, self.bucket.last_allocatable_qty), (3, 0))

    def test_T67_policy_limit(self):
        self.queue(requested_qty=5); self.stock(5)
        self.assertEqual(self.bucket._allocate().allocated_qty, 1)

    def test_T68_partial(self):
        self.policy.write({'offer_quantity':4}); waiter = self.queue(requested_qty=4)
        self.stock(2); offer = self.bucket._allocate()
        self.assertEqual(offer.allocated_qty, 2)
        self.assertEqual(waiter.state, 'offered')
        self.stock(5); self.assertFalse(self.bucket._allocate())

    def test_T69_exhaustion(self):
        self.queue(2); self.stock(1)
        self.assertEqual(len(self.bucket._allocate()), 1)
        self.assertFalse(self.bucket._allocate())

    def test_T70_rejoin(self):
        old = self.registration(state='expired', registered_at=fields.Datetime.now()-timedelta(days=1))
        first = self.queue(); new = self.registration()
        self.stock(1); self.assertEqual(self.bucket._allocate().waitlist_id, first)
        self.assertGreater(new.registered_at, old.registered_at)

    def test_T71_idempotent(self):
        self.queue(2); self.stock(1)
        self.bucket._process_batch('allocation'); count = len(self.events('allocation_created'))
        self.bucket._process_batch('allocation')
        self.assertEqual(len(self.events('allocation_created')), count)

    def test_T72_disabled(self):
        self.queue(); self.policy.write({'active':False}); self.stock(2)
        self.assertFalse(self.bucket._allocate())

    def test_T77_rollback(self):
        waiter = self.queue(); self.stock(1)
        cls = type(self.bucket)
        original = cls._event
        def fail(record, kind, *args, **kwargs):
            if kind == 'allocation_created':
                raise RuntimeError('Injected atomicity failure')
            return original(record, kind, *args, **kwargs)
        with self.assertRaises(RuntimeError), self.cr.savepoint(), patch.object(cls, '_event', fail):
            self.bucket._allocate()
        self.assertEqual(waiter.state, 'waiting')
        self.assertFalse(waiter.offer_ids)
        self.assertFalse(self.events('allocation_created'))

    def issued(self):
        self.stock(1); self.queue(); return self.bucket._allocate()

    def test_T78_before(self):
        offer = self.issued()
        self.assertEqual(self.bucket._expire(now=offer.expires_at-timedelta(seconds=1)), 0)
        self.assertEqual(offer.state, 'active')

    def test_T79_boundary(self):
        offer = self.issued()
        self.assertEqual(self.bucket._expire(now=offer.expires_at), 1)
        self.assertEqual(offer.expired_at, offer.expires_at)

    def test_T80_release_once(self):
        offer = self.issued(); self.bucket._expire(now=offer.expires_at)
        self.assertFalse(offer.allocation_held)
        self.assertEqual(self.bucket._availability()['holds'], 0)
        self.assertEqual(len(self.events('allocation_released')), 1)

    def test_T81_revoke(self):
        offer = self.issued(); raw = offer._rotate_token()
        self.bucket._expire(now=offer.expires_at)
        self.assertFalse(offer.token_digest)
        self.assertTrue(offer.token_revoked_at)
        self.assertFalse(offer._check_token(raw, offer.customer_identity_snapshot))

    def test_T82_scenario_B(self):
        queue = self.queue(5); self.stock(3)
        base = fields.Datetime.now()
        first = self.bucket._allocate(now=base, limit=1)
        second = self.bucket._allocate(now=base-timedelta(hours=1), limit=1)
        third = self.bucket._allocate(now=base, limit=1)
        now = second.expires_at
        rotated = self.bucket._allocate(now=now)
        self.assertEqual(rotated.waitlist_id, queue[3])
        self.assertEqual(second.state, 'expired')
        self.assertEqual((first|third).mapped('state'), ['active', 'active'])
        self.assertEqual(queue[4].state, 'waiting')
        self.assertEqual(len(self.events('allocation_released')), 1)

    def test_T83_repeat_expiry(self):
        offer = self.issued(); self.bucket._expire(now=offer.expires_at)
        self.assertEqual(self.bucket._expire(now=offer.expires_at), 0)
        self.assertEqual(len(self.events('offer_expired')), 1)

    def test_T84_pending(self):
        offer = self.issued(); offer._transition('claimed'); offer._transition('payment_pending')
        self.bucket._expire(now=offer.expires_at+timedelta(days=1))
        self.assertTrue(offer.allocation_held)
        self.assertEqual(offer.state, 'payment_pending')

    def test_T85_exception(self):
        offer = self.issued(); offer._transition('exception')
        self.bucket._expire(now=offer.expires_at)
        self.assertTrue(offer.allocation_held)

    def test_T86_uncertain(self):
        offer = self.issued(); offer._transition('claimed')
        offer._engine_write({'order_status_uncertain':True})
        self.bucket._expire(now=offer.expires_at)
        self.assertTrue(offer.allocation_held)
        self.assertTrue(offer.expiry_blocked)
        self.assertEqual(len(self.events('allocation_exception_detected')), 1)

    def test_T87_physical_revalidation(self):
        offer = self.issued(); waiter = self.queue(); self.stock(-1)
        self.assertFalse(self.bucket._allocate(now=offer.expires_at))
        self.assertEqual(waiter.state, 'waiting')

    def shortage(self):
        self.queue(2); self.stock(2); offers = self.bucket._allocate()
        self.stock(-1); self.bucket._reconcile(); return offers

    def test_T88_reduction(self):
        self.shortage(); self.assertEqual(self.bucket.shortage_qty, 1)
        self.assertEqual(len(self.events('stock_shortage_detected')), 1)

    def test_T89_block_shortage(self):
        self.shortage(); self.queue(); self.assertFalse(self.bucket._allocate())

    def test_T90_preserve(self):
        offers = self.shortage()
        self.assertEqual(offers.mapped('allocation_held'), [True, True])
        self.assertEqual(self.bucket.shortage_offer_ids, offers)

    def test_T91_activity(self):
        self.policy.write({'shortage_manager_id':self.manager.id})
        self.shortage(); activity = self.bucket.shortage_activity_id
        self.assertTrue(activity)
        self.bucket._reconcile()
        self.assertEqual(self.bucket.shortage_activity_id, activity)
        self.assertEqual(len(self.events('stock_shortage_detected')), 1)

    def test_T92_recovery(self):
        self.shortage(); self.stock(1); self.bucket._reconcile(); self.bucket._reconcile()
        self.assertFalse(self.bucket.shortage_open)
        self.assertEqual(len(self.events('stock_availability_recovered')), 1)

    def test_T93_financial_exception(self):
        offers = self.shortage(); offers[0]._transition('exception')
        self.stock(1); self.bucket._reconcile()
        self.assertEqual(offers[0].state, 'exception')
        self.assertTrue(offers[0].allocation_held)

    def test_T94_authorization(self):
        for user in (self.operator, self.manager, self.portal, self.env.ref('base.public_user')):
            self.invalid(lambda:self.bucket.with_user(user)._allocate(), AccessError)

    def test_T95_release_authorization(self):
        offer = self.issued()
        self.invalid(lambda:self.bucket.with_user(self.operator)._release_offer(offer), AccessError)
        self.invalid(lambda:offer.with_user(self.operator)._engine_write({'allocation_held':False}), AccessError)

    def test_T96_cross_company(self):
        self.invalid(lambda:self.bucket.with_context(allowed_company_ids=[self.b.id])._allocate(), AccessError)

    def preview(self, user=None):
        return self.env['gt.bis.allocation.preview'].with_user(user or self.manager).create(dict(company_id=self.a.id, warehouse_id=self.wa.id, product_id=self.product.id))

    def test_T97_operator_preview(self):
        self.invalid(lambda:self.preview(self.operator), AccessError)

    def test_T98_manager_preview(self):
        self.stock(2); self.queue(3); wizard = self.preview()
        wizard.action_preview()
        data = json.loads(wizard.snapshot)
        self.assertEqual(data['allocatable'], 2)
        self.assertEqual([q['quantity'] for q in data['queue']], [1, 1, 0])

    def test_T99_preview_side_effects(self):
        self.stock(1); waiter = self.queue()
        before = (len(self.env['gt.bis.offer'].search([])), len(self.env['gt.bis.event'].search([])), self.bucket.lock_revision)
        self.preview().action_preview()
        self.assertEqual(before, (len(self.env['gt.bis.offer'].search([])), len(self.env['gt.bis.event'].search([])), self.bucket.lock_revision))
        self.assertEqual(waiter.state, 'waiting')
        self.assertFalse(self.bucket.last_checked_at)

    def test_T100_crons_disabled(self):
        for key, interval in [('allocation', 5), ('expiry', 5), ('reconcile', 15)]:
            cron = self.env.ref('gt_back_in_stock_priority_offers.cron_'+key)
            self.assertFalse(cron.active)
            self.assertEqual(cron.interval_number, interval)

    def test_T101_gate(self):
        identity = self.env.ref('gt_back_in_stock_priority_offers.user_bis_scheduler')
        self.invalid(lambda:self.bucket.with_user(identity).with_context(bis_internal=True, production_ready=True)._cron_process('allocation'), UserError)
        self.invalid(lambda:self.policy.with_user(self.manager).write({'automation_enabled':True}))

    def test_T102_recoverable(self):
        self.queue()
        cls = type(self.bucket)
        with patch.object(cls, '_allocate', side_effect=ValidationError('Unsafe configuration')):
            result = self.bucket._process_batch('allocation')
        self.assertEqual(result, {'processed':0, 'failed':1})
        self.assertEqual(self.bucket.operational_status, 'error')
        self.assertEqual(len(self.events('scheduler_processing_failed')), 1)

    def test_T103_failure_propagates(self):
        self.queue()
        with patch.object(type(self.bucket), '_allocate', side_effect=RuntimeError('Unexpected failure')):
            with self.assertRaises(RuntimeError), self.cr.savepoint():
                self.bucket._process_batch('allocation')
        self.assertFalse(self.bucket.last_allocation_run)

    def test_T104_audit(self):
        self.issued(); event = self.events('allocation_created')
        self.invalid(lambda:event._service_write({'quantity':9}), AccessError)
        self.invalid(lambda:event.write({'reason':'Modified'}), AccessError)
        self.invalid(lambda:event.unlink(), AccessError)

    def test_native_order_hold_overlap(self):
        self.stock(1); self.registration(); offer = self.bucket._allocate()
        self.product.write({'list_price': 0, 'is_published': True})
        offer._rotate_token()
        order = self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {})
        # Exercise native demand before a recoverable business finalization.
        with patch.object(type(order), '_bis_finalize', return_value=False):
            order.action_confirm()
        order.order_line.move_ids._do_unreserve()
        result = self.bucket._availability()
        self.assertEqual((result['free'], result['commitments'], result['holds'], result['allocatable']), (1, 1, 0, 0))
        order.order_line.move_ids._action_assign()
        result = self.bucket._availability()
        self.assertEqual((result['free'], result['commitments'], result['holds'], result['allocatable']), (0, 0, 0, 0))

    def test_ownership_and_location_restrictions(self):
        self.stock(10, owner=self.partner)
        self.stock(10, location=self.env.ref('stock.stock_location_customers'))
        self.assertEqual(self.bucket._availability()['free'], 0)

    def test_snapshot_protection(self):
        offer = self.issued()
        self.invalid(lambda:offer._engine_write({'allocated_qty':2}))
        self.invalid(lambda:offer._engine_write({'issued_at':fields.Datetime.now()}))

    def test_decline_rotation(self):
        offer = self.issued(); waiter = self.queue()
        self.assertTrue(self.bucket._release_offer(offer, 'declined'))
        self.assertFalse(self.bucket._release_offer(offer, 'declined'))
        self.assertEqual(self.bucket._allocate().waitlist_id, waiter)

    def test_safe_cancel(self):
        offer = self.issued(); waiter = self.queue()
        self.assertTrue(self.bucket._release_offer(offer, 'cancelled'))
        self.assertFalse(offer.allocation_held)
        self.assertEqual(self.bucket._allocate().waitlist_id, waiter)

    def test_blocked_expiry_does_not_starve(self):
        self.stock(2); queue = self.queue(2); offers = self.bucket._allocate()
        offers[0]._engine_write({'order_status_uncertain':True})
        self.assertEqual(self.bucket._expire(now=offers[0].expires_at, limit=1), 0)
        self.assertEqual(self.bucket._expire(now=offers[0].expires_at, limit=1), 1)
        self.assertTrue(offers[0].allocation_held)
        self.assertEqual(queue[1].state, 'expired')

    def test_preview_cross_company(self):
        self.invalid(lambda:self.preview().write({'company_id':self.b.id, 'warehouse_id':self.wb.id}), AccessError)

    def test_expiry_order_protection(self):
        offer = self.issued()
        order = self.env['sale.order'].create(dict(partner_id=self.partner.id, company_id=self.a.id, warehouse_id=self.wa.id, website_id=self.site.id))
        offer._engine_write({'sale_order_id':order.id})
        self.assertEqual(self.bucket._expire(now=offer.expires_at), 0)
        self.assertTrue(offer.expiry_blocked)

    def test_scheduler_fairness(self):
        self.queue()
        other = self.env['gt.bis.stock.bucket'].create(dict(company_id=self.a.id, warehouse_id=self.wa2.id, product_id=self.product.id))
        policy = self.make_policy(website_id=self.site3.id)
        self.queue(bucket_id=other.id, website_id=self.site3.id, warehouse_id=self.wa2.id, policy_id=policy.id)
        (self.bucket|other)._process_batch('allocation', limit=1)
        self.assertTrue(self.bucket.last_allocation_run)
        self.assertFalse(other.last_allocation_run)
        (self.bucket|other)._process_batch('allocation', limit=1)
        self.assertTrue(other.last_allocation_run)

    def test_scheduler_serialization_propagates(self):
        from psycopg2.errors import SerializationFailure
        self.queue()
        with patch.object(type(self.bucket), '_allocate', side_effect=SerializationFailure('Injected worker conflict')):
            with self.assertRaises(SerializationFailure), self.cr.savepoint():
                self.bucket._process_batch('allocation')

    def test_offer_time_search(self):
        offer = self.offer(issued_at=fields.Datetime.now()-timedelta(days=2), expires_at=fields.Datetime.now()-timedelta(days=1))
        found = self.env['gt.bis.offer'].with_user(self.manager).search([('id', '=', offer.id), ('time_expired', '=', True)])
        self.assertEqual(found.ids, offer.ids)
        self.assertTrue(found.time_expired)
        self.assertFalse(self.env['gt.bis.offer'].search([('id', '=', offer.id), ('time_expired', '=', False)]))

    def test_waitlist_eligibility_search(self):
        waiter = self.queue()
        self.assertTrue(waiter.eligible_for_allocation)
        found = self.env['gt.bis.waitlist'].with_user(self.manager).search([('id', '=', waiter.id), ('eligible_for_allocation', '=', True)])
        self.assertEqual(found.ids, waiter.ids)
        self.stock(1); self.bucket._allocate()
        self.assertFalse(self.env['gt.bis.waitlist'].search([('id', '=', waiter.id), ('eligible_for_allocation', '=', True)]))

    def test_purchased_native_contract(self):
        self.stock(1); self.registration(); offer = self.bucket._allocate()
        self.site.domain = 'https://allocation.example.test'
        self.product.write({'list_price': 0, 'is_published': True})
        offer._rotate_token()
        order = self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {})
        order.action_confirm()
        order.order_line.move_ids._do_unreserve()
        self.assertFalse(offer.allocation_held)
        result = self.bucket._availability()
        self.assertEqual((result['commitments'], result['holds'], result['allocatable']), (1, 0, 0))
        order.order_line.move_ids._action_assign()
        result = self.bucket._availability()
        self.assertEqual((result['free'], result['commitments'], result['holds'], result['allocatable']), (0, 0, 0, 0))

    def test_order_link_scope(self):
        offer = self.issued()
        order = self.env['sale.order'].create(dict(partner_id=self.partner.id, company_id=self.a.id, warehouse_id=self.wa2.id, website_id=self.site.id))
        self.invalid(lambda:offer._engine_write({'sale_order_id':order.id}))
