"""Read-only reporting helpers. Business authorization stays in lifecycle services."""
from odoo import api, fields, models
from odoo.exceptions import AccessError


class Waitlist(models.Model):
    _inherit = 'gt.bis.waitlist'
    _reporting_queue_index = models.Index('(company_id, bucket_id, state, registered_at)')
    _fifo_candidate_index = models.Index("(bucket_id, registered_at, id) WHERE state = 'waiting' AND verified_at IS NOT NULL")

    @api.model
    def _search_eligibility(self, operator, value):
        # Evaluate policy/scope rules once per scope, never once per customer.
        if operator in ('in', 'not in'):
            values = set(value)
            if values == {True, False}:
                return [] if operator == 'in' else [('id', '=', 0)]
            if not values:
                return [('id', '=', 0)] if operator == 'in' else []
            value = True in values
            operator = '=' if operator == 'in' else '!='
        if operator not in ('=', '!=') or not isinstance(value, bool):
            from odoo.exceptions import ValidationError
            raise ValidationError('Unsupported eligibility search.')
        from odoo.fields import Domain
        from odoo.exceptions import ValidationError
        policies = self.env['gt.bis.policy'].search([('allow_waitlist', '=', True)])
        from collections import defaultdict
        valid_by_warehouse = defaultdict(list)
        try:
            policies._validate()
            valid = policies
        except ValidationError:
            valid = policies.browse()
            for policy in policies:
                try:
                    policy._validate()
                    valid |= policy
                except ValidationError:
                    continue
        for policy in valid:
            valid_by_warehouse[policy.website_id.warehouse_id.id].append(policy.id)
        domain = Domain([
            ('state', '=', 'waiting'), ('verified_at', '!=', False),
            ('customer_identity_key', '!=', False), ('requested_qty', '>', 0),
            ('product_id.active', '=', True),
            ('offer_ids', '=', False),
        ]) & Domain.OR([Domain([('warehouse_id','=',warehouse),('policy_id','in',ids)])
            for warehouse,ids in valid_by_warehouse.items()])
        # A historically consumed registration cannot regain FIFO. Holds in the
        # shared bucket also block another registration of the same identity.
        holds = self.env['gt.bis.offer']._read_group(
            [('allocation_held', '=', True)], ['bucket_id', 'customer_identity_snapshot'])
        for bucket, identity in holds:
            domain &= ~Domain([('bucket_id', '=', bucket.id), ('customer_identity_key', '=', identity)])
        return domain if value == (operator == '=') else ~domain


class Bucket(models.Model):
    _inherit = 'gt.bis.stock.bucket'

    waiting_registrations = fields.Integer(compute='_compute_demand_reporting', aggregator=False)
    unique_waiting_customers = fields.Integer(compute='_compute_demand_reporting', aggregator=False)
    requested_demand = fields.Float(compute='_compute_demand_reporting', aggregator=False, string='Eligible Requested Units')
    oldest_waiting_at = fields.Datetime(compute='_compute_demand_reporting')
    active_offer_count = fields.Integer(compute='_compute_demand_reporting', aggregator=False, string='Current Active Offers')
    completed_purchase_count = fields.Integer(compute='_compute_demand_reporting', aggregator=False, string='All-time Completed Purchases')
    expired_offer_count = fields.Integer(compute='_compute_demand_reporting', aggregator=False, string='All-time Expired Offers')
    resolved_offer_count = fields.Integer(compute='_compute_demand_reporting', aggregator=False, string='All-time Resolved Offers')
    offer_conversion_rate = fields.Char(compute='_compute_demand_reporting', string='Offer Conversion Rate',
        help='All-time issuance cohort for this stock scope: purchased / resolved. N/A when no offers are resolved.')
    logical_priority_qty = fields.Float(compute='_compute_demand_reporting', aggregator=False, string='Outstanding Priority Units')
    live_allocatable_qty = fields.Float(compute='_compute_demand_reporting', aggregator=False, string='Current Allocatable Quantity')
    live_shortage_qty = fields.Float(compute='_compute_demand_reporting', aggregator=False, string='Current Stock Shortage')
    demand_reporting_warning = fields.Char(compute='_compute_demand_reporting')
    product_uom_id = fields.Many2one(related='product_id.uom_id')

    def _compute_demand_reporting(self):
        from odoo.exceptions import ValidationError
        self.check_access('read')
        Wait, Offer = self.env['gt.bis.waitlist'], self.env['gt.bis.offer']
        waiting = {b.id:(count, identities, qty, oldest) for b,count,identities,qty,oldest in Wait._read_group(
            [('bucket_id','in',self.ids),('eligible_for_allocation','=',True)], ['bucket_id'],
            ['__count','customer_identity_key:count_distinct','requested_qty:sum','registered_at:min'])}
        outcomes = {b.id:(bought,resolved) for b,bought,resolved in Offer._read_group(
            [('bucket_id','in',self.ids)], ['bucket_id'], ['purchased_count:sum','resolved_count:sum'])}
        active = {b.id:count for b,count in Offer._read_group(
            [('bucket_id','in',self.ids)] + Offer._purchase_eligible_domain(), ['bucket_id'], ['__count'])}
        expired = {b.id:count for b,count in Offer._read_group(
            [('bucket_id','in',self.ids),('state','=','expired')], ['bucket_id'], ['__count'])}
        held = Offer.search([('bucket_id','in',self.ids),('allocation_held','=',True)])
        quantities = self.sudo()._logical_hold_quantities(held.sudo())
        stocks = {}
        for bucket in self:
            try:
                stocks[bucket.id] = bucket.sudo().with_company(bucket.company_id)._availability()
            except ValidationError:
                stocks[bucket.id] = None
        for bucket in self:
            count, identities, qty, oldest = waiting.get(bucket.id,(0,0,0,False))
            bucket.waiting_registrations, bucket.unique_waiting_customers = count, identities
            bucket.requested_demand, bucket.oldest_waiting_at = qty, oldest
            bucket.completed_purchase_count, bucket.resolved_offer_count = outcomes.get(bucket.id,(0,0))
            bucket.offer_conversion_rate = ('%g%%' % (bucket.completed_purchase_count/bucket.resolved_offer_count*100)
                if bucket.resolved_offer_count else 'N/A')
            bucket.active_offer_count, bucket.expired_offer_count = active.get(bucket.id,0), expired.get(bucket.id,0)
            bucket.logical_priority_qty = quantities[bucket.id]
            stock = stocks[bucket.id]
            if stock:
                bucket.live_allocatable_qty, bucket.live_shortage_qty = stock['allocatable'], stock['shortage']
                bucket.demand_reporting_warning = False
            else:
                bucket.live_allocatable_qty, bucket.live_shortage_qty = False, False
                bucket.demand_reporting_warning = 'Stock scope requires operational review; quantities unavailable.'

    def _report_hold_quantities(self, offers):
        """Central accounting service, retaining product UoM boundaries."""
        return self._logical_hold_quantities(offers)

    def action_recheck_availability(self):
        self.check_access('read')
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError('Priority manager required.')
        for bucket in self:
            bucket.sudo().with_company(bucket.company_id)._reconcile()
        return True


class Offer(models.Model):
    _inherit = 'gt.bis.offer'

    purchased_count = fields.Integer(compute='_compute_report_counts', store=True, aggregator='sum')
    resolved_count = fields.Integer(compute='_compute_report_counts', store=True, aggregator='sum')
    unresolved_count = fields.Integer(compute='_compute_report_counts', store=True, aggregator='sum')
    product_tmpl_id = fields.Many2one(related='product_id.product_tmpl_id', store=True)
    categ_id = fields.Many2one(related='product_id.categ_id', store=True)
    _issued_reporting_index = models.Index('(company_id, issued_at)')
    _purchased_reporting_index = models.Index('(company_id, purchased_at) WHERE purchased_at IS NOT NULL')
    _expiry_reporting_index = models.Index('(company_id, expires_at) WHERE allocation_held')

    @api.model
    def _purchase_eligible_domain(self, now=None):
        return [('state','in',['active','claimed']), ('expires_at','>',now or fields.Datetime.now()),
            ('allocation_held','=',True), ('payment_obligation','=',False), ('payment_exception','=',False),
            ('expiry_blocked','=',False), ('order_status_uncertain','=',False), ('bucket_id.shortage_open','=',False)]
    @api.depends('state', 'purchased_at', 'payment_obligation', 'payment_exception', 'order_status_uncertain')
    def _compute_report_counts(self):
        for offer in self:
            purchased = offer.state == 'purchased' and bool(offer.purchased_at)
            resolved = purchased or (offer.state in ('expired', 'declined', 'cancelled')
                and not offer.payment_obligation and not offer.payment_exception and not offer.order_status_uncertain)
            offer.purchased_count = int(purchased)
            offer.resolved_count = int(resolved)
            offer.unresolved_count = int(not resolved)


class Event(models.Model):
    _inherit = 'gt.bis.event'
    _reporting_event_index = models.Index('(company_id, bucket_id, event_datetime DESC)')
    _reporting_recent_index = models.Index('(company_id, event_datetime DESC, id DESC)')
    _reporting_offer_event_index = models.Index('(offer_id, event_datetime) WHERE offer_id IS NOT NULL')
