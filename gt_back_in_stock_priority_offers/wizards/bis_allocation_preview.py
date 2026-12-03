import json
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError


class AllocationPreview(models.TransientModel):
    _name = 'gt.bis.allocation.preview'
    _description = 'Priority Allocation Stock Snapshot'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, default=lambda s:s.env.company)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True)
    snapshot = fields.Text(readonly=True)

    def _authorize(self):
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError('Priority manager required for stock previews.')
        for record in self:
            if record.company_id not in self.env.companies or record.warehouse_id.company_id != record.company_id:
                raise AccessError('Preview is outside the authorized company scope.')
            if record.product_id.company_id and record.product_id.company_id != record.company_id:
                raise ValidationError('Product company mismatch.')

    @api.model_create_multi
    def create(self, vals_list):
        self._authorize()
        result = super().create(vals_list)
        result._authorize()
        return result

    def write(self, vals):
        self._authorize()
        result = super().write(vals)
        self._authorize()
        return result

    def action_preview(self):
        self.ensure_one()
        self._authorize()
        bucket = self.env['gt.bis.stock.bucket'].search([
            ('company_id', '=', self.company_id.id), ('warehouse_id', '=', self.warehouse_id.id),
            ('product_id', '=', self.product_id.id),
        ], limit=1)
        if not bucket:
            raise ValidationError('No configured canonical bucket exists for this product and warehouse.')
        try:
            data = bucket.sudo().with_company(self.company_id)._preview()
        except ValidationError as error:
            data = dict(warning=str(error))
        self.snapshot = json.dumps(data, indent=2)
        return dict(type='ir.actions.act_window', res_model=self._name,
                    res_id=self.id, view_mode='form', target='new')
