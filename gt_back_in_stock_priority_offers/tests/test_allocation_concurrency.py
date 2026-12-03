"""Run outside TransactionCase's rollback cursor using the evidence runner.

Every worker uses registry.cursor(), a real PostgreSQL transaction, and Odoo's
transaction retry wrapper. Fixture commits exist only in this disposable-DB test.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import unittest
import uuid
from unittest.mock import patch

from odoo import api, fields, SUPERUSER_ID
from odoo.http.retrying import retrying


class AllocationConcurrency(unittest.TestCase):
    registry = None
    evidence = []

    def setUp(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            company = env.company
            warehouse = env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
            website = env['website'].create(dict(name='BIS concurrency '+uuid.uuid4().hex, company_id=company.id, warehouse_id=warehouse.id))
            product = env['product.product'].create(dict(name='BIS concurrency unit', type='consu', is_storable=True, allow_out_of_stock_order=False, uom_id=env.ref('uom.product_uom_unit').id))
            policy = env['gt.bis.policy'].create(dict(name='Concurrency fixture', company_id=company.id, website_id=website.id, product_tmpl_id=product.product_tmpl_id.id))
            bucket = env['gt.bis.stock.bucket'].create(dict(company_id=company.id, warehouse_id=warehouse.id, product_id=product.id))
            for number in range(2):
                email = 'race%s-%s@example.com' % (number, uuid.uuid4().hex)
                env['gt.bis.waitlist'].create(dict(company_id=company.id, website_id=website.id, warehouse_id=warehouse.id, product_id=product.id, policy_id=policy.id, bucket_id=bucket.id, email=email, customer_identity_key=email, verified_at=fields.Datetime.now(), state='waiting'))
            env['stock.quant']._update_available_quantity(product, warehouse.lot_stock_id, 1)
            self.bucket_id, self.company_id = bucket.id, company.id
            self.warehouse_id, self.product_id = warehouse.id, product.id
            cr.commit()

    def race(self, operations):
        barrier = Barrier(2, timeout=20)
        def worker(operation):
            attempts = 0
            with self.registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[self.company_id]})
                cr.execute('SELECT pg_backend_pid()')
                pid = cr.fetchone()[0]
                def run():
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        cr.execute('SELECT count(*) FROM gt_bis_stock_bucket')
                        barrier.wait()
                    if operation == 'create':
                        return env['gt.bis.stock.bucket']._get_or_create(
                            env['res.company'].browse(self.company_id), env['stock.warehouse'].browse(self.warehouse_id), env['product.product'].browse(self.new_product_id)).id
                    bucket = env['gt.bis.stock.bucket'].browse(self.bucket_id)
                    if operation == 'expire':
                        return bucket._expire()
                    return len(bucket._allocate())
                result = retrying(run, env, close_on_commit=False)
            return dict(pid=pid, attempts=attempts, result=result)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, operations))
        self.assertNotEqual(results[0]['pid'], results[1]['pid'])
        self.evidence.append(dict(test=self._testMethodName, workers=results))
        return results

    def holds(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[self.company_id]})
            offers = env['gt.bis.offer'].search([('bucket_id', '=', self.bucket_id), ('allocation_held', '=', True)])
            return len(offers), sum(offers.mapped('allocated_qty'))

    def test_T73_one_unit(self):
        result = self.race(['allocate', 'allocate'])
        self.assertEqual(sum(w['result'] for w in result), 1)
        self.assertEqual(self.holds(), (1, 1))
        self.assertGreater(sum(w['attempts'] for w in result), 2)

    def test_T74_creation(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            product = env['product.product'].create(dict(name='Concurrent new bucket product', type='consu', is_storable=True))
            self.new_product_id = product.id
            cr.commit()
        result = self.race(['create', 'create'])
        self.assertEqual(result[0]['result'], result[1]['result'])
        with self.registry.cursor() as cr:
            cr.execute('SELECT count(*) FROM gt_bis_stock_bucket WHERE product_id = %s', [self.new_product_id])
            self.assertEqual(cr.fetchone()[0], 1)

    def test_T75_same_identity(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            waiters = env['gt.bis.waitlist'].search([('bucket_id', '=', self.bucket_id)], order='id')
            waiters[1]._service_write({'state':'cancelled'})
            env['stock.quant']._update_available_quantity(env['product.product'].browse(self.product_id), env['stock.warehouse'].browse(self.warehouse_id).lot_stock_id, 1)
            cr.commit()
        self.race(['allocate', 'allocate'])
        self.assertEqual(self.holds(), (1, 1))

    def test_T76_allocation_expiry(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[self.company_id]})
            offer = env['gt.bis.stock.bucket'].browse(self.bucket_id)._allocate(now=fields.Datetime.now()-timedelta(days=2))
            self.original_id = offer.id
            cr.commit()
        self.race(['allocate', 'expire'])
        self.assertEqual(self.holds(), (1, 1))
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            self.assertEqual(env['gt.bis.offer'].browse(self.original_id).state, 'expired')
            self.assertEqual(env['gt.bis.event'].search_count([('offer_id', '=', self.original_id), ('event_type', '=', 'allocation_released')]), 1)

    def test_T77_atomic_rollback(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[self.company_id]})
            bucket = env['gt.bis.stock.bucket'].browse(self.bucket_id)
            original = type(bucket)._event
            def fail(record, kind, *args, **kwargs):
                if kind == 'allocation_created':
                    raise RuntimeError('Injected independent-transaction allocation failure')
                return original(record, kind, *args, **kwargs)
            with patch.object(type(bucket), '_event', fail):
                with self.assertRaises(RuntimeError):
                    bucket._allocate()
            cr.rollback()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids':[self.company_id]})
            self.assertFalse(env['gt.bis.offer'].search_count([('bucket_id', '=', self.bucket_id)]))
            self.assertFalse(env['gt.bis.event'].search_count([('bucket_id', '=', self.bucket_id)]))
            self.assertEqual(env['gt.bis.waitlist'].search([('bucket_id', '=', self.bucket_id)]).mapped('state'), ['waiting', 'waiting'])
        self.evidence.append(dict(test=self._testMethodName, rollback_verified_from_new_transaction=True))
