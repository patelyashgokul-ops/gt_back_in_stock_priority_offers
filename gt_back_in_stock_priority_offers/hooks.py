"""Refuse ordinary module removal while website obligations remain."""
from odoo import _
from odoo.exceptions import UserError


def uninstall_hook(env):
    offers = env['gt.bis.offer'].sudo().with_context(active_test=False)
    unresolved = offers.search_count(['|', '|', '|', '|',
        ('allocation_held', '=', True), ('payment_obligation', '=', True),
        ('order_status_uncertain', '=', True),
        ('payment_exception', '!=', False),
        ('state', 'in', ['active', 'claimed', 'payment_pending', 'exception'])])
    commitments = env['gt.bis.checkout.hold'].sudo().search_count([('active', '=', True)])
    financial_review = env['sale.order'].sudo().search_count([('gt_bis_financial_exception', '=', True)])
    if unresolved or commitments or financial_review:
        raise UserError(_(
            'Resolve all priority offers, uncertain payments and active website checkout '
            'commitments before uninstalling Back-in-Stock Priority Offers. Stop new '
            'intake and allocation, keep reconciliation running, and review obligations '
            'with your payment provider. Do not edit protected records manually.'))
