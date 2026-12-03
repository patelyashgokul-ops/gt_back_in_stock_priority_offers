import secrets
from datetime import timedelta

from odoo import fields, http, _
from odoo.http import request
from odoo.exceptions import AccessError, ValidationError, UserError

MODULE = 'gt_back_in_stock_priority_offers.'
GENERIC = 'If this request is eligible, verification instructions have been sent. Verify your email to join the priority waitlist.'


class PriorityStock(http.Controller):
    def _env(self):
        return request.env['gt.bis.website.service'].sudo().with_context(
            allowed_company_ids=[request.env.website.company_id.id], website_id=request.env.website.id
        ).with_company(request.env.website.company_id).env

    def _session(self):
        if not request.session.get('bis_scope'):
            request.session['bis_scope'] = secrets.token_urlsafe(32)
        return request.session['bis_scope']

    def _page(self, **values):
        response = request.render(MODULE + 'customer_page', values)
        response.headers.update({'Cache-Control': 'no-store, private', 'Pragma': 'no-cache',
            'Referrer-Policy': 'no-referrer', 'X-Robots-Tag': 'noindex, nofollow',
            'Content-Security-Policy': "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})
        return response

    def _ready(self, existing=False):
        if (request.httprequest.content_length or 0) > 4096:
            raise ValidationError(_('Request too large.'))
        if existing:
            request.env['gt.bis.stock.bucket']._assert_production_ready()
        else:
            request.env.website._bis_ready()
        if not request.env.website.has_ecommerce_access():
            raise AccessError(_('Store access required.'))

    @http.route('/priority-stock/join', type='http', auth='public', website=True, methods=['GET', 'POST'], csrf=True, sitemap=False)
    def join(self, product=None, email='', quantity='1', consent=None, **kw):
        try:
            self._ready()
            env = self._env()
            selected, policy, bucket = env['gt.bis.website.service']._scope(request.env.website, product, quantity, lock=False)
            if request.httprequest.method == 'GET':
                return self._page(mode='join', product=selected, maximum=policy.offer_quantity,
                    email=request.env.user.email if not request.env.user._is_public() else '')
            if consent != 'yes' or len(email) > 254 or kw:
                raise ValidationError(_('Review your email, quantity and consent.'))
            challenge, selector = env['gt.bis.identity.challenge']._issue(
                request.env.website, selected, email, 'waitlist_registration', self._session(), int(quantity), True)
            if selector:
                request.session['bis_challenge'] = selector
                request.session['bis_purpose'] = 'waitlist_registration'
            return self._page(mode='verify', message=_(GENERIC))
        except (AccessError, ValidationError, UserError):
            return self._page(message=_('Priority registration is unavailable. Check the selected product and try again later.'))

    @http.route('/priority-stock/verify', type='http', auth='public', website=True, methods=['GET', 'POST'], csrf=True, sitemap=False)
    def verify(self, code='', **kw):
        try:
            self._ready(existing=request.session.get('bis_purpose') == 'offer_identity_verification')
            if request.httprequest.method == 'GET':
                return self._page(mode='verify')
            env = self._env()
            purpose = request.session.get('bis_purpose', '')
            challenge = env['gt.bis.identity.challenge']._verify(request.session.get('bis_challenge', ''),
                code, request.env.website, purpose, self._session())
            if not challenge:
                return self._page(mode='verify', message=_('Verification unavailable. Check your code or request a new one.'))
            if purpose == 'waitlist_registration':
                waiter = env['gt.bis.website.service']._register_verified(challenge, request.env.website)
                request.session['bis_waiter'] = dict(id=waiter.id, identity=challenge.email_normalized,
                    website=request.env.website.id, until=str(fields.Datetime.now() + timedelta(minutes=15)))
                return self._page(mode='confirmed', message=_('Your waitlist registration has been confirmed. We will notify you when a purchase offer becomes available for you. Purchase opportunities depend on stock availability.'))
            pending = request.session.get('bis_offer_pending', {})
            offer = env['gt.bis.offer'].browse(pending.get('id', 0)).exists()
            offer._authorize_customer(request.env.website, challenge.email_normalized, pending.get('digest'))
            if challenge.offer_id != offer:
                raise AccessError(_('Offer unavailable.'))
            request.session['bis_offer_authorized'] = dict(id=offer.id, digest=pending['digest'],
                identity=challenge.email_normalized, until=str(fields.Datetime.now() + timedelta(minutes=15)))
            env['gt.bis.website.service']._audit('identity_verified', offer.waitlist_id, offer)
            env['gt.bis.website.service']._audit('offer_access_authorized', offer.waitlist_id, offer)
            return request.redirect('/priority-stock/offer', code=303)
        except (AccessError, ValidationError, UserError):
            return self._page(message=_('Verification unavailable.'))

    @http.route('/priority-stock/resend', type='http', auth='public', website=True, methods=['POST'], csrf=True, sitemap=False)
    def resend(self, **kw):
        try:
            self._ready(existing=request.session.get('bis_purpose') == 'offer_identity_verification')
            env = self._env()
            old = env['gt.bis.identity.challenge'].search([('selector', '=', request.session.get('bis_challenge', '')),
                ('session_digest', '=', env['gt.bis.identity.challenge']._digest(self._session())),
                ('website_id', '=', request.env.website.id), ('company_id', '=', request.env.website.company_id.id)], limit=1)
            if old:
                c, selector = env['gt.bis.identity.challenge']._issue(request.env.website, old.product_id,
                    old.email_normalized, old.purpose, self._session(), old.requested_qty,
                    bool(old.consent_at), old.offer_id)
                if selector:
                    request.session['bis_challenge'] = selector
        except (AccessError, ValidationError, UserError):
            pass
        return self._page(mode='verify', message=_(GENERIC))

    @http.route('/priority-stock/offer/exchange', type='http', auth='public', website=True, methods=['POST'], csrf=True, sitemap=False)
    def exchange(self, invitation='', **kw):
        try:
            self._ready(existing=True)
            env = self._env()
            if len(invitation) > 180 or invitation.count('.') != 1:
                raise ValidationError(_('Offer unavailable.'))
            reference, raw = invitation.split('.')
            if not env['gt.bis.rate.limit']._take(request.env.website, 'token_global', 'all', 1000):
                raise AccessError(_('Offer unavailable.'))
            if not env['gt.bis.rate.limit']._take(request.env.website, 'token', self._session(), 10):
                raise AccessError(_('Offer unavailable.'))
            offer = env['gt.bis.offer'].search([('public_reference', '=', reference),
                ('website_id', '=', request.env.website.id), ('company_id', '=', request.env.website.company_id.id)], limit=1)
            if not offer or not offer._check_token(raw, offer.customer_identity_snapshot):
                raise AccessError(_('Offer unavailable.'))
            request.session['bis_offer_pending'] = dict(id=offer.id, digest=offer.token_digest)
            request.session.pop('bis_offer_authorized', None)
            return self._page(mode='identity')
        except (AccessError, ValidationError, UserError):
            return self._page(message=_('Offer unavailable.'))

    @http.route('/priority-stock/offer/identity', type='http', auth='public', website=True, methods=['POST'], csrf=True, sitemap=False)
    def offer_identity(self, **kw):
        try:
            self._ready(existing=True)
            env = self._env()
            pending = request.session.get('bis_offer_pending', {})
            offer = env['gt.bis.offer'].browse(pending.get('id', 0)).exists()
            offer._authorize_customer(request.env.website, offer.customer_identity_snapshot, pending.get('digest'))
            c, selector = env['gt.bis.identity.challenge']._issue(request.env.website, offer.product_id,
                offer.customer_identity_snapshot, 'offer_identity_verification', self._session(), offer=offer)
            if selector:
                request.session['bis_challenge'] = selector
                request.session['bis_purpose'] = 'offer_identity_verification'
        except (AccessError, ValidationError, UserError):
            pass
        return self._page(mode='verify', message=_(GENERIC))

    def _authorized_offer(self, action=True):
        proof = request.session.get('bis_offer_authorized', {})
        if not proof or fields.Datetime.now() >= fields.Datetime.to_datetime(proof['until']):
            raise AccessError(_('Verification required.'))
        offer = self._env()['gt.bis.offer'].browse(proof['id']).exists()
        offer._authorize_customer(request.env.website, proof['identity'], proof['digest'], action=action)
        return offer, proof

    @http.route('/priority-stock/offer', type='http', auth='public', website=True, methods=['GET'], sitemap=False)
    def offer(self, **kw):
        try:
            self._ready(existing=True)
            if not request.session.get('bis_offer_authorized'):
                return self._page(mode='exchange')
            offer, proof = self._authorized_offer(action=False)
            # Price uses the visitor's standard website fiscal/pricelist context,
            # never a sudo partner or a new cart/order.
            info = request.env['product.product'].browse(offer.product_id.id)._get_combination_info_variant(add_qty=offer.allocated_qty)
            return self._page(mode='offer', offer=offer, price=info['price'], currency=info['currency'],
                availability_review=bool(offer.bucket_id._availability()['shortage'] or offer.stock_shortage),
                server_now=fields.Datetime.now().isoformat() + 'Z', expires=offer.expires_at.isoformat() + 'Z')
        except (AccessError, ValidationError, UserError):
            return self._page(message=_('Offer unavailable or verification required.'))

    @http.route('/priority-stock/offer/decline', type='http', auth='public', website=True, methods=['POST'], csrf=True, sitemap=False)
    def decline(self, confirm='', **kw):
        try:
            self._ready(existing=True)
            if confirm != 'yes':
                raise ValidationError(_('Explicit confirmation required.'))
            offer, proof = self._authorized_offer(action=False)
            offer._decline_verified(request.env.website, proof['identity'], proof['digest'])
            request.session.pop('bis_offer_authorized', None)
            return self._page(message=_('Your priority offer has been declined.'))
        except (AccessError, ValidationError, UserError):
            return self._page(message=_('Offer unavailable or requires review.'))

    @http.route('/priority-stock/cancel', type='http', auth='public', website=True, methods=['POST'], csrf=True, sitemap=False)
    def cancel(self, confirm='', **kw):
        try:
            self._ready()
            proof = request.session.get('bis_waiter', {})
            if confirm != 'yes' or not proof or proof['website'] != request.env.website.id or fields.Datetime.now() >= fields.Datetime.to_datetime(proof['until']):
                raise AccessError(_('Verification required.'))
            self._env()['gt.bis.waitlist'].browse(proof['id'])._cancel_verified(request.env.website, proof['identity'])
            request.session.pop('bis_waiter', None)
            return self._page(message=_('Your waitlist registration has been cancelled.'))
        except (AccessError, ValidationError, UserError):
            return self._page(message=_('Registration unavailable. Outstanding offers require the authorized offer workflow.'))
