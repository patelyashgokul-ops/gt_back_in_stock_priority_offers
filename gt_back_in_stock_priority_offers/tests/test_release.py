from odoo.exceptions import AccessDenied, UserError
from odoo.tests import tagged
from .common import BisCase
from ..hooks import uninstall_hook


@tagged('post_install', '-at_install', 'bis_release')
class ReleaseSafety(BisCase):
    def test_clean_removal_guard(self):
        # The release suite uses a clean, isolated DB. Committed race fixtures
        # are deliberately tested afterward, in their own concurrency run.
        uninstall_hook(self.env)

    def test_unresolved_offer_blocks_removal(self):
        self.registration()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        self.bucket._allocate()
        with self.assertRaises(UserError):
            uninstall_hook(self.env)
        module = self.env['ir.module.module'].search([('name','=','gt_back_in_stock_priority_offers')])
        with self.assertRaises(UserError):
            module.button_uninstall()
        self.assertEqual(module.state, 'installed')

    def test_financial_review_without_active_hold_blocks_removal(self):
        from ..models.bis_checkout_service import internal
        order = self.env['sale.order'].create({'partner_id': self.partner.id})
        internal(order).write({'gt_bis_financial_exception': True})
        with self.assertRaises(UserError):
            uninstall_hook(self.env)

    def test_uninstall_preserves_native_admin_authorization(self):
        module = self.env['ir.module.module'].search([('name','=','gt_back_in_stock_priority_offers')])
        with self.assertRaises(AccessDenied):
            module.with_user(self.manager).button_uninstall()
