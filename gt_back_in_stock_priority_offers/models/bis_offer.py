import hashlib
import hmac
import secrets
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

TRANSITIONS = {
    'active': {'claimed','expired','declined','cancelled','exception'},
    'claimed': {'payment_pending','purchased','expired','declined','cancelled','exception'},
    'payment_pending': {'purchased','exception'},
}
TERMINAL = frozenset({'purchased','expired','declined','cancelled'})
class Offer(models.Model):
    _name = 'gt.bis.offer'
    _inherit = 'gt.bis.protected'
    _description = 'Exclusive Purchase Offer'
    name = fields.Char(default='Offer', required=True)
    company_id = fields.Many2one('res.company', required=True)
    website_id = fields.Many2one('website', required=True, check_company=True)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True)
    policy_id = fields.Many2one('gt.bis.policy', required=True, check_company=True)
    bucket_id = fields.Many2one('gt.bis.stock.bucket', required=True, check_company=True)
    waitlist_id = fields.Many2one('gt.bis.waitlist', required=True, check_company=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True)
    partner_id = fields.Many2one('res.partner', check_company=True)
    email = fields.Char(required=True)
    allocated_qty = fields.Integer(required=True)
    customer_identity_snapshot = fields.Char(readonly=True)
    sale_order_line_id = fields.Many2one('sale.order.line', check_company=True)
    payment_obligation = fields.Boolean(help='Unresolved financial commitment; fail closed until verified reconciliation.')
    order_status_uncertain = fields.Boolean()
    expiry_blocked = fields.Boolean()
    stock_shortage = fields.Boolean(related='bucket_id.shortage_open')
    time_expired = fields.Boolean(compute='_compute_time_expired', search='_search_time_expired')
    validity_hours_snapshot = fields.Float(required=True)
    issued_at = fields.Datetime(required=True)
    expires_at = fields.Datetime(required=True)
    claimed_at = fields.Datetime()
    purchased_at = fields.Datetime()
    expired_at = fields.Datetime()
    declined_at = fields.Datetime()
    cancelled_at = fields.Datetime()
    state = fields.Selection([(s,s.replace('_',' ').title()) for s in ('active','claimed','payment_pending','purchased','expired','declined','cancelled','exception')], default='active', required=True)
    allocation_held = fields.Boolean(default=True, required=True, help='Independent unresolved logical hold; exceptions retain stock.')
    token_digest = fields.Char(groups='base.group_system', copy=False)
    token_issued_at = fields.Datetime(groups='base.group_system', copy=False)
    token_consumed_at = fields.Datetime(groups='base.group_system', copy=False)
    token_revoked_at = fields.Datetime(groups='base.group_system', copy=False)
    sale_order_id = fields.Many2one('sale.order', check_company=True)
    notification_status = fields.Selection([('not_queued','Not queued'),('sent','Sent'),('failed','Failed')], default='not_queued', required=True)
    notification_sent_at = fields.Datetime()
    reminder_sent_at = fields.Datetime()
    failure_reason = fields.Text()
    cancellation_reason = fields.Text()
    notes = fields.Text()
    _unresolved_unique = models.UniqueIndex('(waitlist_id) WHERE allocation_held', 'Registration already has an unresolved allocation.')
    _identity_hold_unique = models.UniqueIndex('(bucket_id, customer_identity_snapshot) WHERE allocation_held AND customer_identity_snapshot IS NOT NULL', 'Customer already holds an offer in this stock scope.')
    _demand_link_unique = models.UniqueIndex('(sale_order_line_id) WHERE sale_order_line_id IS NOT NULL', 'A native demand line may cover only one priority offer.')

    @api.private
    def init(self):
        super().init()
        # Upgrade existing foundation history without changing its FIFO or
        # allocation snapshots. Unique indexes reject inconsistent legacy holds.
        self.env.cr.execute('''
            UPDATE gt_bis_offer o SET customer_identity_snapshot = w.customer_identity_key
              FROM gt_bis_waitlist w
             WHERE o.waitlist_id = w.id AND o.customer_identity_snapshot IS NULL
        ''')

    @api.model_create_multi
    def create(self, vals_list):
        # No production issuance entry point. Superuser creation exists solely for
        # migrations and internal transaction fixtures, never for RPC users.
        if not self.env.su:
            raise AccessError('Offer issuance requires the authorized allocation service.')
        vals_list = [dict(v, customer_identity_snapshot=self.env['gt.bis.waitlist'].browse(v['waitlist_id']).customer_identity_key) for v in vals_list]
        for vals in vals_list:
            policy = self.env['gt.bis.policy'].browse(vals.get('policy_id'))
            if vals.get('allocated_qty', 0) > policy.offer_quantity:
                raise ValidationError('Issuance exceeds the current policy limit.')
        return super().create(vals_list)

    def _compute_time_expired(self):
        now = fields.Datetime.now()
        for offer in self:
            offer.time_expired = bool(offer.expires_at and now >= offer.expires_at)

    @api.model
    def _search_time_expired(self, operator, value):
        if operator in ('in', 'not in'):
            values = set(value)
            if values == {True, False}:
                return [] if operator == 'in' else [('id', '=', 0)]
            if not values:
                return [('id', '=', 0)] if operator == 'in' else []
            if values not in ({True}, {False}):
                raise ValidationError('Unsupported time expiry search.')
            value = True in values
            operator = '=' if operator == 'in' else '!='
        if operator not in ('=', '!=') or not isinstance(value, bool):
            raise ValidationError('Unsupported time expiry search.')
        expired = value if operator == '=' else not value
        return [('expires_at', '<=' if expired else '>', fields.Datetime.now())]

    def _engine_write(self, vals):
        if not self.env.su:
            raise AccessError('Internal lifecycle service required.')
        allowed = {'state', 'allocation_held', 'claimed_at', 'purchased_at', 'expired_at',
                   'declined_at', 'cancelled_at', 'sale_order_id', 'sale_order_line_id',
                   'payment_obligation', 'order_status_uncertain', 'expiry_blocked',
                   'failure_reason', 'token_digest', 'token_revoked_at'}
        if set(vals) - allowed:
            raise ValidationError('Offer allocation and identity snapshots are immutable.')
        return super()._service_write(vals)

    @api.constrains('company_id','website_id','warehouse_id','product_id','policy_id','bucket_id','waitlist_id','partner_id','email','allocated_qty','issued_at','expires_at','validity_hours_snapshot','state','sale_order_id','sale_order_line_id','customer_identity_snapshot','allocation_held','claimed_at','purchased_at','expired_at','declined_at','cancelled_at')
    def _validate(self):
        self._check_scope()
        for r in self:
            w = r.waitlist_id
            if r.customer_identity_snapshot != w.customer_identity_key:
                raise ValidationError('Immutable customer identity snapshot required.')
            line = r.sale_order_line_id
            order = r.sale_order_id
            if order and (order.company_id != r.company_id or order.warehouse_id != r.warehouse_id
                          or order.website_id != r.website_id or order.partner_id != r.partner_id):
                raise ValidationError('Linked order must match the offer customer and stock scope.')
            if r.sale_order_id.state == 'sale' and not line:
                raise ValidationError('Confirmed offer orders require an explicit demand line link.')
            if line and (line.order_id != r.sale_order_id or line.product_id != r.product_id
                         or line.company_id != r.company_id):
                raise ValidationError('Order demand link must match the offer scope.')
            for f in ('company_id','website_id','warehouse_id','product_id','policy_id','bucket_id','partner_id','email'):
                if r[f] != w[f]: raise ValidationError('Offer must match registration scope and customer.')
            if not w.verified_at or not w.customer_identity_key or not w.policy_id.active:
                raise ValidationError('Verified customer identity required.')
            if r.allocated_qty <= 0 or r.allocated_qty > w.requested_qty:
                raise ValidationError('Invalid allocation quantity.')
            if r.expires_at <= r.issued_at or not 0 < r.validity_hours_snapshot <= 720:
                raise ValidationError('Invalid offer timestamps.')
            if abs((r.expires_at-r.issued_at).total_seconds()-r.validity_hours_snapshot*3600) > 1:
                raise ValidationError('Expiry must match validity snapshot.')
            for stamp in ('claimed_at','purchased_at','expired_at','declined_at','cancelled_at'):
                if r[stamp] and r[stamp] < r.issued_at:
                    raise ValidationError('Lifecycle timestamps cannot precede issuance.')
            if r.state in ('active','claimed','payment_pending','exception') and not r.allocation_held:
                raise ValidationError('Unresolved offers must retain allocation.')
            if r.state in TERMINAL and r.allocation_held:
                raise ValidationError('Resolved offers cannot retain an offer hold.')
            if r.state == 'purchased':
                o = r.sale_order_id
                if not o or o.state != 'sale' or o.partner_id != r.partner_id or o.website_id != r.website_id or o.warehouse_id != r.warehouse_id or not line or line.product_uom_id._compute_quantity(line.product_uom_qty, r.product_id.uom_id, round=False) < r.allocated_qty:
                    raise ValidationError('Purchase requires a matching confirmed sales order.')

    def _service_write(self, vals):
        raise AccessError('Use a specific private lifecycle operation.')

    def _transition(self, target):
        if not self.env.su: raise AccessError('Internal service required.')
        self.ensure_one()
        self.bucket_id._lock()
        if target not in TRANSITIONS.get(self.state, set()):
            raise ValidationError('Invalid lifecycle transition.')
        if target == 'purchased':
            raise ValidationError('Purchase completion requires the protected checkout service.')
        if target in ('expired', 'declined', 'cancelled'):
            return self.bucket_id._release_offer(self, target)
        vals = {'state':target, 'allocation_held':target not in TERMINAL}
        timestamp = target + '_at'
        if timestamp in self._fields: vals[timestamp] = fields.Datetime.now()
        previous = self.state
        result = super()._service_write(vals)
        event_type = {'claimed':'offer_claimed','expired':'offer_expired','declined':'offer_declined','cancelled':'manual_cancellation','payment_pending':'payment_pending','exception':'exception_detected'}[target]
        self.env['gt.bis.event'].create({'name':event_type,'company_id':self.company_id.id,'website_id':self.website_id.id,'bucket_id':self.bucket_id.id,'waitlist_id':self.waitlist_id.id,'offer_id':self.id,'actor_id':self.env.uid,'actor_type':'user','event_type':event_type,'previous_state':previous,'new_state':target,'quantity':self.allocated_qty})
        return result

    def _token_scope(self, raw):
        self.ensure_one()
        return hashlib.sha256(('%s:%s:%s:%s:%s' % (self.id,self.waitlist_id.customer_identity_key,self.website_id.id,self.product_id.id,raw)).encode()).hexdigest()

    def _rotate_token(self):
        if not self.env.su: raise AccessError('Internal service required.')
        self.ensure_one()
        if self.state != 'active' or self.token_consumed_at or self.expires_at <= fields.Datetime.now():
            raise ValidationError('Only a current active offer can receive a token.')
        raw = secrets.token_urlsafe(32)
        super()._service_write({'token_digest':self._token_scope(raw),'token_issued_at':fields.Datetime.now(),'token_consumed_at':False,'token_revoked_at':False})
        return raw

    def _check_token(self, raw, verified_identity):
        if not self.env.su: raise AccessError('Internal service required.')
        self.ensure_one()
        return bool(isinstance(raw,str) and len(raw) <= 128 and self.token_digest and not self.token_revoked_at and not self.token_consumed_at and self.state == 'active' and self.expires_at > fields.Datetime.now() and verified_identity == self.waitlist_id.customer_identity_key and hmac.compare_digest(self.token_digest,self._token_scope(raw)))

    def _revoke_token(self):
        if not self.env.su: raise AccessError('Internal service required.')
        return super()._service_write({'token_digest':False,'token_revoked_at':fields.Datetime.now()})

    def _consume_token(self, raw, verified_identity):
        if not self.env.su: raise AccessError('Internal service required.')
        self.ensure_one()
        # Serialize repeated access; a future checkout service also locks bucket.
        self.bucket_id._lock()
        self.env.cr.execute('SELECT id FROM gt_bis_offer WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        if not self._check_token(raw, verified_identity): raise ValidationError('Invalid or unavailable offer token.')
        return super()._service_write({'token_consumed_at':fields.Datetime.now(),'token_digest':False})
