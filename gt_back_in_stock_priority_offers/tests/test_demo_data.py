"""Optional demo XML through the native loader, with network/mail forbidden."""
from unittest.mock import patch
from odoo import tools
from odoo.tests import tagged
from .common import BisCase


@tagged('post_install', '-at_install', 'bis_reporting')
class OptionalDemo(BisCase):
    def test_T363_T364_safe_demo_loader(self):
        before = {model:self.env[model].search_count([]) for model in (
            'payment.transaction','gt.bis.offer','gt.bis.notification')}
        with patch('requests.sessions.Session.request', side_effect=AssertionError('External network during demo')),\
                patch.object(type(self.env['ir.mail_server']), 'send_email', side_effect=AssertionError('External mail during demo')):
            tools.convert_file(self.env,'gt_back_in_stock_priority_offers','demo/bis_demo_data.xml',{},mode='init',noupdate=True,kind='demo')
        templates = self.env['product.template'].search([('name','like','[DEMO]%')])
        self.assertEqual(len(templates),5)
        self.assertFalse(templates.filtered('is_published'))
        self.assertEqual(self.env.ref('gt_back_in_stock_priority_offers.demo_customer').email,'retail-demo@example.invalid')
        for model,count in before.items():
            self.assertEqual(self.env[model].search_count([]),count)
        self.assertFalse(self.env['gt.bis.policy'].search([('product_tmpl_id','in',templates.ids)]))
