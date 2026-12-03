from odoo import fields, http, models, _
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.http import request
from odoo.tools import email_normalize

from .bis_website import PriorityStock
from odoo.addons.website_sale.controllers.payment import PaymentPortal
from odoo.addons.website_sale.controllers.cart import Cart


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

