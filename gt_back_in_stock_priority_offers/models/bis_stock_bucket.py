from odoo import api, fields, models
from odoo.exceptions import ValidationError

class Bucket(models.Model):
    _name = 'gt.bis.stock.bucket'
    _inherit = ['gt.bis.protected', 'mail.thread', 'mail.activity.mixin']
    _description = 'Canonical Stock Scope'
    company_id = fields.Many2one('res.company', required=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True)
    active = fields.Boolean(default=True)
    last_checked_at = fields.Datetime()
    last_available_qty = fields.Float(help='Diagnostic cache only; never an allocation source.')
    last_error = fields.Text()
    _scope_unique = models.Constraint('UNIQUE(company_id, warehouse_id, product_id)', 'Stock scope already exists.')

    @api.constrains('company_id','warehouse_id','product_id')
    def _validate(self):
        for r in self:
            if r.warehouse_id.company_id != r.company_id or r.product_id.company_id and r.product_id.company_id != r.company_id:
                raise ValidationError('Bucket company mismatch.')

    def _service_write(self, vals):
        if {'company_id','warehouse_id','product_id'} & vals.keys():
            raise ValidationError('Bucket identity is immutable.')
        return super()._service_write(vals)
