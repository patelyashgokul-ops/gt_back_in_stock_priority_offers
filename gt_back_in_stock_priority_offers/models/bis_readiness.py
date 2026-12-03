"""Implementation contract plus explicit per-website operational activation."""
from urllib.parse import urlsplit

from odoo import api, fields, models, release
from odoo.exceptions import AccessError, UserError, ValidationError

from .bis_checkout_service import authorized, internal

# Code contract, not a setting or client context value. Supported provider
# preparation is local signing; all financial processing stays native Odoo.
IMPLEMENTATION_REVISION = '20.0.phase04.hosted.v1'


class Website(models.Model):
    _inherit = 'website'

    bis_production_enabled = fields.Boolean(default=False, readonly=True,
        groups='gt_back_in_stock_priority_offers.group_manager', copy=False)
    bis_existing_enabled = fields.Boolean(default=False, readonly=True, copy=False,
        groups='gt_back_in_stock_priority_offers.group_manager')
    bis_payment_provider_id = fields.Many2one('payment.provider',
        groups='gt_back_in_stock_priority_offers.group_manager', check_company=True)

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('bis_production_enabled') or v.get('bis_existing_enabled') for v in vals_list):
            raise AccessError('New websites require explicit verified activation.')
        return super().create(vals_list)

    def _bis_operational_check(self):
        self.ensure_one()
        site = self.sudo()
        if release.version_info[0] != 20 or not IMPLEMENTATION_REVISION:
            raise ValidationError('Verified Odoo 20 checkout implementation required.')
        site._bis_base_url()
        if not site.company_id.email or not self.env['ir.mail_server'].sudo().search_count([
                ('active', '=', True), ('smtp_host', '!=', False)]):
            raise ValidationError('Configure the company sender and an active outgoing email server.')
        provider = site.bis_payment_provider_id
        if (not provider or provider.company_id != site.company_id or not provider.active
                or not provider.is_live or not provider.is_published or provider.code != 'buckaroo'
                or not provider.buckaroo_website_key or not provider.buckaroo_secret_key):
            raise ValidationError('Configure a published live Buckaroo hosted provider in this company.')
        if provider.website_id and provider.website_id != site:
            raise ValidationError('The payment provider belongs to another website.')
        policies = self.env['gt.bis.policy'].sudo().search([('website_id', '=', site.id)])
        if not policies:
            raise ValidationError('Configure an eligible priority policy first.')
        for policy in policies:
            policy._validate()
            bucket = self.env['gt.bis.stock.bucket'].sudo().with_company(site.company_id).search([
                ('company_id', '=', site.company_id.id), ('warehouse_id', '=', site.warehouse_id.id),
                ('product_id', 'in', policy.product_tmpl_id.product_variant_ids.ids)])
            for scope in bucket:
                scope._validate_stock_scope()
            if not bucket:
                self.env['gt.bis.stock.bucket'].sudo().with_company(site.company_id).new(dict(
                    company_id=site.company_id.id, warehouse_id=site.warehouse_id.id,
                    product_id=policy.product_tmpl_id.product_variant_ids[:1].id, active=True))._validate_stock_scope()
        for model, names in {
                'sale.order': ('_cart_add', '_cart_update_line_quantity', '_is_cart_ready_for_payment', '_bis_prepare_payment'),
                'payment.transaction': ('_record', '_process', '_post_process_with_lock'),
                'website': ('_get_and_cache_current_cart', '_get_product_available_qty'),
        }.items():
            if not all(callable(getattr(self.env[model], name, None)) for name in names):
                raise ValidationError('A required checkout/payment extension point is unavailable.')
        self.env.cr.execute("SELECT conname FROM pg_constraint WHERE conname IN ('sale_order_bis_offer_unique', 'gt_bis_checkout_hold_order_scope_unique')")
        if len(self.env.cr.fetchall()) != 2:
            raise ValidationError('Required purchase uniqueness constraints are unavailable.')
        return True

    def _bis_manager(self):
        self.check_access('read')
        if (not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager')
                or any(site.company_id not in self.env.companies for site in self)):
            raise AccessError('Authorized website company manager required.')

    def action_bis_enable(self):
        self._bis_manager()
        for site in self:
            site._bis_operational_check()
        internal(self.sudo()).write({'bis_production_enabled': True, 'bis_existing_enabled': True})
        return True

    def action_bis_disable(self):
        self._bis_manager()
        self.env['gt.bis.policy'].sudo().search([('website_id', 'in', self.ids)]).write({
            'automation_enabled': False, 'allow_waitlist': False})
        internal(self.sudo()).write({'bis_production_enabled': False})
        return True

    def write(self, vals):
        if {'bis_production_enabled', 'bis_existing_enabled'} & vals.keys() and not authorized(self):
            raise AccessError('Use explicit verified website activation/deactivation.')
        return super().write(vals)

    def _bis_existing_ready(self):
        self.ensure_one()
        if self.sudo().bis_existing_enabled:
            if release.version_info[0] != 20 or not IMPLEMENTATION_REVISION:
                raise UserError('Verified checkout implementation required.')
            return True
        return self.env['gt.bis.stock.bucket']._assert_production_ready(self)


class Bucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    @api.model
    def _assert_production_ready(self, website=None):
        site = (website or self.env.website).sudo()
        if not site.bis_production_enabled:
            raise UserError('Priority production activation has not been explicitly authorized.')
        site._bis_operational_check()

    @api.model
    def _cron_process(self, operation):
        identity = self.env.ref('gt_back_in_stock_priority_offers.user_bis_scheduler')
        if self.env.uid != identity.id:
            raise AccessError('Restricted scheduler identity required.')
        sites = self.env['website'].sudo().search([
            ('company_id', 'in', self.env.companies.ids), ('bis_production_enabled', '=', True)])
        if not sites and operation == 'allocation':
            raise UserError('No website has authorized priority production activation.')
        for site in sites:
            site._bis_operational_check()
        # Expiry/reconciliation continue for existing obligations when intake stops.
        return self.sudo()._process_batch(operation)


