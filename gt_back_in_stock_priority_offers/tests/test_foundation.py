from datetime import timedelta
from psycopg2.errors import UniqueViolation
from odoo import fields
from odoo.tests import tagged
from odoo.exceptions import AccessError, ValidationError
from .common import BisCase

@tagged('post_install','-at_install')
class TestFoundation(BisCase):
    def test_T01_policy(self): self.assertEqual(self.policy.offer_quantity,1)
    def test_T02_duration(self):
        for v in (0,-1,721): self.invalid(lambda:self.policy.write({'offer_validity_hours':v}))
    def test_T03_quantity(self): self.invalid(lambda:self.policy.write({'offer_quantity':0}))
    def test_T04_reminder(self): self.invalid(lambda:self.policy.write({'reminder_enabled':True,'reminder_before_expiry_hours':25}))
    def test_T05_service(self): self.invalid(lambda:self.policy.write({'product_tmpl_id':self.service.product_tmpl_id.id}))
    def test_T06_conflict(self): self.invalid(lambda:self.make_policy(),UniqueViolation)
    def test_T07_company(self): self.invalid(lambda:self.policy.write({'website_id':self.siteb.id}))
    def test_T08_unsafe(self):
        self.offer(); self.invalid(lambda:self.policy.write({'offer_quantity':2}))
    def test_T09_out_of_stock(self): self.invalid(lambda:self.product.write({'allow_out_of_stock_order':True}))
    def test_T10_registration(self): self.assertEqual(self.registration().state,'waiting')
    def test_T11_variant(self):
        self.assertEqual(len(self.variant_template.product_variant_ids),2)
        other=self.variant_template.product_variant_ids[0]
        self.invalid(lambda:self.registration(product_id=other.id))
    def test_T12_normalize(self): self.assertEqual(self.registration(email='Verified@EXAMPLE.COM').email_normalized,'verified@example.com')
    def test_T13_duplicate(self):
        self.registration(); self.invalid(lambda:self.registration(),UniqueViolation)
    def test_T14_fifo_immutable(self):
        r=self.registration(); self.invalid(lambda:r.with_user(self.manager).write({'registered_at':fields.Datetime.now()}),AccessError)
    def test_T15_order(self):
        r=self.registration(); s=self.registration(email='second@example.com',customer_identity_key='second@example.com',registered_at=r.registered_at)
        self.assertEqual(self.env['gt.bis.waitlist'].search([('id','in',(r|s).ids)]).ids,[r.id,s.id])
    def test_T16_unverified(self):
        r=self.registration(verified_at=False,customer_identity_key=False,state='unverified'); self.invalid(lambda:self.offer(r))
    def test_T17_rejoin(self):
        old=self.registration(state='expired',registered_at=fields.Datetime.now()-timedelta(days=1)); new=self.registration(); self.assertGreater(new.registered_at,old.registered_at)
    def test_T18_scope(self): self.invalid(lambda:self.registration(warehouse_id=self.wb.id))
    def test_T19_bucket_unique(self): self.invalid(lambda:self.env['gt.bis.stock.bucket'].sudo().create({'company_id':self.a.id,'warehouse_id':self.wa.id,'product_id':self.product.id}),UniqueViolation)
    def test_T20_shared(self):
        p=self.make_policy(website_id=self.site2.id)
        r=self.registration(website_id=self.site2.id,policy_id=p.id)
        self.assertEqual(r.bucket_id,self.bucket)
    def test_T21_separate(self):
        b=self.env['gt.bis.stock.bucket'].sudo().create({'company_id':self.a.id,'warehouse_id':self.wa2.id,'product_id':self.product.id}); self.assertNotEqual(b,self.bucket)
    def test_T22_identity(self): self.invalid(lambda:self.bucket._service_write({'warehouse_id':self.wa2.id}))
    def test_T23_positive(self): self.invalid(lambda:self.offer(allocated_qty=0))
    def test_T24_limit(self): self.invalid(lambda:self.offer(allocated_qty=2))
    def test_T25_offer_scope(self): self.invalid(lambda:self.offer(website_id=self.site2.id))
    def test_T26_expiry(self): self.invalid(lambda:self.offer(expires_at=fields.Datetime.now()-timedelta(hours=1)))
    def test_T27_unresolved(self):
        r=self.registration(); self.offer(r); self.invalid(lambda:self.offer(r),UniqueViolation)
    def test_T28_transition(self):
        o=self.offer(); self.invalid(lambda:o._transition('active'))
        # Phase 2 enforces real time expiry; an unexpired offer cannot release.
        self.assertFalse(o._transition('expired'))
        o.bucket_id._release_offer(o, now=o.expires_at)
        self.invalid(lambda:o._transition('claimed'))
    def test_T29_purchase(self): self.invalid(lambda:self.offer(state='purchased',allocation_held=False))
    def test_T30_digest(self):
        o=self.offer(); token=o._rotate_token(); self.assertNotEqual(token,o.token_digest); self.assertTrue(o._check_token(token,'verified@example.com')); self.assertFalse(o._check_token(token,'other@example.com'))
    def test_T31_tokens(self):
        o=self.offer(); old=o._rotate_token(); token=o._rotate_token(); self.assertFalse(o._check_token(old,'verified@example.com'))
        o._revoke_token(); self.assertFalse(o._check_token(token,'verified@example.com'))
        token=o._rotate_token(); o._consume_token(token,'verified@example.com'); self.invalid(lambda:o._consume_token(token,'verified@example.com')); self.invalid(lambda:o._rotate_token())
    def test_T32_snapshot(self):
        o=self.offer(); self.invalid(lambda:o.write({'allocated_qty':2}),AccessError)
    def test_T33_payment(self):
        o=self.offer(); o._transition('claimed'); o._transition('payment_pending'); self.invalid(lambda:o._transition('expired')); o._transition('exception'); self.assertTrue(o.allocation_held)
    def test_T34_ordinary(self): self.invalid(lambda:self.policy.with_user(self.ordinary).read(['name']),AccessError)
    def test_T35_operator(self): self.invalid(lambda:self.policy.with_user(self.operator).write({'name':'Changed'}),AccessError)
    def test_T36_manager(self):
        p=self.policy.with_user(self.manager); p.write({'name':'Managed'}); self.assertEqual(p.name,'Managed')
    def test_T37_fabrication(self): self.invalid(lambda:self.env['gt.bis.offer'].with_user(self.manager).create({}),AccessError)
    def test_T38_state(self):
        o=self.offer(); self.invalid(lambda:o.with_user(self.manager).write({'state':'purchased'}),AccessError)
    def test_T39_digest_access(self):
        o=self.offer(); self.invalid(lambda:o.with_user(self.operator).read(['token_digest']),AccessError)
    def test_T40_audit(self):
        e=self.env['gt.bis.event'].sudo().create({'name':'Fixture exception','company_id':self.a.id,'actor_id':self.manager.id,'actor_type':'user','event_type':'exception_detected'})
        for user in (self.operator,self.manager):
            self.invalid(lambda:e.with_user(user).write({'message':'rewrite'}),AccessError); self.invalid(lambda:e.with_user(user).unlink(),AccessError)
    def test_T41_company_read(self):
        p=self.make_policy(company_id=self.b.id,website_id=self.siteb.id)
        self.invalid(lambda:p.with_user(self.manager).with_context(allowed_company_ids=[self.a.id]).read(['name']),AccessError)
    def test_T42_public_portal(self):
        for user in (self.env.ref('base.public_user'),self.portal):
            for model in ('policy','waitlist','offer','event','stock.bucket'):
                self.invalid(lambda:self.env['gt.bis.'+model].with_user(user).search([]),AccessError)
    def test_T43_context_bypass(self):
        r=self.registration()
        self.invalid(lambda:r.with_user(self.manager).with_context(bis_internal=True,tracking_disable=True).write({'registered_at':fields.Datetime.now()}),AccessError)
        self.invalid(lambda:r.with_user(self.manager)._service_write({'state':'purchased'}),AccessError)
    def test_T44_registry(self):
        for n in ('policy','waitlist','offer','event','stock.bucket'): self.assertIn('gt.bis.'+n,self.env.registry)
    def test_T45_manifest(self): self.assertTrue(self.env.ref('gt_back_in_stock_priority_offers.action_offer'))
    def test_T46_access(self):
        a=self.env['ir.access'].search([('model_id.model','=','gt.bis.offer')]); self.assertEqual(len(a),2)
    def test_T47_views(self):
        for k in ('policy','waitlist','offer','event'):
            for t in ('list','form','search'): self.assertTrue(self.env.ref('gt_back_in_stock_priority_offers.'+k+'_'+t).arch_db)
        self.assertTrue(self.env.ref('gt_back_in_stock_priority_offers.menu_root'))
    def test_T48_disabled(self):
        self.assertFalse(self.policy.automation_enabled); self.invalid(lambda:self.policy.write({'automation_enabled':True}))

    def test_retention(self):
        r=self.registration(verified_at=False,customer_identity_key=False,state='unverified',unverified_expires_at=fields.Datetime.now()-timedelta(hours=1))
        self.env['gt.bis.waitlist'].sudo()._expire_unverified()
        self.assertEqual(r.state,'cancelled')
        self.assertFalse(r.partner_id)
        self.assertEqual(r.email,'erased@example.invalid')

    def test_audit_transition(self):
        o=self.offer(); o._transition('claimed')
        event=self.env['gt.bis.event'].search([('offer_id','=',o.id)])
        self.assertEqual(len(event),1)
        self.assertEqual(event.previous_state,'active')
        self.assertEqual(event.new_state,'claimed')
        self.assertEqual(event.actor_id.id,self.env.uid)

    def test_fraction_rejection(self):
        self.invalid(lambda:self.policy.write({'offer_quantity':1.5}))
        self.invalid(lambda:self.registration(requested_qty=0.5))
        self.invalid(lambda:self.offer(allocated_qty=0.5))

    def test_import_denied(self):
        result=self.env['gt.bis.waitlist'].with_user(self.manager).load(['name','email'],[['Crafted import','import@example.com']])
        self.assertFalse(result['ids'])
        self.assertTrue(result['messages'])

    def test_manager_company_create_denied(self):
        self.invalid(lambda:self.env['gt.bis.policy'].with_user(self.manager).with_context(allowed_company_ids=[self.a.id]).create({'name':'Forbidden B','company_id':self.b.id,'website_id':self.siteb.id,'product_tmpl_id':self.product.product_tmpl_id.id}),AccessError)

    def test_policy_historical_scope(self):
        self.registration(state='cancelled')
        self.invalid(lambda:self.policy.write({'website_id':self.site2.id}))
