"""Opt-in large isolated synthetic fixture; timings are evidence, not guarantees."""
import json
import cProfile
import io
import platform
import pstats
import time
from datetime import timedelta
from pathlib import Path

import psutil
from odoo import fields
from odoo.tests import tagged
from .common import BisCase


@tagged('post_install', '-at_install', '-standard', 'bis_reporting_performance')
class ReportingPerformance(BisCase):
    def test_T360_T362_large_dataset(self):
        started = time.perf_counter()
        env = self.env(context=dict(self.env.context, allowed_company_ids=[self.a.id, self.b.id]))
        self.operator.company_ids = [(4, self.b.id)]
        now = fields.Datetime.now()
        old = now-timedelta(days=8)
        products = env['product.product'].create([dict(name='Synthetic reporting variant %03d' % i,
            type='consu', is_storable=True, allow_out_of_stock_order=False) for i in range(100)])
        all_waiters = env['gt.bis.waitlist']
        all_offers = env['gt.bis.offer']
        buckets = env['gt.bis.stock.bucket']
        for index, product in enumerate(products):
            company = self.a if index < 50 else self.b
            sites = (self.site, self.site2) if index < 50 else (self.siteb, self.site3)
            # Four websites / three warehouses are explicitly used; site3 is A.
            if index >= 75:
                company, sites = self.a, (self.site3, self.site)
            website = sites[index % 2]
            company = website.company_id
            warehouse = website.warehouse_id
            policy = env['gt.bis.policy'].create(dict(name='Synthetic benchmark policy', company_id=company.id,
                website_id=website.id, product_tmpl_id=product.product_tmpl_id.id))
            bucket = env['gt.bis.stock.bucket'].create(dict(company_id=company.id, warehouse_id=warehouse.id, product_id=product.id))
            buckets |= bucket
            env['stock.quant']._update_available_quantity(product, warehouse.lot_stock_id, 100)
            common = dict(company_id=company.id, website_id=website.id, warehouse_id=warehouse.id,
                product_id=product.id, bucket_id=bucket.id, policy_id=policy.id)
            waiters = env['gt.bis.waitlist'].create([dict(common, email='perf-%s-%s@example.invalid' % (index,j),
                customer_identity_key='perf-%s-%s@example.invalid' % (index,j), verified_at=old,
                consent_at=old, registered_at=old, state='expired' if j < 50 else 'waiting') for j in range(100)])
            all_waiters |= waiters
            # Explicit synthetic history, never financial purchase evidence.
            offers = env['gt.bis.offer'].create([dict(common, waitlist_id=w.id, email=w.email,
                allocated_qty=1, state='expired', allocation_held=False, validity_hours_snapshot=24,
                issued_at=old, expires_at=old+timedelta(days=1), expired_at=old+timedelta(days=1)) for w in waiters[:50]])
            all_offers |= offers
        env['gt.bis.event'].create([dict(name='Synthetic benchmark audit', event_type='offer_expired',
            company_id=bucket.company_id.id, website_id=False, bucket_id=bucket.id,
            actor_id=env.uid, actor_type='system', event_datetime=old) for bucket in buckets for _ in range(200)])
        env.flush_all()
        env.cr.execute('ANALYZE gt_bis_waitlist, gt_bis_offer, gt_bis_event, gt_bis_stock_bucket')
        self.assertEqual(len(all_waiters), 10000)
        self.assertEqual(len(all_offers), 5000)
        result = dict(hardware=dict(platform=platform.platform(), cpu=platform.processor(),
            logical_cpus=psutil.cpu_count(), ram_bytes=psutil.virtual_memory().total),
            dataset=dict(companies=2, websites=4, warehouses=3, variants=100, registrations=10000, historical_offers=5000, audit_events=20000),
            setup_seconds=time.perf_counter()-started, measurements={})
        env.cr.execute('SELECT pg_database_size(current_database())')
        result['database_bytes'] = env.cr.fetchone()[0]
        def measure(name, operation):
            query_start = env.cr.sql_log_count
            start = time.perf_counter()
            value = operation()
            result['measurements'][name] = dict(seconds=time.perf_counter()-start, queries=env.cr.sql_log_count-query_start)
            return value
        dashboard = env['gt.bis.dashboard'].with_user(self.operator)
        env.invalidate_all()
        profile = cProfile.Profile()
        profile.enable()
        initial=measure('dashboard_initial', lambda:dashboard.get_dashboard({}))
        profile.disable()
        stream = io.StringIO()
        pstats.Stats(profile,stream=stream).sort_stats('cumulative').print_stats(60)
        output = Path(__file__).resolve().parents[1]/'.test/release'
        output.mkdir(parents=True, exist_ok=True)
        (output/'dashboard_profile.txt').write_text(stream.getvalue(),encoding='utf-8')
        filtered=measure('dashboard_filter', lambda:dashboard.get_dashboard({'website_id':self.site.id}))
        self.assertGreaterEqual(next(c['value'] for c in initial['cards'] if c['key']=='waiting'),5000)
        self.assertLessEqual(result['measurements']['dashboard_initial']['queries'],100)
        self.assertLessEqual(result['measurements']['dashboard_filter']['queries'],100)
        for data in (initial,filtered):
            for key,bound in (('demand',10),('upcoming',10),('events',15),('exceptions',10)):
                self.assertLessEqual(len(data[key]),bound)
        measure('product_demand', lambda:env['gt.bis.waitlist']._read_group([('eligible_for_allocation','=',True)], ['product_id'], ['requested_qty:sum','__count'], order='requested_qty:sum desc',limit=100))
        measure('live_stock_scope_demand', lambda:env['gt.bis.stock.bucket'].with_user(self.operator).search(
            [('id','in',buckets.ids)],limit=20).read(['waiting_registrations','requested_demand','live_allocatable_qty','live_shortage_qty']))
        measure('fifo_selection', lambda:buckets[0]._eligible_waiters())
        measure('expiry_batch', lambda:buckets[0]._expire(limit=200))
        measure('exception_retrieval', lambda:env['gt.bis.exception.report'].search_read([], ['category','severity'],limit=80))
        measure('notification_queue', lambda:env['gt.bis.notification'].search_read([('state','in',['created','queued','failed'])], ['state','next_retry_at'],limit=100))
        self.assertLessEqual(len(buckets[0]._eligible_waiters(limit=100000)), 200)
        (output/'performance.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
