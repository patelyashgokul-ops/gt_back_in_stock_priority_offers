"""Reject unsafe native uninstall scheduling before Odoo commits its state."""
from odoo import models
from odoo.addons.base.models.ir_module import assert_log_admin_access

from ..hooks import uninstall_hook


class IrModuleModule(models.Model):
    _inherit = 'ir.module.module'

    @assert_log_admin_access
    def button_uninstall(self):
        removing = self | self.downstream_dependencies()
        if 'gt_back_in_stock_priority_offers' in removing.mapped('name'):
            uninstall_hook(self.env)
        return super().button_uninstall()
