from odoo import fields, http, models, _
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.http import request
from odoo.tools import config, email_normalize

from .bis_website import PriorityStock
from odoo.addons.website_sale.controllers.payment import PaymentPortal
from odoo.addons.website_sale.controllers.cart import Cart
from odoo.addons.website_sale.controllers.main import WebsiteSale


class PriorityCheckout(PriorityStock):
    @http.route('/priority-stock/offer/accept', type='http', auth='public', website=True,
                methods=['POST'], csrf=True, sitemap=False)
    def accept(self, **kw):
        try:
            self._ready(existing=True)
            if kw:
                raise ValidationError(_('Invalid checkout request.'))
            # All business work rolls back if customer/cart creation fails.
            with request.env.cr.savepoint():
                offer, proof = self._authorized_offer(action=False)
                offer.bucket_id._lock()
                if offer.state not in ('active', 'claimed'):
                    raise ValidationError(_('This offer cannot start checkout.'))
                partner = offer.partner_id
                user = request.env.user
                if not user._is_public():
                    if email_normalize(user.partner_id.email) != offer.customer_identity_snapshot or (partner and partner != user.partner_id):
                        raise AccessError(_('Sign in with the customer account assigned to this offer.'))
                    partner = user.partner_id.with_env(offer.env)
                elif not partner:
                    # Email proof grants purchase authority, never existing account access.
                    candidates = offer.env['res.partner'].search([
                        ('email_normalized', '=', offer.customer_identity_snapshot),
                        ('company_id', 'in', [False, offer.company_id.id]), ('parent_id', '=', False)])
                    if candidates.filtered('user_ids'):
                        raise AccessError(_('Please sign in to your existing customer account.'))
                    partner = candidates[:1] or offer.env['res.partner'].create(dict(
                        name=offer.email, email=offer.email, type='contact'))
                if user._is_public() and partner.user_ids:
                    raise AccessError(_('Please sign in to your customer account.'))
                if not offer.partner_id:
                    # One-time contact binding after proof; identity and FIFO do not change.
                    models.Model.write(offer.waitlist_id, {'partner_id': partner.id})
                    models.Model.write(offer, {'partner_id': partner.id})
                ordinary = request.cart
                values = request.env.website._prepare_sale_order_values(partner)
                order = offer.env['gt.bis.checkout.service']._accept(offer, request.env.website,
                    proof['identity'], proof['digest'], partner, values)
                order._portal_ensure_token()
            if ordinary and ordinary != order and not ordinary.gt_bis_offer_id:
                request.session['bis_ordinary_cart'] = dict(id=ordinary.id, website=ordinary.website_id.id,
                    partner=ordinary.partner_id.id)
            proof = dict(proof, until=str(offer.expires_at))
            request.session['bis_offer_authorized'] = proof
            request.session['sale_order_id'] = order.id
            request.session['website_sale_cart_quantity'] = order.cart_quantity
            request.cart = order
            return request.redirect('/shop/checkout', code=303)
        except (AccessError, ValidationError, UserError) as error:
            return self._page(message=str(error))

    @http.route('/priority-stock/ordinary-cart', type='http', auth='public', website=True,
                methods=['POST'], csrf=True, sitemap=False)
    def ordinary_cart(self, **kw):
        saved = request.session.get('bis_ordinary_cart', {})
        website = request.env.website
        order = request.env['sale.order'].sudo().browse(saved.get('id', 0)).exists()
        if (order and saved.get('website') == website.id and order.website_id == website
                and order.partner_id.id == saved.get('partner') and order.state == 'draft'
                and not order.gt_bis_offer_id and (request.env.user._is_public()
                    or order.partner_id in (website.user_id.partner_id, request.env.user.partner_id))):
            request.session['sale_order_id'] = order.id
            request.session['website_sale_cart_quantity'] = order.cart_quantity
        else:
            website.sale_reset()
            # Suppress native abandoned priority cart recovery when returning to an empty cart.
            request.session['sale_order_id'] = False
        return request.redirect('/shop/cart', code=303)

    @http.route('/priority-stock/purchase', type='http', auth='public', website=True,
                methods=['GET'], sitemap=False)
    def purchase_status(self, **kw):
        proof = request.session.get('bis_offer_authorized', {})
        offer = self._env()['gt.bis.offer'].browse(proof.get('id', 0)).exists()
        if (not offer or offer.website_id != request.env.website
                or proof.get('identity') != offer.customer_identity_snapshot
                or (not request.env.user._is_public() and request.env.user.partner_id != offer.partner_id)):
            return self._page(message=_('Offer unavailable or verification required.'))
        order = offer.sale_order_id
        if offer.state == 'purchased' and order.state == 'sale' and order._bis_payment_complete():
            response = request.render('gt_back_in_stock_priority_offers.purchase_receipt', dict(offer=offer, order=order))
            response.headers.update({'Cache-Control': 'no-store, private', 'Referrer-Policy': 'no-referrer',
                                     'X-Robots-Tag': 'noindex, nofollow'})
            return response
        if offer.state in ('expired', 'cancelled', 'declined'):
            message = _('This purchase offer has expired. You may join the priority waitlist again for a future purchase opportunity.')
        elif offer.payment_exception or offer.stock_shortage:
            message = _('We are reviewing product availability. Please contact the store if further assistance is required.')
        elif offer.payment_obligation:
            message = _('Your payment is being processed. Your purchase allocation remains protected while we verify the payment result.')
        elif offer.time_expired:
            message = _('This purchase offer has expired. You may join the priority waitlist again for a future purchase opportunity.')
        else:
            message = _('Your priority purchase is awaiting checkout.')
        return self._page(message=message)


class ProtectedPaymentPortal(PaymentPortal):
    @http.route()
    def shop_payment_transaction(self, order_id, access_token, amount=None, **kwargs):
        order = self._document_check_access('sale.order', order_id, access_token)
        order._bis_buckets()._lock()
        order._bis_check_session()
        return super().shop_payment_transaction(order_id, access_token, amount=amount, **kwargs)


class ProtectedCart(Cart):
    @http.route()
    def cart(self, id=None, access_token=None, **post):
        if id:
            order = request.env['sale.order'].sudo().browse(int(id)).exists()
            if order.gt_bis_offer_id:
                order._bis_check_session()
                order._bis_validate()
        return super().cart(id=id, access_token=access_token, **post)


class PriorityOrderConfirmation(WebsiteSale):
    @http.route()
    def shop_payment_validate(self, sale_order_id=None, **post):
        if sale_order_id is not None:
            try:
                sale_order_id = int(sale_order_id)
            except (TypeError, ValueError):
                return request.not_found()
            if sale_order_id != request.session.get('sale_last_order_id'):
                return request.not_found()
        return super().shop_payment_validate(sale_order_id=sale_order_id, **post)

    def _get_shop_payment_values(self, order, **kwargs):
        values = super()._get_shop_payment_values(order, **kwargs)
        if order._bis_buckets():
            site = order.website_id.sudo()
            production = site.bis_existing_enabled
            methods = values.get('payment_methods_sudo')
            if methods is not None:
                values['payment_methods_sudo'] = methods.filtered(lambda m:
                    (m.provider_id.code == 'buckaroo' and m.provider_id.is_live
                     and (not production or m.provider_id == site.bis_payment_provider_id)) or
                    (m.provider_id.code == 'demo' and not m.provider_id.is_live and not production and config['test_enable']))
            if 'tokens_sudo' in values:
                values['tokens_sudo'] = values['tokens_sudo'].browse()
        return values

    @http.route()
    def process_express_checkout(self, billing_address, shipping_address=None, shipping_option=None, **kwargs):
        order = request.cart
        if order.gt_bis_offer_id:
            raise ValidationError(_('Please use the standard priority checkout.'))
        if order:
            order._bis_validate()
        return super().process_express_checkout(billing_address, shipping_address=shipping_address,
                                               shipping_option=shipping_option, **kwargs)

    @http.route()
    def shop_payment_confirmation(self, **post):
        order = request.env['sale.order'].sudo().browse(request.session.get('sale_last_order_id') or []).exists()
        if order.gt_bis_offer_id:
            return request.redirect('/priority-stock/purchase', code=303)
        return super().shop_payment_confirmation(**post)

