"""Private, transaction-scoped allocation operations on the canonical bucket.

No context value enables issuance. Production entry points have a code gate;
isolated tests exercise these private services using a superuser environment.
"""
import math
from datetime import timedelta

from psycopg2.errors import UniqueViolation

from odoo import api, fields, models
from odoo.exceptions import AccessError, ConcurrencyError, ValidationError, UserError


class AllocationBucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    lock_revision = fields.Integer(default=0, required=True)
    last_commitment_qty = fields.Float(help='Diagnostic snapshot only.')
    last_hold_qty = fields.Float(help='Diagnostic snapshot only; excludes transferred demand.')
    last_allocatable_qty = fields.Float(help='Diagnostic snapshot only.')
    shortage_qty = fields.Float(help='Last reconciliation snapshot, not live inventory.')
    shortage_open = fields.Boolean()
    shortage_offer_ids = fields.Many2many('gt.bis.offer', string='Affected offers')
    shortage_activity_id = fields.Many2one('mail.activity')
    shortage_manager_id = fields.Many2one('res.users', check_company=True)
    operational_status = fields.Selection([
        ('unchecked', 'Unchecked'), ('ok', 'Stock snapshot OK'),
        ('shortage', 'Unresolved stock shortage'), ('error', 'Processing failed'),
    ], default='unchecked', required=True)
    last_allocation_run = fields.Datetime()
    last_expiry_run = fields.Datetime()
    last_reconcile_run = fields.Datetime()
    waitlist_ids = fields.One2many('gt.bis.waitlist', 'bucket_id')
    offer_ids = fields.One2many('gt.bis.offer', 'bucket_id')

    def _require_internal(self):
        if not self.env.su:
            raise AccessError('Authorized internal allocation service required.')
        if any(b.company_id not in self.env.companies for b in self):
            raise AccessError('Allocation company is outside the active company scope.')

    def _lock(self):
        self._require_internal()
        self.env.flush_all()
        for bucket in self.sorted('id'):
            # A SELECT FOR UPDATE alone does not refresh REPEATABLE READ snapshots.
            # Every competing operation writes this row, forcing a stale writer
            # to fail with SerializationFailure and retry the entire transaction.
            self.env.cr.execute('UPDATE gt_bis_stock_bucket SET lock_revision = lock_revision + 1 WHERE id = %s RETURNING id', [bucket.id])
            if not self.env.cr.fetchone():
                raise ValidationError('Missing canonical stock bucket.')
        self.env.invalidate_all()
        for bucket in self:
            bucket._validate_stock_scope()

    @api.model
    def _get_or_create(self, company, warehouse, product):
        self._require_internal()
        if company not in self.env.companies or warehouse.company_id != company or (product.company_id and product.company_id != company):
            raise AccessError('Invalid allocation company scope.')
        domain = [('company_id', '=', company.id), ('warehouse_id', '=', warehouse.id), ('product_id', '=', product.id)]
        bucket = self.with_context(active_test=False).search(domain, limit=1)
        if not bucket:
            try:
                with self.env.cr.savepoint():
                    bucket = self.create(dict(company_id=company.id, warehouse_id=warehouse.id, product_id=product.id))
            except UniqueViolation as error:
                if error.diag.constraint_name != 'gt_bis_stock_bucket_scope_unique':
                    raise
                # The winner may not be visible in this transaction's snapshot.
                raise ConcurrencyError('Retry concurrent canonical bucket creation') from error
        bucket._lock()
        return bucket

    def _validate_stock_scope(self):
        self.ensure_one()
        wh = self.warehouse_id
        root = wh.view_location_id
        stock = wh.lot_stock_id
        if not self.active or not wh.active or not root or root.usage != 'view' or root.company_id != self.company_id or not stock or stock.usage != 'internal' or stock.company_id != self.company_id or not stock.parent_path.startswith(root.parent_path):
            raise ValidationError('Unsafe warehouse stock hierarchy.')
        # Check all warehouses, including archived ones: configurations can be
        # changed outside this addon. Recheck at every protected operation.
        warehouses = self.env['stock.warehouse'].sudo().with_context(active_test=False).search([('id', '!=', wh.id)])
        for other in warehouses:
            path = other.view_location_id.parent_path
            if path and (path.startswith(root.parent_path) or root.parent_path.startswith(path)):
                raise ValidationError('Overlapping warehouse stock scopes are unsupported.')
        locations = self.env['stock.location'].with_context(active_test=False).search([('id', 'child_of', root.id)])
        if locations.filtered(lambda l: l.company_id and l.company_id != self.company_id):
            raise ValidationError('Warehouse hierarchy contains another company location.')

    def _stock_locations(self):
        self.ensure_one()
        return self.env['stock.location'].search([
            ('id', 'child_of', self.warehouse_id.view_location_id.id),
            ('usage', '=', 'internal'), ('company_id', '=', self.company_id.id),
        ])

    def _availability(self):
        """Fresh stock + per-sale-line coverage, shared by preview and issuance.

        Reservations anywhere inside eligible stock are already in free stock.
        Only the uncovered part of confirmed demand is deducted again. Logical
        offers linked to a confirmed matching sale line overlap that line's
        entire remaining demand (reserved AND unreserved), capped per line.
        """
        self._require_internal()
        self.ensure_one()
        self._validate_stock_scope()
        self.env.flush_all()
        self.env.invalidate_all()
        locations = self._stock_locations()
        quants = self.env['stock.quant'].search([
            ('company_id', '=', self.company_id.id), ('product_id', '=', self.product_id.id),
            ('location_id', 'in', locations.ids), ('owner_id', '=', False),
        ])
        # MVP policies exclude tracked products. Removal dates are nevertheless
        # respected if an installed stock extension supplies them on quants.
        now = fields.Datetime.now()
        free = sum(q.quantity - q.reserved_quantity for q in quants
                   if 'removal_date' not in q._fields or not q.removal_date or q.removal_date > now)
        lines = self.env['sale.order.line'].search([
            ('order_id.company_id', '=', self.company_id.id),
            ('order_id.warehouse_id', '=', self.warehouse_id.id),
            ('order_id.state', '=', 'sale'), ('product_id', '=', self.product_id.id),
        ])
        commitments = 0.0
        coverage = {}
        for line in lines:
            remaining = max(0.0, line.product_uom_id._compute_quantity(
                line.product_uom_qty - line.qty_delivered, self.product_id.uom_id, round=False))
            reserved = 0.0
            # Each reservation is counted once, even with multi-step pickings.
            for move in line.move_ids.filtered(lambda m: m.state not in ('done', 'cancel', 'draft')):
                for ml in move.move_line_ids.filtered(lambda ml: ml.location_id in locations and not ml.owner_id):
                    reserved += ml.quantity_product_uom
            commitments += max(0.0, remaining - reserved)
            coverage[line.id] = remaining
        offers = self.env['gt.bis.offer'].search([('bucket_id', '=', self.id), ('allocation_held', '=', True)], order='id')
        holds = self._logical_hold_quantities(offers, coverage)[self.id]
        uom = self.product_id.uom_id
        free, commitments, holds = (uom.round(v) for v in (free, commitments, holds))
        net = uom.round(free - commitments - holds)
        return dict(free=free, commitments=commitments, holds=holds,
                    allocatable=max(0.0, net), shortage=max(0.0, -net))

    def _logical_hold_quantities(self, offers, coverage=None):
        """Shared allocation/reporting overlap, with one unique native line per offer."""
        self._require_internal()
        result = {bucket.id: 0.0 for bucket in self}
        if coverage is None:
            coverage = {}
            for offer in offers.filtered('allocation_held'):
                line = offer.sale_order_line_id
                if (line and line.order_id.state == 'sale' and line.company_id == offer.company_id
                        and line.order_id.warehouse_id == offer.warehouse_id and line.product_id == offer.product_id):
                    coverage[line.id] = max(0.0, line.product_uom_id._compute_quantity(
                        line.product_uom_qty - line.qty_delivered, offer.product_id.uom_id, round=False))
        else:
            coverage = dict(coverage)
        for offer in offers.filtered('allocation_held'):
            if offer.bucket_id not in self:
                raise AccessError('Offer outside the authorized stock scope.')
            line, overlap = offer.sale_order_line_id, 0.0
            if offer.sale_order_id.state == 'sale' and not line:
                raise ValidationError('Confirmed offer order lacks a verified demand link; reconciliation required.')
            if (line.id in coverage and line.order_id == offer.sale_order_id
                    and line.order_id.partner_id == offer.partner_id and line.order_id.website_id == offer.website_id):
                overlap = min(offer.allocated_qty, coverage[line.id])
                coverage[line.id] -= overlap
            result[offer.bucket_id.id] += offer.allocated_qty - overlap
        return {bucket.id: bucket.product_id.uom_id.round(result[bucket.id]) for bucket in self}

    def _eligible_waiters(self, limit=200):
        self._require_internal()
        self.ensure_one()
        policies = self.env['gt.bis.policy'].search([
            ('company_id', '=', self.company_id.id),
            ('product_tmpl_id', '=', self.product_id.product_tmpl_id.id),
            ('website_id.warehouse_id', '=', self.warehouse_id.id),
            ('allow_waitlist', '=', True),
        ])
        # Once a scope has hosted an explicitly activated website, all public
        # production issuance must respect per-policy allocation switches. Apply
        # this before the FIFO limit so inactive policies cannot starve others.
        if self.env['gt.bis.waitlist'].search_count([
                ('bucket_id', '=', self.id), ('website_id.bis_existing_enabled', '=', True)]):
            policies = policies.filtered(lambda p: p.automation_enabled and p.website_id.bis_production_enabled)
        valid = self.env['gt.bis.policy']
        for policy in policies:
            try:
                policy._validate()
            except ValidationError:
                continue
            valid |= policy
        held_identities = self.env['gt.bis.offer'].search([
            ('bucket_id', '=', self.id), ('allocation_held', '=', True),
        ]).mapped('customer_identity_snapshot')
        candidates = self.env['gt.bis.waitlist'].search([
            ('bucket_id', '=', self.id), ('state', '=', 'waiting'),
            ('verified_at', '!=', False), ('customer_identity_key', '!=', False),
            ('policy_id', 'in', valid.ids), ('product_id.active', '=', True),
            ('offer_ids', '=', False), ('customer_identity_key', 'not in', held_identities),
        ], order='registered_at, id', limit=min(max(limit, 1), 200))
        # Scope/identity constraints are immutable. The domain above repeats
        # the complete eligibility predicate with the already validated policies
        # and held identities, so do not revalidate/query once per customer.
        return candidates

    def _event(self, kind, reason, offer=None, quantity=0, previous=False, new=False):
        self._require_internal()
        self.ensure_one()
        vals = dict(name=kind.replace('_', ' ').title(), event_type=kind,
                    company_id=self.company_id.id, bucket_id=self.id,
                    actor_id=self.env.uid, actor_type='system', quantity=quantity,
                    reason=reason, previous_state=previous, new_state=new)
        if offer:
            vals.update(offer_id=offer.id, waitlist_id=offer.waitlist_id.id, website_id=offer.website_id.id)
        return self.env['gt.bis.event'].create(vals)

    def _reconcile(self):
        self._lock()
        self.ensure_one()
        result = self._availability()
        short = self.product_id.uom_id.compare(result['shortage'], 0) > 0
        vals = dict(last_checked_at=fields.Datetime.now(), last_available_qty=result['free'],
                    last_commitment_qty=result['commitments'], last_hold_qty=result['holds'],
                    last_allocatable_qty=result['allocatable'], shortage_qty=result['shortage'],
                    operational_status='shortage' if short else 'ok', last_error=False)
        offers = self.env['gt.bis.offer'].search([('bucket_id', '=', self.id), ('allocation_held', '=', True)])
        if short:
            vals['shortage_offer_ids'] = [(6, 0, offers.ids)]
        if short:
            vals['shortage_open'] = True
            if not self.shortage_open:
                self._event('stock_shortage_detected', 'Sellable stock no longer covers obligations.', quantity=result['shortage'])
            user = self.shortage_manager_id or self.waitlist_ids.policy_id.sorted('id').shortage_manager_id[:1]
            if not user:
                user = self.env['res.users'].search([('active', '=', True), ('share', '=', False),
                    ('company_ids', 'in', self.company_id.ids)], order='id').filtered(
                        lambda u: u.has_group('gt_back_in_stock_priority_offers.group_manager'))[:1]
            if user and not self.shortage_activity_id:
                if not user.has_group('gt_back_in_stock_priority_offers.group_manager') or self.company_id not in user.company_ids:
                    raise ValidationError('Shortage activity requires a manager in this company.')
                activity = self.env['mail.activity'].create(dict(
                    res_model_id=self.env['ir.model']._get_id(self._name), res_id=self.id,
                    activity_type_id=self.env.ref('mail.mail_activity_data_todo').id,
                    user_id=user.id, summary='Priority offer stock shortage',
                    note='Revalidate warehouse stock and outstanding obligations.'))
                vals['shortage_activity_id'] = activity.id
        elif not short and self.shortage_open:
            vals.update(shortage_open=False, shortage_offer_ids=[(5, 0, 0)])
            self._event('stock_availability_recovered', 'Stock covers current obligations; financial exceptions remain unchanged.')
            self._event('exception_resolved', 'Stock shortage incident resolved after native stock revalidation; financial exceptions remain unchanged.')
            if self.shortage_activity_id:
                self.shortage_activity_id.action_feedback(feedback='Stock coverage recovered; revalidate financial exceptions separately.')
            vals['shortage_activity_id'] = False
        self._service_write(vals)
        return result

    def _release_offer(self, offer, target='expired', now=None, reason=None):
        self._lock()
        self.ensure_one()
        offer.invalidate_recordset()
        if offer.bucket_id != self or target not in ('expired', 'declined', 'cancelled'):
            raise ValidationError('Invalid allocation release.')
        if not self._can_release_offer_state(offer) or not offer.allocation_held:
            return False
        now = now or fields.Datetime.now()
        if target == 'expired' and now < offer.expires_at:
            return False
        # Conservative financial contract, including draft/uncertain orders.
        if offer.sale_order_id or offer.payment_obligation or offer.order_status_uncertain:
            if not offer.expiry_blocked:
                offer._engine_write(dict(expiry_blocked=True, failure_reason='Order or financial obligation requires verified resolution.'))
                self._event('allocation_exception_detected', 'Automatic release blocked by unresolved obligations.', offer)
            return False
        previous = offer.state
        offer._engine_write(dict(state=target, allocation_held=False,
                                 **{target + '_at': now}, token_digest=False,
                                 token_revoked_at=now, expiry_blocked=False))
        offer.waitlist_id._service_write({'state':target})
        self._event('offer_expired' if target == 'expired' else 'manual_cancellation' if target == 'cancelled' else 'offer_declined',
                      reason if target == 'cancelled' and reason else 'Safe internal lifecycle release.', offer, offer.allocated_qty, previous, target)
        self._event('allocation_released', 'Logical hold released after obligation revalidation.', offer, offer.allocated_qty, previous, target)
        return True

    def _can_release_offer_state(self, offer):
        return offer.state in ('active','claimed')

    def _expire(self, now=None, limit=200):
        self._lock()
        self.ensure_one()
        now = now or fields.Datetime.now()
        offers = self.env['gt.bis.offer'].search([
            ('bucket_id', '=', self.id), ('state', 'in', ('active', 'claimed')),
            ('expires_at', '<=', now), ('allocation_held', '=', True),
            ('expiry_blocked', '=', False),
        ], order='expires_at, id', limit=limit)
        return sum(bool(self._release_offer(o, now=now)) for o in offers)

    def _allocate(self, now=None, limit=200):
        self._lock()
        self.ensure_one()
        now = now or fields.Datetime.now()
        rotated = self._expire(now=now)
        stock = self._reconcile()
        issued = self.env['gt.bis.offer']
        if stock['shortage']:
            return issued
        for waiter in self._eligible_waiters(limit=limit):
            quantity = min(waiter.requested_qty, waiter.policy_id.offer_quantity,
                           math.floor(stock['allocatable']))
            if quantity < 1:
                break
            vals = {f: waiter[f].id for f in ('company_id', 'website_id', 'warehouse_id',
                    'policy_id', 'bucket_id', 'product_id', 'partner_id')}
            duration = waiter.policy_id.offer_validity_hours
            vals.update(waitlist_id=waiter.id, email=waiter.email, allocated_qty=quantity,
                        validity_hours_snapshot=duration, issued_at=now,
                        expires_at=now + timedelta(hours=duration),
                        customer_identity_snapshot=waiter.customer_identity_key)
            offer = self.env['gt.bis.offer'].create(vals)
            waiter._service_write({'state':'offered'})
            self._event('allocation_created', 'FIFO backend issuance; invitation not queued.', offer, quantity, 'waiting', 'active')
            if rotated:
                self._event('offer_rotated', 'FIFO allocation after safe expiry and stock revalidation.', offer, quantity)
                rotated -= 1
            issued |= offer
            stock = self._availability()
        self._reconcile()
        return issued

    def _preview(self):
        self._require_internal()
        self.ensure_one()
        result = self._availability()
        remaining = math.floor(result['allocatable'])
        queue = []
        for sequence, waiter in enumerate(self._eligible_waiters(), 1):
            qty = min(waiter.requested_qty, waiter.policy_id.offer_quantity, remaining)
            queue.append(dict(sequence=sequence, waitlist_id=waiter.id, quantity=qty))
            remaining -= qty
        return dict(result, queue=queue, warning='Stock snapshot only; not a guaranteed allocation. First 200 eligible registrations shown.')

    @api.model
    def _assert_production_ready(self):
        # Deliberately not a setting or a caller-controlled context switch.
        raise UserError('Production offers are unavailable until delivery, redemption and checkout protection are implemented and verified.')

    @api.model
    def _cron_process(self, operation):
        identity = self.env.ref('gt_back_in_stock_priority_offers.user_bis_scheduler')
        if self.env.uid != identity.id:
            raise AccessError('Restricted scheduler identity required.')
        self._assert_production_ready()
        return self.sudo()._process_batch(operation)

    @api.model
    def _process_batch(self, operation, limit=50):
        self._require_internal()
        if operation not in ('allocation', 'expiry', 'reconcile'):
            raise ValidationError('Unsupported scheduler operation.')
        field = {'allocation':'last_allocation_run', 'expiry':'last_expiry_run', 'reconcile':'last_reconcile_run'}[operation]
        domain = [
            ('company_id', 'in', self.env.companies.ids),
            '|', ('shortage_open', '=', True), '|', ('offer_ids.allocation_held', '=', True),
            '&', ('waitlist_ids.state', '=', 'waiting'), ('waitlist_ids.policy_id.active', '=', True),
        ]
        if self.ids:
            domain.append(('id', 'in', self.ids))
        buckets = self.search(domain, order=field + ' asc nulls first, id', limit=min(max(limit, 1), 50))
        processed = failed = 0
        for bucket in buckets:
            scoped = bucket.with_company(bucket.company_id)
            try:
                with self.env.cr.savepoint():
                    scoped._lock()
                    if operation == 'allocation':
                        scoped._allocate()
                    elif operation == 'expiry':
                        scoped._expire()
                        scoped._allocate()
                    else:
                        scoped._reconcile()
                    scoped._service_write({field:fields.Datetime.now()})
                    processed += 1
            except ValidationError:
                # Only recoverable business configuration errors are isolated.
                # SQL, serialization, deadlock and programming failures propagate.
                if scoped.operational_status != 'error':
                    scoped._event('scheduler_processing_failed', 'Bucket rejected by configuration validation.')
                scoped._service_write({field:fields.Datetime.now(), 'last_error':'Invalid allocation configuration or order demand link; manager review required.', 'operational_status':'error'})
                failed += 1
        return dict(processed=processed, failed=failed)
