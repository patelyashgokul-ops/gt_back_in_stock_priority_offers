from odoo import fields, models
from odoo.exceptions import AccessError

class Event(models.Model):
    _name = 'gt.bis.event'
    _inherit = 'gt.bis.protected'
    _description = 'Immutable Priority Audit Event'
    _order = 'event_datetime desc, id desc'
    name = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True)
    website_id = fields.Many2one('website', check_company=True)
    bucket_id = fields.Many2one('gt.bis.stock.bucket', check_company=True)
    waitlist_id = fields.Many2one('gt.bis.waitlist', check_company=True)
    offer_id = fields.Many2one('gt.bis.offer', check_company=True)
    event_type = fields.Selection([(s,s.replace('_',' ').title()) for s in ('offer_claimed','offer_expired','offer_declined','manual_cancellation','payment_pending','exception_detected','allocation_created','allocation_released','offer_rotated','stock_shortage_detected','stock_availability_recovered','scheduler_processing_failed','allocation_exception_detected','exception_resolved')], required=True)
    warehouse_id = fields.Many2one(related='bucket_id.warehouse_id', store=True)
    product_id = fields.Many2one(related='bucket_id.product_id', store=True)
    event_datetime = fields.Datetime(default=fields.Datetime.now, required=True)
    actor_id = fields.Many2one('res.users', required=True)
    actor_type = fields.Selection([('user','User'),('system','System')], required=True)
    previous_state = fields.Char()
    new_state = fields.Char()
    quantity = fields.Integer()
    reason = fields.Text()
    message = fields.Text()

    def _service_write(self, vals):
        raise AccessError('Audit history is append-only.')
