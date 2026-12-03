"""Actual Odoo 20 Chromium rendering; browser console errors fail natively."""
from unittest.mock import patch
from odoo.tests import HttpCase, tagged
from odoo.tests.common import ChromeBrowser
from .common import BisCase, BrowserCleanupMixin


@tagged('post_install', '-at_install', 'bis_reporting_ui')
class DashboardHttp(BrowserCleanupMixin, BisCase, HttpCase):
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
