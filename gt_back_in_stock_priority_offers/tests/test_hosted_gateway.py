"""The standard hosted adapter and signed HTTP callbacks, no gateway network."""
import secrets
from unittest.mock import patch

from odoo import fields
from odoo.tests import HttpCase, tagged

from .common import BisCase
from .test_priority_checkout import PriorityCheckoutCase


@tagged('post_install', '-at_install', 'bis_hosted')
class HostedGateway(BisCase, HttpCase):
    accept = PriorityCheckoutCase.accept

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.site.domain = 'https://hosted.example.test'
        cls.product.write({'is_published': True, 'list_price': 25, 'taxes_id': [(5, 0, 0)]})
        cls.provider = cls.env.ref('payment.payment_provider_buckaroo')
        cls.provider.write(dict(active=True, is_live=True, is_published=True,
            buckaroo_website_key='synthetic-merchant', buckaroo_secret_key=secrets.token_urlsafe(32)))
        cls.method = cls.provider.payment_method_ids.filtered(lambda m: m.code == 'card')[:1]

    def setUp(self):
        super().setUp()
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 3)

    def attempt(self):
        offer, order = self.accept()
        tx = self.env['payment.transaction'].create(dict(provider_id=self.provider.id,
            payment_method_id=self.method.id, amount=order.amount_total,
            currency_id=order.currency_id.id, partner_id=order.partner_invoice_id.id,
            operation='online_redirect', sale_order_ids=[(6, 0, order.ids)]))
        return offer, order, tx

    def notification(self, tx, status, invalid=False, **overrides):
        data = dict(brq_invoicenumber=tx.reference, brq_transactions='synthetic-charge',
            brq_currency=tx.currency_id.name, brq_amount=str(tx.amount),
            brq_statuscode=str(status), brq_payment_method='mastercard')
        data.update(overrides)
        data['brq_signature'] = 'invalid' if invalid else self.provider._buckaroo_generate_digital_sign(data)
        response = self.url_open('/payment/buckaroo/webhook', data=data)
        if not invalid:
            self.assertEqual(response.status_code, 200)
            # Standard Odoo processing drives _process and post-processing. The
            # test cursor's fixtures must not be committed by scheduler metadata.
            with patch.object(type(self.env['ir.cron']), '_commit_progress', return_value=60):
                self.env['payment.data']._cron_process()
        return response

    def test_hosted_render_has_no_network(self):
        offer, order, tx = self.attempt()
        with patch('requests.sessions.Session.request', side_effect=AssertionError('No external request permitted')):
            values = tx._get_processing_values()
        self.assertTrue(values.get('redirect_form_html'))
        self.assertIn('https://checkout.buckaroo.nl/html/', values['redirect_form_html'])
        self.assertTrue(offer.payment_obligation)
        self.assertTrue(offer.allocation_held)
        self.assertEqual(tx.state, 'draft')
        self.assertEqual(self.bucket._availability()['allocatable'], 2)

    def test_activated_production_uses_configured_live_hosted_provider(self):
        self.site.bis_payment_provider_id = self.provider
        self.a.email = 'store@example.test'
        self.env['ir.mail_server'].create(dict(name='Isolated SMTP', smtp_host='127.0.0.1', smtp_port=2525))
        self.site.with_user(self.manager).action_bis_enable()
        self.provider.is_live = False
        self.invalid(self.attempt)
        self.provider.is_live = True
        offer, order, tx = self.attempt()
        self.notification(tx, 190)
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'purchased')

    def test_signed_pending_success_and_repeat(self):
        offer, order, tx = self.attempt()
        self.notification(tx, 790)
        self.assertEqual(tx.state, 'pending')
        self.assertTrue(offer.allocation_held)
        self.notification(tx, 190)
        self.assertEqual(tx.state, 'done')
        self.assertEqual(order.state, 'sale')
        self.assertEqual(offer.state, 'purchased')
        self.notification(tx, 190)
        self.assertEqual(self.env['gt.bis.event'].search_count([
            ('offer_id', '=', offer.id), ('event_type', '=', 'purchase_completed')]), 1)

    def test_invalid_signature_cannot_create_financial_evidence(self):
        offer, order, tx = self.attempt()
        response = self.notification(tx, 190, invalid=True)
        self.assertIn(response.status_code, (400, 403))
        self.assertEqual(tx.state, 'draft')
        self.assertFalse(tx.payment_data_ids)
        self.assertTrue(offer.allocation_held)

    def test_signed_wrong_amount_preserves_uncertainty(self):
        offer, order, tx = self.attempt()
        self.notification(tx, 190, brq_amount='26')
        self.assertNotEqual(offer.state, 'purchased')
        self.assertNotEqual(order.state, 'sale')
        self.assertTrue(order.gt_bis_financial_exception)
        self.assertTrue(offer.payment_obligation)
        self.assertTrue(offer.allocation_held)

    def test_signed_failure_retry_same_order(self):
        offer, order, tx = self.attempt()
        self.notification(tx, 490)
        self.assertEqual(tx.state, 'error')
        self.assertEqual(offer.state, 'claimed')
        self.assertEqual(order, self.env['gt.bis.checkout.service']._accept(offer, self.site,
            offer.customer_identity_snapshot, offer.token_digest, self.partner, {}))

    def test_signed_cancel_expired_releases(self):
        from datetime import timedelta
        offer, order, tx = self.attempt()
        with patch.object(fields.Datetime, 'now', return_value=offer.expires_at + timedelta(seconds=1)):
            self.notification(tx, 890)
        self.assertEqual(tx.state, 'cancel')
        self.assertEqual(offer.state, 'expired')
        self.assertFalse(offer.allocation_held)

    def test_conflicting_charge_reference_is_visible(self):
        offer, order, tx = self.attempt()
        self.notification(tx, 790)
        self.notification(tx, 190, brq_transactions='different-synthetic-charge')
        self.assertEqual(tx.state, 'done')
        self.assertEqual(tx.gt_bis_original_provider_reference, 'synthetic-charge')
        self.assertTrue(order.gt_bis_financial_exception)
        self.assertEqual(offer.payment_exception_kind, 'conflicting_payment')
        self.assertNotEqual(order.state, 'sale')
        self.assertTrue(offer.payment_activity_id)
        self.assertTrue(offer.payment_activity_id.user_id.active)
        self.assertTrue(offer.payment_activity_id.user_id.has_group('gt_back_in_stock_priority_offers.group_manager'))

    def test_unknown_provider_status_does_not_release(self):
        offer, order, tx = self.attempt()
        self.notification(tx, 794)
        self.assertEqual(tx.state, 'error')  # Native adapter's unsupported status.
        self.assertTrue(order.gt_bis_financial_exception)
        self.assertTrue(offer.payment_obligation)
        self.assertTrue(offer.allocation_held)

    def test_conflict_after_purchase_preserves_history(self):
        offer, order, tx = self.attempt()
        self.notification(tx, 190)
        self.notification(tx, 190, brq_transactions='different-later-charge')
        self.assertTrue(order.gt_bis_financial_exception)
        self.assertEqual(offer.state, 'purchased')
        self.assertEqual(offer.payment_exception_kind, 'conflicting_payment')
        notification = offer.notification_ids.filtered(lambda n: n.notification_type == 'purchase_confirmation')
        self.assertTrue(notification)
        self.assertFalse(notification._eligible())
        self.assertEqual(self.env['gt.bis.event'].search_count([
            ('offer_id', '=', offer.id), ('event_type', '=', 'purchase_completed')]), 1)

