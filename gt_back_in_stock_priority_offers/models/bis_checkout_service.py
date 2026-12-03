"""Private checkout authority. A JSON/RPC context cannot manufacture this object."""
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import email_normalize


_AUTHORITY = object()


def authorized(record):
    return record.env.su and record.env.context.get('_bis_authority') is _AUTHORITY


def internal(record):
    if not record.env.su:
        raise AccessError('Internal checkout service required.')
    return record.with_context(_bis_authority=_AUTHORITY)


class CheckoutService(models.AbstractModel):
    _name = 'gt.bis.checkout.service'
    _description = 'Priority checkout coordination'

    @api.model
    def _accept(self, offer, website, identity, digest, partner, order_values):
        """Caller supplies server-derived website values, never request form values."""
        if not self.env.su:
            raise AccessError('Internal checkout service required.')
        offer = offer.with_env(self.env)
        offer.bucket_id._lock()
        offer._authorize_customer(website, identity, digest, action=False)
        if offer.state not in ('active', 'claimed') or offer.expires_at <= fields.Datetime.now():
            raise ValidationError('Offer cannot start checkout.')
        if offer.payment_obligation or offer.order_status_uncertain or offer.bucket_id._availability()['shortage']:
            raise ValidationError('Availability requires review.')
        if not partner or partner != offer.partner_id or email_normalize(partner.email) != identity:
            raise AccessError('Verified checkout customer required.')
        order = offer.sale_order_id
        if order:
            order._bis_validate()
            return order
        values = dict(order_values, partner_id=partner.id, company_id=offer.company_id.id,
                      website_id=website.id, warehouse_id=offer.warehouse_id.id,
                      gt_bis_offer_id=offer.id, gt_bis_checkout_started_at=fields.Datetime.now())
        # Unique(offer_id) plus the bucket revision serialize canonical creation.
        order = internal(self.env['sale.order']).create(values)
        line = internal(self.env['sale.order.line']).create(dict(
            order_id=order.id, product_id=offer.product_id.id,
            product_uom_id=offer.product_id.uom_id.id,
            product_uom_qty=offer.allocated_qty))
        offer._engine_write(dict(sale_order_id=order.id, sale_order_line_id=line.id))
        order._bis_validate()
        offer._transition('claimed')
        return order.with_context(_bis_authority=None)

