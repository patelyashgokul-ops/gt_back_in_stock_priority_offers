"""Native backend release surfaces, with screenshots from real Chromium."""
from odoo.tests import HttpCase, tagged
from .common import BisCase, BrowserCleanupMixin


@tagged('post_install', '-at_install', 'bis_release_ui')
class ReleaseUi(BrowserCleanupMixin, BisCase, HttpCase):
    def test_manager_cancellation_dialog(self):
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,1)
        offer=self.offer()
        action=self.env['ir.actions.act_window'].create(dict(name='Offer cancellation',
            res_model='gt.bis.offer',res_id=offer.id,view_mode='form'))
        self.browser_js('/odoo/action-%s'%action.id,"""
            (async () => {
                document.querySelector('button[name=action_cancel_priority_offer]').click();
                for (let i=0;i<150 && !document.querySelector('.modal textarea');i++) await new Promise(r=>setTimeout(r,100));
                const reason=document.querySelector('.modal textarea');
                if (!reason) throw new Error('Cancellation dialog missing');
                reason.value='Manager verified a non-financial customer cancellation.';
                reason.dispatchEvent(new Event('input',{bubbles:true}));
                reason.dispatchEvent(new Event('change',{bubbles:true}));
                document.querySelector('.modal button[name=action_cancel_offer]').click();
                const released=()=>!document.querySelector('.modal textarea') && document.querySelector('.o_field_widget[name=allocation_held] input')?.checked===false;
                for (let i=0;i<150 && !released();i++) await new Promise(r=>setTimeout(r,100));
                if (!released()) throw new Error('Audited cancellation did not complete');
                console.log('test successful');
            })();
        """,ready="Boolean(document.querySelector('button[name=action_cancel_priority_offer]'))",login=self.manager.login,timeout=90)
        self.env.invalidate_all()
        self.assertEqual(offer.state,'cancelled')
        self.assertFalse(offer.allocation_held)

    def test_release_backend_surfaces(self):
        registration = self.registration()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        self.bucket._allocate()
        self.env['gt.bis.notification']._prepare('waitlist_confirmation', waitlist=registration)
        for name in ('action_waitlist', 'action_offer', 'action_event',
                'action_notification', 'action_policy', 'action_demand_scopes',
                'action_pending_offers', 'action_exceptions'):
            action = self.env.ref('gt_back_in_stock_priority_offers.'+name)
            self.browser_js('/odoo/action-%s' % action.id, """
                if (!document.querySelector('.o_list_view')) throw new Error('Native list missing');
                if (document.querySelector('.o_error_dialog')) throw new Error('Backend error dialog');
                console.log('test successful');
            """, ready="Boolean(document.querySelector('.o_list_view'))", login=self.manager.login, timeout=90)
        preview = self.env['gt.bis.allocation.preview'].with_user(self.manager).create({
            'company_id':self.a.id,'warehouse_id':self.wa.id,'product_id':self.product.id})
        preview.action_preview()
        action = self.env['ir.actions.act_window'].create(dict(name='Allocation Preview',
            res_model=preview._name,res_id=preview.id,view_mode='form'))
        self.browser_js('/odoo/action-%s' % action.id, """
            const snapshot=document.querySelector('.o_field_widget[name=snapshot]');
            if (!snapshot) throw new Error('Allocation snapshot missing');
            const data=JSON.parse(snapshot.querySelector('textarea')?.value || snapshot.textContent);
            if (data.allocatable!==0 || data.holds!==1 || !Array.isArray(data.queue))
                throw new Error('Incorrect rendered allocation snapshot');
            console.log('test successful');
        """, ready="Boolean(document.querySelector('.o_form_view'))",login=self.manager.login,timeout=90)

    def test_release_mobile_waitlist(self):
        self.browser_size='390x844'
        self.registration()
        action=self.env.ref('gt_back_in_stock_priority_offers.action_waitlist')
        self.browser_js('/odoo/action-%s' % action.id,"""
            if (document.documentElement.scrollWidth > innerWidth+1) throw new Error('Page overflow');
            console.log('test successful');
        """,ready="Boolean(document.querySelector('.o_list_view'))",login=self.operator.login,timeout=90)
