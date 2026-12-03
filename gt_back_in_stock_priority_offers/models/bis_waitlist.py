from datetime import timedelta
from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import email_normalize

STATES = [(s,s.replace('_',' ').title()) for s in ('unverified','waiting','offered','purchased','expired','declined','cancelled')]
class Waitlist(models.Model):
    _name = 'gt.bis.waitlist'
    _inherit = 'gt.bis.protected'
    _description = 'Customer Waitlist'
    _order = 'registered_at, id'
    name = fields.Char(default='Registration', required=True)
    company_id = fields.Many2one('res.company', required=True)
    website_id = fields.Many2one('website', required=True, check_company=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True)
    policy_id = fields.Many2one('gt.bis.policy', required=True, check_company=True)
    bucket_id = fields.Many2one('gt.bis.stock.bucket', required=True, check_company=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True)
    partner_id = fields.Many2one('res.partner', check_company=True)
    email = fields.Char(required=True)
    email_normalized = fields.Char(required=True, readonly=True)
    customer_identity_key = fields.Char(readonly=True)
    requested_qty = fields.Integer(default=1, required=True)
    registered_at = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True)
    unverified_expires_at = fields.Datetime(default=lambda s:fields.Datetime.now()+timedelta(hours=24), required=True, readonly=True)
    verified_at = fields.Datetime(readonly=True)
    consent_at = fields.Datetime(readonly=True)
    state = fields.Selection(STATES, default='unverified', required=True)
    offer_ids = fields.One2many('gt.bis.offer','waitlist_id')
    offer_count = fields.Integer(compute='_count_offers')
    eligible_for_allocation = fields.Boolean(compute='_compute_eligibility', search='_search_eligibility', help='Current eligibility snapshot; does not guarantee stock or a queue position.')
    cancellation_reason = fields.Text()
    notes = fields.Text()
    _identity_unique = models.UniqueIndex("(bucket_id, customer_identity_key) WHERE customer_identity_key IS NOT NULL AND state IN ('waiting','offered')", 'Identity already registered in this stock scope.')

    def _count_offers(self):
        for r in self: r.offer_count = len(r.offer_ids)

    @api.depends('state', 'verified_at', 'customer_identity_key', 'requested_qty',
                 'policy_id.active', 'policy_id.allow_waitlist', 'product_id.active',
                 'offer_ids', 'bucket_id.offer_ids.allocation_held')
    def _compute_eligibility(self):
        for record in self:
            record.eligible_for_allocation = record._eligible_for_offer()

    @api.model
    def _search_eligibility(self, operator, value):
        # This administrative filter applies the same current business predicate.
        # Scheduler selection is separately bounded on the canonical bucket.
        if operator in ('in', 'not in'):
            if set(value) == {True, False}:
                return [] if operator == 'in' else [('id', '=', 0)]
            if not value:
                return [('id', '=', 0)] if operator == 'in' else []
            value = bool(next(iter(value)))
            operator = '=' if operator == 'in' else '!='
        if operator not in ('=', '!=') or not isinstance(value, bool):
            raise ValidationError('Unsupported eligibility search.')
        candidates = self.search([('state', '=', 'waiting'), ('verified_at', '!=', False),
                                  ('policy_id.active', '=', True), ('offer_ids', '=', False)])
        ids = candidates.filtered(lambda r:r._eligible_for_offer()).ids
        return [('id', 'in' if (value == (operator == '=')) else 'not in', ids)]

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [dict(v, email_normalized=email_normalize(v.get('email','')) or '') for v in vals_list]
        return super().create(vals_list)

    @api.constrains('company_id','website_id','warehouse_id','product_id','policy_id','bucket_id','email','email_normalized','customer_identity_key','verified_at','state','requested_qty')
    def _validate(self):
        self._check_scope()
        for r in self:
            if not r.email_normalized or r.email_normalized != email_normalize(r.email):
                raise ValidationError('Valid normalized email required.')
            if r.requested_qty <= 0:
                raise ValidationError('Positive whole requested quantity required.')
            if r.verified_at:
                if r.customer_identity_key != r.email_normalized:
                    raise ValidationError('Verified identity must use the canonical email.')
            elif r.customer_identity_key or r.state in ('waiting','offered','purchased'):
                raise ValidationError('Verified ownership is required.')

    def _service_write(self, vals):
        if set(vals) - {'state','cancellation_reason','notes'}:
            raise ValidationError('Registration identity and FIFO are immutable.')
        if 'state' in vals and any(r.state in ('purchased','expired','declined','cancelled') for r in self):
            raise ValidationError('Terminal registrations cannot be reopened.')
        if vals.get('state') == 'waiting' and any(r.state != 'waiting' for r in self):
            raise ValidationError('Consumed registrations cannot regain FIFO priority.')
        return super()._service_write(vals)

    def _eligible_for_offer(self):
        self.ensure_one()
        if not (self.state == 'waiting' and self.verified_at and self.customer_identity_key
                and self.policy_id.active and self.policy_id.allow_waitlist and self.requested_qty > 0
                and self.product_id.active and self.website_id.company_id == self.company_id
                and self.website_id.warehouse_id == self.warehouse_id):
            return False
        try:
            self._check_scope()
            self.policy_id._validate()
        except ValidationError:
            return False
        return not self.env['gt.bis.offer'].sudo().search_count([
            ('bucket_id', '=', self.bucket_id.id),
            '|', ('waitlist_id', '=', self.id),
            '&', ('customer_identity_snapshot', '=', self.customer_identity_key),
            ('allocation_held', '=', True),
        ])

    @api.model
    def _expire_unverified(self, limit=200):
        from odoo.exceptions import AccessError
        if not self.env.su:
            raise AccessError('Internal retention service required.')
        stale = self.search([('state','=','unverified'),('unverified_expires_at','<=',fields.Datetime.now())],
                            order='unverified_expires_at, id', limit=min(max(int(limit), 1), 500))
        # No partner is created. Remove unverified identity data and leave a
        # non-personal tombstone; terminal records cannot gain queue eligibility.
        for record in stale:
            super(Waitlist, record)._service_write({'state':'cancelled','email':'erased@example.invalid','email_normalized':'erased@example.invalid','partner_id':False,'notes':False,'cancellation_reason':'Unverified retention elapsed'})
        return len(stale)
