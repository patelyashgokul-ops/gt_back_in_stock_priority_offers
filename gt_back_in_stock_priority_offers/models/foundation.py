from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Protected(models.AbstractModel):
    _name = 'gt.bis.protected'
    _description = 'Internal service boundary'
    _check_company_auto = True

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError('Creation requires an internal business service.')
        for vals in vals_list:
            for f in ('requested_qty','allocated_qty'):
                if f in vals and vals[f] != int(vals[f]):
                    raise ValidationError('Whole quantities required.')
        return super().create(vals_list)

    def write(self, vals):
        raise AccessError('Immutable business record; use an internal service.')

    def unlink(self):
        raise AccessError('Business history cannot be deleted.')

    def copy(self, default=None):
        raise AccessError('Business records cannot be copied.')

    def _service_write(self, vals):
        if not self.env.su:
            raise AccessError('Internal service required.')
        return super().write(vals)

    def _check_scope(self):
        for r in self:
            if r.website_id.company_id != r.company_id or r.warehouse_id.company_id != r.company_id:
                raise ValidationError('Website/warehouse company mismatch.')
            if r.product_id.company_id and r.product_id.company_id != r.company_id:
                raise ValidationError('Product company mismatch.')
            b = r.bucket_id
            if (b.company_id, b.warehouse_id, b.product_id) != (r.company_id, r.warehouse_id, r.product_id):
                raise ValidationError('Bucket scope mismatch.')
            if r.website_id.warehouse_id != r.warehouse_id:
                raise ValidationError('An explicit matching website warehouse is required.')
            if r.policy_id.company_id != r.company_id or r.policy_id.website_id != r.website_id or r.policy_id.product_tmpl_id != r.product_id.product_tmpl_id:
                raise ValidationError('Policy scope mismatch.')

    def _export_rows(self, fields, *, _is_toplevel_call=True):
        # Enforce this during recursive native exports as well as at the UI.
        secrets = {'token_digest', 'token_revision', 'secret_digest', 'selector',
                   'public_reference', 'token_issued_at', 'token_consumed_at', 'token_revoked_at'}
        for path in fields:
            parts = path.split('/') if isinstance(path, str) else path
            if any(part.split('@')[0] in secrets for part in parts):
                raise AccessError('Identity and invitation secrets cannot be exported.')
        return super()._export_rows(fields, _is_toplevel_call=_is_toplevel_call)

    @api.model
    def fields_get(self, allfields=None, attributes=None):
        result = super().fields_get(allfields=allfields, attributes=attributes)
        for name in ('token_digest', 'token_revision', 'secret_digest', 'selector',
                     'public_reference', 'token_issued_at', 'token_consumed_at', 'token_revoked_at'):
            if name in result:
                result[name]['exportable'] = False
        return result
