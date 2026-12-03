from datetime import timedelta
from odoo import fields
from odoo.tests.common import TransactionCase, new_test_user
from odoo.exceptions import AccessError, ValidationError


class BrowserCleanupMixin:
    """Tolerate already-exited Windows Chrome children during native cleanup.

    Native browser assertions still execute and propagate. No response, browser
    result or success marker is replaced. Scope is this isolated test process.
    """
    def browser_js(self, *args, **kwargs):
        import psutil
        from contextlib import ExitStack
        from unittest.mock import patch
        from odoo.tests.common import ChromeBrowser

        original_name = psutil.Process.name
        original_status = psutil.Process.status
        original_kill = psutil.Process.kill
        original_wait = ChromeBrowser._wait_code_ok

        def capture_success(browser, *capture_args, **capture_kwargs):
            result = original_wait(browser, *capture_args, **capture_kwargs)
            browser.take_screenshot(prefix='release_').result(timeout=15)
            return result

        def name(process):
            try:
                return original_name(process)
            except psutil.NoSuchProcess:
                return '<already exited>'

        def status(process):
            try:
                return original_status(process)
            except psutil.NoSuchProcess:
                return psutil.STATUS_DEAD

        def kill(process):
            try:
                return original_kill(process)
            except psutil.NoSuchProcess:
                return None

        with ExitStack() as stack:
            stack.enter_context(patch.object(psutil.Process, 'name', name))
            stack.enter_context(patch.object(psutil.Process, 'status', status))
            stack.enter_context(patch.object(psutil.Process, 'kill', kill))
            stack.enter_context(patch.object(ChromeBrowser, '_wait_code_ok', capture_success))
            return super().browser_js(*args, **kwargs)

class BisCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        e = cls.env
        cls.a = e.company
        cls.b = e['res.company'].create({'name':'BIS Company B'})
        cls.wa = e['stock.warehouse'].search([('company_id','=',cls.a.id)],limit=1)
        cls.wb = e['stock.warehouse'].search([('company_id','=',cls.b.id)],limit=1)
        if not cls.wb: cls.wb=e['stock.warehouse'].create({'name':'B warehouse','code':'BISB','company_id':cls.b.id})
        cls.wa2=e['stock.warehouse'].create({'name':'A second warehouse','code':'BISA2','company_id':cls.a.id})
        cls.site=e['website'].create({'name':'BIS A','company_id':cls.a.id,'warehouse_id':cls.wa.id})
        cls.site2=e['website'].create({'name':'BIS A shared','company_id':cls.a.id,'warehouse_id':cls.wa.id})
        cls.site3=e['website'].create({'name':'BIS A separate','company_id':cls.a.id,'warehouse_id':cls.wa2.id})
        cls.siteb=e['website'].create({'name':'BIS B','company_id':cls.b.id,'warehouse_id':cls.wb.id})
        cls.product=e['product.product'].create({'name':'Priority unit','type':'consu','is_storable':True,'sale_ok':True,'allow_out_of_stock_order':False,'uom_id':e.ref('uom.product_uom_unit').id})
        attr=e['product.attribute'].create({'name':'BIS Size'})
        values=e['product.attribute.value'].create([{'name':n,'attribute_id':attr.id} for n in ('Small','Large')])
        cls.variant_template=e['product.template'].create({'name':'BIS variants','type':'consu','is_storable':True,'allow_out_of_stock_order':False,'uom_id':e.ref('uom.product_uom_unit').id,'attribute_line_ids':[(0,0,{'attribute_id':attr.id,'value_ids':[(6,0,values.ids)]})]})
        cls.service=e['product.product'].create({'name':'Service','type':'service'})
        cls.partner=e['res.partner'].create({'name':'Verified synthetic customer','email':'verified@example.com'})
        cls.policy=cls.make_policy()
        cls.bucket=e['gt.bis.stock.bucket'].sudo().create({'company_id':cls.a.id,'warehouse_id':cls.wa.id,'product_id':cls.product.id})
        cls.portal=new_test_user(e,login='bis_portal',groups='base.group_portal')
        cls.ordinary=new_test_user(e,login='bis_ordinary')
        cls.operator=new_test_user(e,login='bis_operator',groups='gt_back_in_stock_priority_offers.group_operator')
        cls.manager=new_test_user(e,login='bis_manager',groups='gt_back_in_stock_priority_offers.group_manager')

    @classmethod
    def make_policy(cls, **kw):
        vals={'name':'Priority','company_id':cls.a.id,'website_id':cls.site.id,'product_tmpl_id':cls.product.product_tmpl_id.id}
        vals.update(kw)
        return cls.env['gt.bis.policy'].sudo().create(vals)

    def registration(self, **kw):
        vals={'company_id':self.a.id,'website_id':self.site.id,'warehouse_id':self.wa.id,'product_id':self.product.id,'policy_id':self.policy.id,'bucket_id':self.bucket.id,'partner_id':self.partner.id,'email':'verified@example.com','verified_at':fields.Datetime.now(),'customer_identity_key':'verified@example.com','state':'waiting','consent_at':fields.Datetime.now()}
        vals.update(kw)
        return self.env['gt.bis.waitlist'].sudo().create(vals)

    def offer(self, waitlist=None, **kw):
        w=waitlist or self.registration()
        now=fields.Datetime.now()
        vals={f:w[f].id for f in ('company_id','website_id','warehouse_id','product_id','policy_id','bucket_id','partner_id')}
        vals.update({'waitlist_id':w.id,'email':w.email,'allocated_qty':1,'validity_hours_snapshot':24,'issued_at':now,'expires_at':now+timedelta(hours=24)})
        vals.update(kw)
        return self.env['gt.bis.offer'].sudo().create(vals)

    def invalid(self, call, exception=ValidationError):
        with self.assertRaises(exception), self.cr.savepoint(): call()
