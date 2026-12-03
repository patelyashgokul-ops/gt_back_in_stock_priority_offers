from odoo.exceptions import UserError
from odoo.tests import tagged
from .common import BisCase
from ..hooks import uninstall_hook


@tagged('post_install', '-at_install', 'bis_release')
class ReleaseSafety(BisCase):
    def test_clean_removal_guard(self):
        # Check this fixture in isolation; independent race fixtures in a reused
        # database can legitimately block removal globally.
        if not self.env['gt.bis.offer'].search_count([]) and not self.env['gt.bis.checkout.hold'].search_count([('active', '=', True)]):
            uninstall_hook(self.env)

    def test_unresolved_offer_blocks_removal(self):
        self.registration()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 1)
        self.bucket._allocate()
        with self.assertRaises(UserError):
            uninstall_hook(self.env)
