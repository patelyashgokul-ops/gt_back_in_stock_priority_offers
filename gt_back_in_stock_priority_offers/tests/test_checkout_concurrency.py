"""Independent PostgreSQL transactions. Run only with the isolated evidence runner."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import timedelta
from unittest.mock import patch
import unittest
import uuid

from odoo import api, fields, SUPERUSER_ID
from odoo.exceptions import AccessError, ValidationError
from odoo.http.retrying import retrying


class CheckoutConcurrency(unittest.TestCase):
    registry = None
    evidence = []

    def setUp(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            company = env.company
            wh = env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
            site = env['website'].create(dict(name='Checkout race ' + uuid.uuid4().hex,
                company_id=company.id, warehouse_id=wh.id, domain='https://' + uuid.uuid4().hex + '.example.test'))
            product = env['product.product'].create(dict(name='Checkout race unit', type='consu',
                is_storable=True, is_published=True, allow_out_of_stock_order=False,
                uom_id=env.ref('uom.product_uom_unit').id, list_price=25, taxes_id=[(5, 0, 0)]))
            policy = env['gt.bis.policy'].create(dict(name='Checkout race', company_id=company.id,
                website_id=site.id, product_tmpl_id=product.product_tmpl_id.id))
            bucket = env['gt.bis.stock.bucket']._get_or_create(company, wh, product)
            partner = env['res.partner'].create(dict(name='Race customer', email=uuid.uuid4().hex + '@example.com'))
            waiter = env['gt.bis.waitlist'].create(dict(company_id=company.id, website_id=site.id,
                warehouse_id=wh.id, product_id=product.id, policy_id=policy.id, bucket_id=bucket.id,
                email=partner.email, partner_id=partner.id, customer_identity_key=partner.email,
                verified_at=fields.Datetime.now(), state='waiting'))
            env['stock.quant']._update_available_quantity(product, wh.lot_stock_id, 1)
            orders = env['sale.order'].create([dict(partner_id=partner.id, company_id=company.id,
                website_id=site.id, warehouse_id=wh.id, order_line=[(0, 0, dict(product_id=product.id,
                product_uom_qty=1))]) for _ in range(2)])
            self.bucket_id, self.company_id, self.site_id = bucket.id, company.id, site.id
            self.partner_id, self.order_ids, self.waiter_id = partner.id, orders.ids, waiter.id
            cr.commit()

    def prepare_offer(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.stock.bucket'].browse(self.bucket_id)._allocate()
            offer._rotate_token()
            self.offer_id, self.digest = offer.id, offer.token_digest
            cr.commit()

    def race(self, operations):
        barrier = Barrier(2, timeout=45)
        def worker(item):
            index, operation = item
            attempts = 0
            with self.registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [self.company_id]})
                cr.execute('SELECT pg_backend_pid()')
                pid = cr.fetchone()[0]
                def run():
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        cr.execute('SELECT count(*) FROM gt_bis_stock_bucket')
                        barrier.wait()
                    bucket = env['gt.bis.stock.bucket'].browse(self.bucket_id)
                    try:
                        with cr.savepoint():
                            if operation == 'allocate':
                                return bool(bucket._allocate())
                            if operation == 'ordinary':
                                order = env['sale.order'].browse(self.order_ids[index])
                                order._bis_prepare_payment()
                                return bool(order.gt_bis_hold_ids)
                            offer = env['gt.bis.offer'].browse(self.offer_id)
                            if operation == 'decline':
                                return bool(offer._decline_verified(offer.website_id, offer.customer_identity_snapshot, self.digest))
                            if operation == 'accept':
                                return env['gt.bis.checkout.service']._accept(offer, offer.website_id,
                                    offer.customer_identity_snapshot, self.digest, offer.partner_id, {}).id
                            if operation == 'payment':
                                self.create_payment(env, offer.sale_order_id)
                                return True
                            if operation == 'callback':
                                bucket._lock()
                                tx = env['payment.transaction'].browse(self.tx_id)
                                tx.with_context(payment_safe_write=True)._process(dict(
                                    reference=tx.reference, simulated_state='done'))
                                tx._post_process_with_lock()
                                return True
                            if operation == 'expire':
                                return bool(bucket._release_offer(offer, now=offer.expires_at))
                    except (AccessError, ValidationError):
                        return False
                result = retrying(run, env, close_on_commit=False)
            return dict(pid=pid, attempts=attempts, result=result)
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(worker, enumerate(operations)))
        self.assertNotEqual(result[0]['pid'], result[1]['pid'])
        self.evidence.append(dict(test=self._testMethodName, workers=result))
        return result

    def create_payment(self, env, order):
        return env['payment.transaction'].create(dict(provider_id=env.ref('payment.payment_provider_demo').id,
            payment_method_id=env.ref('payment_demo.payment_method_demo').id, amount=order.amount_total,
            currency_id=order.currency_id.id, partner_id=order.partner_invoice_id.id,
            operation='online_direct', sale_order_ids=[(6, 0, order.ids)]))

    def prepare_cart(self, payment=False):
        self.prepare_offer()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.offer'].browse(self.offer_id)
            order = env['gt.bis.checkout.service']._accept(offer, offer.website_id,
                offer.customer_identity_snapshot, self.digest, offer.partner_id, {})
            if payment:
                self.tx_id = self.create_payment(env, order).id
            cr.commit()

    def test_T192_acceptance(self):
        self.prepare_offer()
        result = self.race(['accept', 'accept'])
        self.assertTrue(result[0]['result'])
        self.assertEqual(result[0]['result'], result[1]['result'])
        self.assertGreater(sum(r['attempts'] for r in result), 2)
        with self.registry.cursor() as cr:
            cr.execute('SELECT count(*) FROM sale_order WHERE gt_bis_offer_id=%s', [self.offer_id])
            self.assertEqual(cr.fetchone()[0], 1)

    def test_T251_ordinary_checkouts(self):
        result = self.race(['ordinary', 'ordinary'])
        self.assertEqual(sum(bool(r['result']) for r in result), 1)
        with self.registry.cursor() as cr:
            cr.execute('SELECT sum(quantity) FROM gt_bis_checkout_hold WHERE bucket_id=%s AND active', [self.bucket_id])
            self.assertEqual(cr.fetchone()[0], 1)

    def test_T252_checkout_allocation(self):
        result = self.race(['ordinary', 'allocate'])
        self.assertEqual(sum(bool(r['result']) for r in result), 1)
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            stock = env['gt.bis.stock.bucket'].browse(self.bucket_id)._availability()
            self.assertEqual(stock['shortage'], 0)
            self.assertEqual(stock['allocatable'], 0)

    def test_T253_priority_ordinary(self):
        self.prepare_offer()
        result = self.race(['accept', 'ordinary'])
        self.assertTrue(result[0]['result'])
        self.assertFalse(result[1]['result'])

    def test_T254_shared_website(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            site = env['website'].browse(self.site_id)
            other = env['website'].create(dict(name='Shared race ' + uuid.uuid4().hex,
                company_id=site.company_id.id, warehouse_id=site.warehouse_id.id))
            env['sale.order'].browse(self.order_ids[1]).website_id = other
            cr.commit()
        result = self.race(['ordinary', 'ordinary'])
        self.assertEqual(sum(bool(r['result']) for r in result), 1)

    def test_T256_accept_decline(self):
        self.prepare_offer()
        result = self.race(['accept', 'decline'])
        # A decline after acceptance can safely cancel the same unpaid draft.
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.offer'].browse(self.offer_id)
            self.assertIn(offer.state, ('claimed', 'declined'))
            self.assertLessEqual(env['sale.order'].search_count([('gt_bis_offer_id', '=', offer.id)]), 1)
            if offer.state == 'declined':
                self.assertFalse(offer.allocation_held)

    def test_T255_payment_expiry(self):
        self.prepare_cart()
        result = self.race(['payment', 'expire'])
        self.assertEqual(sum(bool(r['result']) for r in result), 1)
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.offer'].browse(self.offer_id)
            if offer.sale_order_id.transaction_ids:
                self.assertTrue(offer.allocation_held)
                self.assertEqual(offer.state, 'payment_pending')
            else:
                self.assertEqual(offer.state, 'expired')

    def test_T257_duplicate_callbacks(self):
        self.prepare_cart(payment=True)
        self.race(['callback', 'callback'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.offer'].browse(self.offer_id)
            self.assertEqual(offer.state, 'purchased')
            self.assertEqual(env['gt.bis.event'].search_count([('offer_id', '=', offer.id),
                ('event_type', '=', 'purchase_completed')]), 1)

    def test_T258_checkout_rollback(self):
        self.prepare_offer()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.offer'].browse(self.offer_id)
            env['gt.bis.checkout.service']._accept(offer, offer.website_id,
                offer.customer_identity_snapshot, self.digest, offer.partner_id, {})
            cr.rollback()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            offer = env['gt.bis.offer'].browse(self.offer_id)
            self.assertFalse(offer.sale_order_id)
            self.assertEqual(offer.state, 'active')
        self.evidence.append(dict(test=self._testMethodName, observed_from_new_transaction=True))

