"""Real independent transactions; run using .test/run_phase03_concurrency.py."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import re
import unittest
import uuid

from odoo import api, fields, SUPERUSER_ID
from odoo.exceptions import AccessError
from odoo.http.retrying import retrying


class CustomerConcurrency(unittest.TestCase):
    registry = None
    evidence = []

    def setUp(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            company = env.company
            warehouse = env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
            website = env['website'].create(dict(name='Phase3 race ' + uuid.uuid4().hex,
                company_id=company.id, warehouse_id=warehouse.id, domain='https://' + uuid.uuid4().hex + '.example.test'))
            product = env['product.product'].create(dict(name='Phase3 concurrent product', type='consu',
                is_storable=True, is_published=True, allow_out_of_stock_order=False, uom_id=env.ref('uom.product_uom_unit').id))
            policy = env['gt.bis.policy'].create(dict(name='Phase3 race', company_id=company.id,
                website_id=website.id, product_tmpl_id=product.product_tmpl_id.id))
            bucket = env['gt.bis.stock.bucket']._get_or_create(company, warehouse, product)
            c, selector = env['gt.bis.identity.challenge']._issue(website, product, 'race@example.com',
                'waitlist_registration', 'race-session', consent=True)
            n = env['gt.bis.notification'].search([('challenge_id', '=', c.id)])
            code = re.search(r'<strong[^>]*>([0-9]{8})</strong>', n.mail_id.body_html).group(1)
            self.company_id, self.website_id, self.bucket_id, self.challenge_id = company.id, website.id, bucket.id, c.id
            self.selector, self.code = selector, code
            cr.commit()

    def race(self, operations):
        barrier = Barrier(2, timeout=30)
        def worker(operation):
            attempts = 0
            with self.registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {'allowed_company_ids': [self.company_id]})
                cr.execute('SELECT pg_backend_pid()')
                pid = cr.fetchone()[0]
                def run():
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        cr.execute('SELECT count(*) FROM gt_bis_identity_challenge')
                        barrier.wait()
                    website = env['website'].browse(self.website_id)
                    if operation == 'verify':
                        return bool(env['gt.bis.identity.challenge']._verify(self.selector, self.code,
                            website, 'waitlist_registration', 'race-session'))
                    if operation == 'register':
                        return env['gt.bis.website.service']._register_verified(
                            env['gt.bis.identity.challenge'].browse(self.challenge_id), website).id
                    if operation == 'limit':
                        return env['gt.bis.rate.limit']._take(website, 'independent', 'same-identity', 1)
                    o = env['gt.bis.offer'].browse(self.offer_id)
                    if operation == 'invite':
                        return env['gt.bis.notification']._prepare('offer_invitation', offer=o).id
                    if operation == 'expire':
                        return bool(o.bucket_id._release_offer(o, now=o.expires_at))
                    try:
                        return bool(o._decline_verified(website, o.customer_identity_snapshot, self.digest))
                    except AccessError:
                        return False
                value = retrying(run, env, close_on_commit=False)
            return dict(pid=pid, attempts=attempts, result=value)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, operations))
        self.assertNotEqual(results[0]['pid'], results[1]['pid'])
        self.evidence.append(dict(test=self._testMethodName, workers=results))
        return results

    def test_T127_consumption(self):
        results = self.race(['verify', 'verify'])
        self.assertEqual(sum(r['result'] for r in results), 1)
        self.assertGreater(sum(r['attempts'] for r in results), 2)

    def test_registration_duplicate_race(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            env['gt.bis.identity.challenge']._verify(self.selector, self.code,
                env['website'].browse(self.website_id), 'waitlist_registration', 'race-session')
            cr.commit()
        results = self.race(['register', 'register'])
        self.assertEqual(results[0]['result'], results[1]['result'])
        with self.registry.cursor() as cr:
            cr.execute('SELECT count(*) FROM gt_bis_waitlist WHERE bucket_id=%s', [self.bucket_id])
            self.assertEqual(cr.fetchone()[0], 1)

    def test_T159_decline_expiry(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            c = env['gt.bis.identity.challenge'].browse(self.challenge_id)
            env['gt.bis.identity.challenge']._verify(self.selector, self.code, c.website_id,
                'waitlist_registration', 'race-session')
            waiter = env['gt.bis.website.service']._register_verified(c, c.website_id)
            b = waiter.bucket_id
            env['stock.quant']._update_available_quantity(b.product_id, b.warehouse_id.lot_stock_id, 1)
            offer = b._allocate()
            offer._rotate_token()
            self.offer_id, self.digest = offer.id, offer.token_digest
            cr.commit()
        results = self.race(['decline', 'expire'])
        self.assertEqual(sum(r['result'] for r in results), 1)
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            self.assertFalse(env['gt.bis.offer'].browse(self.offer_id).allocation_held)
            self.assertEqual(env['gt.bis.event'].search_count([('offer_id', '=', self.offer_id), ('event_type', '=', 'allocation_released')]), 1)

    def test_rate_workers(self):
        results = self.race(['limit', 'limit'])
        self.assertEqual(sum(r['result'] for r in results), 1)

    def test_invitation_race(self):
        self.prepare_offer()
        results = self.race(['invite', 'invite'])
        self.assertEqual(results[0]['result'], results[1]['result'])
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            self.assertEqual(env['gt.bis.notification'].search_count([('offer_id', '=', self.offer_id), ('notification_type', '=', 'offer_invitation')]), 1)

    def prepare_offer(self):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            c = env['gt.bis.identity.challenge'].browse(self.challenge_id)
            env['gt.bis.identity.challenge']._verify(self.selector, self.code, c.website_id,
                'waitlist_registration', 'race-session')
            waiter = env['gt.bis.website.service']._register_verified(c, c.website_id)
            b = waiter.bucket_id
            env['stock.quant']._update_available_quantity(b.product_id, b.warehouse_id.lot_stock_id, 1)
            self.offer_id = b._allocate().id
            cr.commit()

    def test_T175_invitation_transaction_rollback(self):
        self.prepare_offer()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            o = env['gt.bis.offer'].browse(self.offer_id)
            n = env['gt.bis.notification']._prepare('offer_invitation', offer=o)
            mail_id = n.mail_id.id
            cr.rollback()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            self.assertFalse(env['mail.mail'].browse(mail_id).exists())
            self.assertFalse(env['gt.bis.notification'].search_count([('offer_id', '=', self.offer_id)]))
            self.assertFalse(env['gt.bis.offer'].browse(self.offer_id).token_digest)
        self.evidence.append(dict(test=self._testMethodName, mail_and_token_rollback_from_fresh_transaction=True))
