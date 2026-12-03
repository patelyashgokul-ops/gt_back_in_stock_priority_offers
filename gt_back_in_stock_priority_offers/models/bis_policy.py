from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Policy(models.Model):
    _name = 'gt.bis.policy'
    _description = 'Priority Policy'
    _check_company_auto = True
    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s:s.env.company)
    website_id = fields.Many2one('website', required=True, check_company=True)
    product_tmpl_id = fields.Many2one('product.template', required=True, check_company=True)
    offer_validity_hours = fields.Float(default=24, required=True)
    offer_quantity = fields.Integer(default=1, required=True)
    reminder_enabled = fields.Boolean()
    reminder_before_expiry_hours = fields.Float(default=2)
    allow_waitlist = fields.Boolean(default=True)
    automation_enabled = fields.Boolean(default=False, readonly=True)
    description = fields.Text()
    shortage_manager_id = fields.Many2one('res.users', check_company=True, help='Optional internal manager activity when a stock shortage begins.')
    _scope_unique = models.UniqueIndex('(company_id, website_id, product_tmpl_id) WHERE active', 'An active policy already exists.')

    def _authorize(self):
        if not self.env.su and not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError('Priority manager required.')

    @api.model_create_multi
    def create(self, vals_list):
        self._authorize()
        for vals in vals_list:
            if 'offer_quantity' in vals and vals['offer_quantity'] != int(vals['offer_quantity']):
                raise ValidationError('Whole quantities required.')
        return super().create(vals_list)

    def write(self, vals):
        self._authorize()
        if 'offer_quantity' in vals and vals['offer_quantity'] != int(vals['offer_quantity']):
            raise ValidationError('Whole quantities required.')
        if {'company_id','website_id','product_tmpl_id'} & vals.keys() and self.env['gt.bis.waitlist'].sudo().search_count([('policy_id','in',self.ids)]):
            raise ValidationError('Policy scope with registration history is immutable.')
        intake_switch = bool(vals) and set(vals) <= {'allow_waitlist', 'automation_enabled'}
        if not intake_switch and self.env['gt.bis.offer'].sudo().search_count([('policy_id','in',self.ids),('allocation_held','=',True)]):
            raise ValidationError('Resolve outstanding allocations before changing policy.')
        return super().write(vals)

    def action_enable_allocations(self):
        self._authorize()
        for policy in self:
            policy.website_id._bis_operational_check()
            if not policy.website_id.sudo().bis_production_enabled:
                raise ValidationError('Explicit website activation is required.')
        return self.write({'automation_enabled': True, 'allow_waitlist': True})

    def action_stop_allocations(self):
        self._authorize()
        return self.write({'automation_enabled': False, 'allow_waitlist': False})

    def unlink(self):
        raise AccessError('Archive policies instead.')

    def copy(self, default=None):
        raise AccessError('Create a policy explicitly.')

    @api.constrains('offer_validity_hours','offer_quantity','reminder_enabled','reminder_before_expiry_hours','website_id','company_id','product_tmpl_id','active','automation_enabled','shortage_manager_id')
    def _validate(self):
        import math
        unit = self.env.ref('uom.product_uom_unit')
        for r in self:
            if r.shortage_manager_id and (not r.shortage_manager_id.has_group('gt_back_in_stock_priority_offers.group_manager') or r.company_id not in r.shortage_manager_id.company_ids):
                raise ValidationError('Shortage notifications require an authorized company manager.')
            if not math.isfinite(r.offer_validity_hours) or not 0 < r.offer_validity_hours <= 720 or r.offer_quantity <= 0:
                raise ValidationError('Use a positive whole quantity and duration up to 720 hours.')
            if r.reminder_enabled and not 0 < r.reminder_before_expiry_hours < r.offer_validity_hours:
                raise ValidationError('Reminder must precede expiry within the offer duration.')
            if r.website_id.company_id != r.company_id or not r.website_id.warehouse_id or r.website_id.warehouse_id.company_id != r.company_id:
                raise ValidationError('Configure a warehouse and website in the policy company.')
            t = r.product_tmpl_id
            if ('bom_ids' in t._fields and t.bom_ids.filtered(lambda b:b.type == 'phantom')):
                raise ValidationError('Kits are unsupported.')
            if t.type != 'consu' or not t.is_storable or not t.sale_ok or t.uom_id != unit or t.tracking:
                raise ValidationError('Only untracked whole-unit inventory goods are supported.')
            if t.company_id and t.company_id != r.company_id or t.website_id and t.website_id != r.website_id:
                raise ValidationError('Product is unavailable to this scope.')
            if r.active and t.allow_out_of_stock_order:
                raise ValidationError('Disable selling out of stock first.')
            if r.automation_enabled and not r.website_id.sudo().bis_production_enabled:
                raise ValidationError('Explicit verified website activation is required before enabling allocations.')
