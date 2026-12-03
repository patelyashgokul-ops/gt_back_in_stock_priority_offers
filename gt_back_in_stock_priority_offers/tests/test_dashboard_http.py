"""Actual Odoo 20 Chromium rendering; browser console errors fail natively."""
from unittest.mock import patch
from odoo.tests import HttpCase, tagged
from odoo.tests.common import ChromeBrowser
from .common import BisCase, BrowserCleanupMixin


@tagged('post_install', '-at_install', 'bis_reporting_ui')
class DashboardHttp(BrowserCleanupMixin, BisCase, HttpCase):
    def form_action(self, record):
        return self.env['ir.actions.act_window'].create(dict(name='Isolated native form verification',
            res_model=record._name,res_id=record.id,view_mode='form'))

    def run_dashboard(self, code):
        action = self.env.ref('gt_back_in_stock_priority_offers.action_dashboard')
        original = ChromeBrowser._wait_code_ok
        def capture(browser, *args, **kw):
            result = original(browser, *args, **kw)
            browser.take_screenshot(prefix='phase05_').result(timeout=15)
            return result
        with patch.object(ChromeBrowser, '_wait_code_ok', capture):
            self.browser_js('/odoo/action-%s' % action.id, code,
                ready="Boolean(document.querySelector('.gt_bis_dashboard [data-kpi=waiting]'))",
                login=self.operator.login, timeout=90)

    def test_T355_T358_empty_dashboard(self):
        self.run_dashboard("""
            const root = document.querySelector('.gt_bis_dashboard');
            if (!root.textContent.includes('No eligible customers are waiting')) throw new Error('Missing empty state');
            if (root.querySelectorAll('[data-kpi]').length !== 9) throw new Error('Incorrect restricted KPI count');
            if (root.querySelector('[data-kpi=sales]')) throw new Error('Restricted financial data visible');
            if (root.querySelector('select[name=period]').value !== 'last30') throw new Error('Incorrect default period control');
            if (!root.querySelector('[data-kpi=waiting] .oi[data-icon=group]')) throw new Error('Native KPI icon missing');
            if (!root.querySelector('[data-kpi=conversion]').textContent.includes('N/A')) throw new Error('Incorrect empty conversion');
            console.log('test successful');
        """)

    def test_T356_T359_filter_and_drilldown(self):
        self.registration()
        self.run_dashboard("""
            (async () => {
                const root = document.querySelector('.gt_bis_dashboard');
                if (!root.querySelector('[data-kpi=waiting] strong').textContent.includes('1')) throw new Error('Missing registration');
                const period = root.querySelector('select[name=period]');
                period.value = 'all'; period.dispatchEvent(new Event('change', {bubbles:true}));
                root.querySelector('form').dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
                await new Promise(resolve => setTimeout(resolve, 100));
                for (let i=0; i<150 && root.getAttribute('aria-busy') !== 'false'; i++) await new Promise(resolve => setTimeout(resolve, 100));
                if (root.getAttribute('aria-busy') !== 'false') throw new Error('Filter did not settle');
                root.querySelector('[data-kpi=waiting]').click();
                for (let i=0; i<100 && !document.querySelector('.o_list_view'); i++) await new Promise(resolve => setTimeout(resolve, 100));
                if (!document.querySelector('.o_list_view')) throw new Error('Drilldown failed');
                console.log('test successful');
            })();
        """)

    def test_T357_responsive(self):
        self.browser_size = '390x844'
        self.run_dashboard("""
            const root = document.querySelector('.gt_bis_dashboard');
            if (root.scrollWidth > root.clientWidth + 1) throw new Error('Dashboard overflows the mobile viewport');
            if (root.querySelectorAll('form label').length < 7) throw new Error('Missing scope controls');
            if (getComputedStyle(root.querySelector('.bis_kpis')).display !== 'grid') throw new Error('KPI grid missing');
            const button = root.querySelector('[data-kpi=waiting]');
            button.focus();
            if (document.activeElement !== button) throw new Error('KPI not keyboard focusable');
            console.log('test successful');
        """)

    def test_T332_native_pivot_and_graph(self):
        self.offer()
        action = self.env.ref('gt_back_in_stock_priority_offers.action_offer_report')
        self.browser_js('/odoo/action-%s' % action.id, """
            (async () => {
                const pivot = document.querySelector('.o_pivot_view');
                if (!pivot) throw new Error('Native pivot did not render');
                const graph = document.querySelector('.o_switch_view.o_graph');
                if (!graph) throw new Error('Native graph switch missing');
                graph.click();
                const rendered = () => {
                    const canvas = document.querySelector('.o_graph_view canvas');
                    return canvas && globalThis.Chart?.getChart(canvas);
                };
                for (let i=0;i<300 && !rendered();i++) await new Promise(resolve => setTimeout(resolve,100));
                if (!rendered()) throw new Error('Native graph canvas did not render');
                console.log('test successful');
            })();
        """,ready="Boolean(document.querySelector('.o_pivot_view'))",login=self.operator.login,timeout=90)

    def test_T346_native_company_switch(self):
        self.registration()
        self.operator.company_ids = [(4,self.b.id)]
        action = self.env.ref('gt_back_in_stock_priority_offers.action_dashboard')
        self.start_tour('/odoo/action-%s' % action.id,'bis_dashboard_company_switch',login=self.operator.login,timeout=90)

    def test_T359_exception_navigation(self):
        self.offer()
        self.bucket._reconcile()
        incident = self.env['gt.bis.exception.report'].search([('bucket_id','=',self.bucket.id)])
        self.assertTrue(incident)
        action = self.form_action(incident)
        self.browser_js('/odoo/action-%s' % action.id,"""
            (async () => {
                if (!document.querySelector('button[name=action_safe_recheck]')) throw new Error('Authorized safe recheck missing');
                document.querySelector('button[name=action_review_source]').click();
                for (let i=0;i<150 && !document.querySelector('button[name=action_recheck_availability]');i++) await new Promise(resolve => setTimeout(resolve,100));
                if (!document.querySelector('button[name=action_recheck_availability]')) throw new Error('Stock scope navigation failed');
                console.log('test successful');
            })();
        """,ready="Boolean(document.querySelector('button[name=action_review_source]'))",login=self.manager.login,timeout=90)
        self.assertTrue(self.bucket.shortage_open)

    def test_priority_policy_setup(self):
        action = self.form_action(self.policy)
        self.browser_js('/odoo/action-%s' % action.id,"""
            const quantity = document.querySelector('.o_field_widget[name=offer_quantity]');
            const automation = document.querySelector('.o_field_widget[name=automation_enabled] input');
            if (!quantity || !automation) throw new Error('Policy setup controls missing');
            if (automation.checked) throw new Error('Production allocation enabled by default');
            console.log('test successful');
        """,ready="Boolean(document.querySelector('.o_field_widget[name=offer_quantity]'))",login=self.manager.login,timeout=90)

    def test_sales_order_smartbuttons(self):
        self.manager.group_ids = [(4,self.env.ref('sales_team.group_sale_manager').id)]
        self.site.domain = 'https://backend-verification.example.test'
        self.product.write(dict(list_price=0,is_published=True,taxes_id=[(5,0,0)]))
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,1)
        offer = self.offer(); offer._rotate_token()
        order = self.env['gt.bis.checkout.service']._accept(offer,self.site,offer.customer_identity_snapshot,
            offer.token_digest,self.partner,{})
        order.action_confirm()  # Legitimate native zero-total checkout; no fabricated payment.
        self.assertEqual(offer.state,'purchased')
        action = self.form_action(order)
        self.browser_js('/odoo/action-%s' % action.id,"""
            (async () => {
                if (!document.querySelector('button[name=action_bis_waitlist]')) throw new Error('Waitlist smart button missing');
                document.querySelector('button[name=action_bis_offer]').click();
                for (let i=0;i<150 && !document.querySelector('.o_field_widget[name=allocated_qty]');i++) await new Promise(resolve => setTimeout(resolve,100));
                if (!document.querySelector('.o_field_widget[name=allocated_qty]')) throw new Error('Offer smart button navigation failed');
                console.log('test successful');
            })();
        """,ready="Boolean(document.querySelector('button[name=action_bis_offer]'))",login=self.manager.login,timeout=90)
