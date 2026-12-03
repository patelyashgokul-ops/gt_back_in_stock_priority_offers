"""Manager review never converts uncertainty into permission to release stock."""
from datetime import timedelta
from unittest.mock import patch
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from ..models.bis_notification import UNCONFIRMED_INVITATION_EXPIRY
from .common import BisCase
from .test_priority_checkout import PriorityCheckoutCase


@tagged('post_install','-at_install','bis_reporting')
class DeliveryExceptionReview(BisCase):
    accept = PriorityCheckoutCase.accept
    payment = PriorityCheckoutCase.payment
    process = PriorityCheckoutCase.process

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site.domain='https://delivery-review.example.test'
        cls.product.write(dict(list_price=25,is_published=True,taxes_id=[(5,0,0)]))
        cls.provider=cls.env.ref('payment.payment_provider_demo')
        cls.provider.write(dict(active=True,is_live=False,company_id=cls.a.id))
        cls.method=cls.env.ref('payment_demo.payment_method_demo')

    def setUp(self):
        super().setUp()
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,10)

    def incident(self):
        self.registration()
        offer=self.bucket._allocate(limit=1)
        notification=self.env['gt.bis.notification'].create(dict(company_id=self.a.id,website_id=self.site.id,
            waitlist_id=offer.waitlist_id.id,offer_id=offer.id,notification_type='offer_invitation',
            notification_key='review-fixture-%s'%offer.id,recipient=offer.email,state='queued',retry_count=2))
        notification._record_result('failed')
        return offer,notification,offer.expires_at+timedelta(seconds=1)

    def review(self,offer,reason='Verified delivery failure; no order or payment history exists.'):
        return self.env['gt.bis.delivery.review'].with_user(self.manager).create(dict(offer_id=offer.id,reason=reason))

    def test_T341_T345_verified_nonfinancial_resolution(self):
        offer,notification,future=self.incident()
        with patch.object(fields.Datetime,'now',return_value=future):
            self.assertEqual(self.bucket._expire(),0)
            self.assertEqual(offer.state,'exception')
            self.assertTrue(offer.allocation_held)
            action=offer.with_user(self.manager).action_review_delivery_exception()
            self.assertEqual(action['res_model'],'gt.bis.delivery.review')
            wizard=self.review(offer)
            wizard.action_resolve()
            self.assertEqual(offer.state,'expired')
            self.assertFalse(offer.allocation_held)
            self.assertEqual(offer.waitlist_id.state,'expired')
            self.assertEqual(notification.state,'cancelled')
            self.assertFalse(self.policy.automation_enabled)
            self.assertFalse(notification.review_activity_id)
            self.assertEqual(self.bucket._availability()['allocatable'],10)
            self.assertEqual(self.env['sale.order'].search_count([('gt_bis_offer_id','=',offer.id)]),0)
            events=self.env['gt.bis.event'].search([('offer_id','=',offer.id),('event_type','=','exception_resolved')])
            self.assertTrue(events.filtered(lambda e:wizard.reason in (e.reason or '') and e.actor_id==self.manager))
            count=self.env['gt.bis.event'].search_count([('offer_id','=',offer.id),('event_type','=','allocation_released')])
            self.assertEqual(count,1)
            expiry=self.env['gt.bis.event'].search([('offer_id','=',offer.id),('event_type','=','offer_expired')])
            self.assertEqual(expiry.previous_state,'exception')
            self.assertEqual(expiry.new_state,'expired')
            self.invalid(lambda:wizard.action_resolve())
            self.assertEqual(self.env['gt.bis.event'].search_count([('offer_id','=',offer.id),('event_type','=','allocation_released')]),1)

    def test_T342_reason_and_operator_authorization(self):
        offer,notification,future=self.incident()
        with patch.object(fields.Datetime,'now',return_value=future):
            self.bucket._expire()
            self.invalid(lambda:offer.with_user(self.operator).action_review_delivery_exception(),AccessError)
            self.invalid(lambda:self.env['gt.bis.delivery.review'].with_user(self.operator).create(dict(offer_id=offer.id,reason='Unauthorized review')),AccessError)
            wizard=self.review(offer,reason='short')
            self.invalid(lambda:wizard.action_resolve())
            self.assertTrue(offer.allocation_held)

    def test_T343_T344_financial_history_blocks_review(self):
        offer,order=self.accept()
        self.process(self.payment(order),'pending')
        offer._engine_write(dict(state='exception',failure_reason=UNCONFIRMED_INVITATION_EXPIRY))
        with patch.object(fields.Datetime,'now',return_value=offer.expires_at+timedelta(seconds=1)):
            self.invalid(lambda:self.review(offer).action_resolve())
            self.assertTrue(offer.allocation_held)
            self.assertTrue(offer.payment_obligation)
            self.assertEqual(order.transaction_ids.state,'pending')

    def test_T343_serialized_context_cannot_authorize_release(self):
        offer,notification,future=self.incident()
        with patch.object(fields.Datetime,'now',return_value=future):
            self.assertFalse(self.bucket.with_context(_bis_delivery_review=True)._release_offer(offer))
            self.assertEqual(offer.state,'exception')
            self.assertTrue(offer.allocation_held)
