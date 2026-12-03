from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from .common import BisCase
from .test_priority_checkout import PriorityCheckoutCase


@tagged('post_install', '-at_install', 'bis_release_cancellation')
class ManagerCancellation(BisCase):
    accept = PriorityCheckoutCase.accept
    payment = PriorityCheckoutCase.payment
    process = PriorityCheckoutCase.process

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site.domain='https://manager-cancel.example.test'
        cls.product.write({'is_published':True,'list_price':25,'taxes_id':[(5,0,0)]})
        cls.provider=cls.env.ref('payment.payment_provider_demo')
        cls.provider.write({'is_live':False,'active':True,'company_id':cls.a.id})
        cls.method=cls.env.ref('payment_demo.payment_method_demo')

    def setUp(self):
        super().setUp()
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,3)

    def cancel(self,offer,reason='Customer requested an audited manager cancellation.'):
        offer.with_user(self.manager).action_cancel_priority_offer()
        wizard=self.env['gt.bis.offer.cancel'].with_user(self.manager).create({
            'offer_id':offer.id,'reason':reason})
        return wizard.action_cancel_offer()

    def test_manager_cancel_reason_and_single_release(self):
        offer=self.offer()
        notification=self.env['gt.bis.notification']._prepare('offer_invitation',offer=offer)
        self.cancel(offer)
        self.assertEqual(offer.state,'cancelled')
        self.assertEqual(offer.waitlist_id.state,'cancelled')
        self.assertFalse(offer.allocation_held)
        self.assertFalse(offer.token_digest)
        self.assertEqual(notification.state,'cancelled')
        self.assertFalse(notification.mail_id.body_html)
        events=self.env['gt.bis.event'].search([('offer_id','=',offer.id),('event_type','=','manual_cancellation')])
        self.assertEqual(len(events),1)
        self.assertEqual(events.reason,'Customer requested an audited manager cancellation.')
        self.assertEqual(events.actor_id,self.manager)
        with self.assertRaises(ValidationError):self.cancel(offer)
        self.assertEqual(len(events),1)

    def test_manager_cancel_unpaid_native_cart(self):
        offer,order=self.accept()
        self.cancel(offer)
        self.assertEqual(order.state,'cancel')
        self.assertEqual(offer.state,'cancelled')
        self.assertFalse(offer.allocation_held)

    def test_manager_cancel_rejects_unresolved_payment(self):
        offer,order=self.accept()
        tx=self.payment(order)
        for state in ('draft','pending','authorized'):
            if state=='pending':
                self.process(tx,'pending')
            elif state=='authorized':
                # Native demo authorizes a successful payment when manual
                # capture is enabled; "authorized" is not a simulated input.
                self.provider.capture_manually=True
                self.process(tx,'done')
            self.assertEqual(tx.state,state)
            with self.assertRaises(ValidationError):self.cancel(offer)
            self.assertTrue(offer.allocation_held)
            self.assertTrue(offer.payment_obligation)

    def test_manager_cancel_role_company_and_reason(self):
        offer=self.offer()
        for user in (self.operator,self.ordinary,self.portal,self.env.ref('base.public_user')):
            with self.assertRaises(AccessError):offer.with_user(user).action_cancel_priority_offer()
        with self.assertRaises(AccessError):offer.with_user(self.manager)._cancel_with_reason('Untrusted direct service call.')
        with self.assertRaises(ValidationError):self.cancel(offer,'short')
        with self.assertRaises(ValidationError):self.cancel(offer,'x'*2001)
        self.manager.company_ids=[(4,self.b.id)]
        with self.assertRaises(AccessError):
            offer.with_user(self.manager).with_context(allowed_company_ids=[self.b.id]).action_cancel_priority_offer()
        self.assertEqual(offer.state,'active')
        self.assertTrue(offer.allocation_held)

    def test_manager_cancel_rechecks_after_wizard_open(self):
        offer,order=self.accept()
        wizard=self.env['gt.bis.offer.cancel'].with_user(self.manager).create({
            'offer_id':offer.id,'reason':'Manager reviewed the original unpaid offer.'})
        self.payment(order)
        with self.assertRaises(ValidationError):wizard.action_cancel_offer()
        self.assertTrue(offer.allocation_held)
