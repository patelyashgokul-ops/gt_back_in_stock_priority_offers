"""Live projection of existing incidents, never a second lifecycle authority."""
from odoo import api, fields, models, tools, _
from odoo.exceptions import AccessError


class ExceptionReport(models.Model):
    _name = 'gt.bis.exception.report'
    _inherit = 'gt.bis.protected'
    _description = 'Current Priority Operational Incident'
    _auto = False
    _order = 'severity, detected_at, id'
    # Native SQL-view flush dependencies: searches in the same transaction must
    # see incident writes even before the surrounding HTTP request commits.
    _depends = {
        'gt.bis.offer': ['company_id','website_id','warehouse_id','product_id','bucket_id','policy_id','payment_exception_kind',
            'payment_obligation','payment_exception','state','sale_order_id','write_date','last_payment_reconciled_at',
            'payment_activity_id','expiry_blocked'],
        'gt.bis.stock.bucket': ['company_id','warehouse_id','product_id','shortage_open','operational_status',
            'last_checked_at','shortage_manager_id','shortage_activity_id'],
        'gt.bis.event': ['offer_id','bucket_id','event_datetime','event_type'],
        'gt.bis.notification': ['company_id','website_id','waitlist_id','offer_id','notification_type',
            'failed_at','write_date','state','review_activity_id'],
        'gt.bis.waitlist': ['warehouse_id','product_id','bucket_id','policy_id'],
        'gt.bis.policy': ['shortage_manager_id'],
        'mail.activity': ['user_id'],
    }

    name = fields.Char(readonly=True)
    category = fields.Selection([(key,label) for key,label in (
        ('stock_shortage','Stock shortage'), ('payment_pending','Overdue unresolved payment'),
        ('late_payment','Late successful payment'), ('conflicting_payment','Conflicting payment notifications'),
        ('financial_mismatch','Financial data mismatch'), ('order_confirmation','Order confirmation failure'),
        ('invalid_order','Invalid linked order'), ('hold_transfer','Logical hold transfer failure'),
        ('unsupported_method','Unsupported payment configuration'), ('identity_conflict','Customer identity conflict'),
        ('unresolved_inventory_commitment','Unresolved inventory commitment'),
        ('scheduler_processing_failure','Scheduler processing failure'),
        ('reminder_delivery_failure','Reminder delivery failure'), ('invitation_delivery_failure','Invitation delivery failure'))], readonly=True)
    severity = fields.Selection([('1_critical', 'Critical'), ('2_high', 'High'), ('3_normal', 'Normal')], readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    website_id = fields.Many2one('website', readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', readonly=True)
    product_id = fields.Many2one('product.product', readonly=True)
    bucket_id = fields.Many2one('gt.bis.stock.bucket', readonly=True)
    offer_id = fields.Many2one('gt.bis.offer', readonly=True)
    notification_id = fields.Many2one('gt.bis.notification', readonly=True)
    sale_order_id = fields.Many2one('sale.order', readonly=True)
    detected_at = fields.Datetime(readonly=True)
    last_checked_at = fields.Datetime(readonly=True)
    responsible_id = fields.Many2one('res.users', readonly=True)
    business_status = fields.Char(readonly=True)
    next_action = fields.Char(readonly=True)

    @api.private
    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute('''CREATE VIEW gt_bis_exception_report AS
            SELECT o.id * 4 AS id, 'OFFER/' || o.id AS name,
                COALESCE(o.payment_exception_kind, 'unresolved_inventory_commitment') AS category,
                CASE WHEN o.payment_exception_kind IN ('late_payment', 'conflicting_payment', 'financial_mismatch', 'hold_transfer')
                    OR (o.payment_exception_kind = 'stock_shortage' AND o.payment_obligation) THEN '1_critical'
                    ELSE '2_high' END AS severity,
                o.company_id, o.website_id, o.warehouse_id, o.product_id, o.bucket_id, o.id AS offer_id,
                NULL::integer AS notification_id, o.sale_order_id,
                COALESCE((SELECT min(e.event_datetime) FROM gt_bis_event e WHERE e.offer_id = o.id
                    AND e.event_type IN ('payment_exception', 'allocation_exception_detected')), o.write_date) AS detected_at,
                COALESCE(o.last_payment_reconciled_at, o.write_date) AS last_checked_at,
                COALESCE(a.user_id, p.shortage_manager_id,
                    (SELECT na.user_id FROM gt_bis_notification nof JOIN mail_activity na ON na.id=nof.review_activity_id
                        WHERE nof.offer_id=o.id ORDER BY nof.id DESC LIMIT 1)) AS responsible_id,
                o.state::varchar AS business_status,
                'Review source obligations. Use safe reconciliation for financial cases, or audited review for expired unsent invitations with no order/payment history.'::varchar AS next_action
            FROM gt_bis_offer o LEFT JOIN mail_activity a ON a.id = o.payment_activity_id
                JOIN gt_bis_policy p ON p.id=o.policy_id
            WHERE o.payment_exception IS NOT NULL OR o.state = 'exception' OR o.expiry_blocked
            UNION ALL
            SELECT b.id * 4 + 1, 'STOCK/' || b.id,
                CASE WHEN b.shortage_open THEN 'stock_shortage' ELSE 'scheduler_processing_failure' END,
                '2_high', b.company_id, NULL::integer, b.warehouse_id, b.product_id, b.id,
                NULL::integer, NULL::integer, NULL::integer,
                COALESCE((SELECT min(e.event_datetime) FROM gt_bis_event e WHERE e.bucket_id = b.id
                    AND e.event_type IN ('stock_shortage_detected', 'scheduler_processing_failed')
                    AND e.event_datetime > COALESCE((SELECT max(r.event_datetime) FROM gt_bis_event r
                        WHERE r.bucket_id=b.id AND r.event_type='exception_resolved'), '1900-01-01')), b.last_checked_at),
                b.last_checked_at, COALESCE(a.user_id, b.shortage_manager_id), b.operational_status::varchar,
                'Recheck actual warehouse availability and outstanding commitments.'::varchar
            FROM gt_bis_stock_bucket b LEFT JOIN mail_activity a ON a.id = b.shortage_activity_id
            WHERE b.shortage_open OR b.operational_status = 'error'
            UNION ALL
            SELECT n.id * 4 + 2, 'MAIL/' || n.id,
                CASE WHEN n.notification_type='expiry_reminder' THEN 'reminder_delivery_failure' ELSE 'invitation_delivery_failure' END,
                '3_normal', n.company_id, n.website_id, w.warehouse_id, w.product_id, w.bucket_id,
                n.offer_id, n.id, NULL::integer, n.failed_at, n.write_date, COALESCE(na.user_id, p.shortage_manager_id),
                n.state::varchar, 'Review mail configuration; retry only while the notification remains eligible.'::varchar
            FROM gt_bis_notification n JOIN gt_bis_waitlist w ON w.id=n.waitlist_id
                JOIN gt_bis_policy p ON p.id=w.policy_id
                LEFT JOIN mail_activity na ON na.id=n.review_activity_id
            WHERE n.state IN ('failed', 'unknown')
        ''')

    def action_review_source(self):
        self.check_access('read')
        self.ensure_one()
        record = self.notification_id or self.offer_id or self.bucket_id
        record.check_access('read')
        return dict(type='ir.actions.act_window', res_model=record._name,
            res_id=record.id, views=[(False, 'form')], name=self.name)

    def action_safe_recheck(self):
        self.check_access('read')
        if not self.env.user.has_group('gt_back_in_stock_priority_offers.group_manager'):
            raise AccessError(_('Priority manager required.'))
        for incident in self:
            if incident.notification_id:
                incident.notification_id.action_retry()
            elif incident.offer_id:
                incident.offer_id.action_recheck_purchase()
            else:
                incident.bucket_id.action_recheck_availability()
        return True
