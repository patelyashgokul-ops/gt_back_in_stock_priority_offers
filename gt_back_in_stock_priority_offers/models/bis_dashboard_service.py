"""Authorized ORM dashboard. All drill-down domains are built on the server."""
from collections import defaultdict
from datetime import datetime, time, timedelta

import pytz
from dateutil.relativedelta import relativedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

MODULE = 'gt_back_in_stock_priority_offers.'


class Dashboard(models.AbstractModel):
    _name = 'gt.bis.dashboard'
    _description = 'Priority offer management dashboard'

    @api.model
    def _authorize(self):
        if not self.env.user.has_group(MODULE + 'group_operator') or self.env.user.share:
            raise AccessError(_('Back-in-Stock operator access is required.'))

    @api.model
    def _financial_access(self):
        return (self.env.user.has_group(MODULE + 'group_financial_reporting')
            and self.env['sale.order'].has_access('read')
            and self.env['sale.order.line'].has_access('read'))

    @api.model
    def _filters(self, filters):
        self._authorize()
        keys = {'company_id', 'website_id', 'warehouse_id', 'product_id', 'product_tmpl_id', 'categ_id', 'period', 'date_from', 'date_to'}
        if not isinstance(filters, dict) or set(filters) - keys:
            raise ValidationError(_('Invalid reporting filters.'))
        company_ids = self.env.companies.ids  # validates allowed_company_ids too
        company = filters.get('company_id')
        if company and (type(company) is not int or company not in company_ids):
            raise AccessError(_('Company is outside the active authorized scope.'))
        domain = [('company_id', 'in', [company] if company else company_ids)]
        models_by_key = {'website_id': 'website', 'warehouse_id': 'stock.warehouse',
            'product_id': 'product.product', 'product_tmpl_id': 'product.template', 'categ_id': 'product.category'}
        for key, model in models_by_key.items():
            value = filters.get(key)
            if value:
                if type(value) is not int or value <= 0:
                    raise ValidationError(_('Invalid scope selection.'))
                record = self.env[model].browse(value).exists()
                record.check_access('read')
                if not record or ('company_id' in record._fields and record.company_id and record.company_id.id not in ([company] if company else company_ids)):
                    raise AccessError(_('Scope is unavailable in the selected companies.'))
                path = {'product_tmpl_id': 'product_id.product_tmpl_id', 'categ_id': 'product_id.categ_id'}.get(key, key)
                domain.append((path, '=' if key != 'categ_id' else 'child_of', value))
        now = fields.Datetime.now()
        try:
            tz = pytz.timezone(self.env.context.get('tz') or self.env.user.tz or 'UTC')
        except (pytz.UnknownTimeZoneError, TypeError):
            raise ValidationError(_('Invalid reporting timezone.'))
        today = pytz.UTC.localize(now).astimezone(tz).date()
        period = filters.get('period', 'last30')
        if not isinstance(period, str):
            raise ValidationError(_('Invalid reporting period.'))
        starts = {'today': today, 'last7': today - timedelta(days=6), 'last30': today - timedelta(days=29),
            'month': today.replace(day=1), 'last_month': today.replace(day=1) - relativedelta(months=1)}
        end = today + timedelta(days=1)
        if period == 'last_month':
            end = today.replace(day=1)
        if period == 'custom':
            try:
                if any(not isinstance(filters.get(key), str) or len(filters[key]) != 10 for key in ('date_from', 'date_to')):
                    raise ValueError()
                start = fields.Date.to_date(filters['date_from'])
                end = fields.Date.to_date(filters['date_to']) + timedelta(days=1)
                if not start or start >= end:
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise ValidationError(_('Choose a valid inclusive date range.'))
        elif period == 'all':
            return domain, None, None, now
        elif period in starts:
            start = starts[period]
        else:
            raise ValidationError(_('Unknown reporting period.'))
        def utc(day):
            return tz.localize(datetime.combine(day, time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        return domain, utc(start), utc(end), now

    @api.model
    def _period(self, domain, field, start, end):
        return domain + ([(field, '>=', start), (field, '<', end)] if start else [])

    @api.model
    def _action(self, model, domain, name, modes='list,form'):
        return dict(type='ir.actions.act_window', name=name, res_model=model,
            views=[(False, mode) for mode in modes.split(',')], domain=domain,
            context={'tz':self.env.context.get('tz') or self.env.user.tz or 'UTC'})

    @api.model
    def get_dashboard(self, filters=None):
        domain, start, end, now = self._filters({} if filters is None else filters)
        Offer, Wait = self.env['gt.bis.offer'], self.env['gt.bis.waitlist']
        waiting_action = domain + [('eligible_for_allocation', '=', True)]
        from odoo.fields import Domain
        # Validate shared policy/scope eligibility once for this request. Native
        # drill-downs retain the named search field and re-evaluate on opening.
        waiting = list(Domain(domain) & Wait._search_eligibility('=', True))
        eligible = domain + Offer._purchase_eligible_domain(now)
        pending = domain + ['|', ('payment_obligation', '=', True), ('payment_exception', '!=', False)]
        cohort = self._period(domain, 'issued_at', start, end)
        purchased = self._period(domain + [('state', '=', 'purchased'), ('purchased_at', '!=', False)], 'purchased_at', start, end)
        expired = self._period(domain + [('state', '=', 'expired')], 'expired_at', start, end)
        soon = eligible + [('expires_at', '<=', now + timedelta(hours=24))]
        cards = []
        def card(key, label, model, dom, basis, icon, value=None, help=None):
            model_obj = self.env[model]
            cards.append(dict(key=key, label=label, value=model_obj.search_count(dom) if value is None else value,
                basis=basis, icon=icon, help=help or basis, action=self._action(model, dom, label)))
        card('waiting', _('Waiting Customers'), Wait._name, waiting_action, _('Current registrations'), 'users', Wait.search_count(waiting))
        identities = Wait._read_group(waiting, ['company_id'], ['customer_identity_key:count_distinct'])
        unique = sum(row[1] for row in identities)
        card('active', _('Active Purchase Offers'), Offer._name, eligible, _('Current eligible offers'), 'ticket')
        held = Offer.search(domain + [('allocation_held', '=', True)])
        buckets = held.bucket_id
        quantities = buckets.sudo()._report_hold_quantities(held.sudo())
        by_uom = defaultdict(float)
        for bucket in buckets:
            by_uom[bucket.product_id.uom_id.display_name] += quantities[bucket.id]
        hold_value = ' · '.join('%g %s' % (qty, uom) for uom, qty in sorted(by_uom.items())) or '0'
        bucket_dom = [('company_id', 'in', self.env.companies.ids), ('id', 'in', buckets.ids)]
        card('holds', _('Logically Allocated Units'), 'gt.bis.stock.bucket', bucket_dom, _('Current priority holds by UoM'), 'cubes', hold_value,
            _('Outstanding priority commitments after native demand overlap. Ordinary payment holds remain protected separately.'))
        card('expiring', _('Offers Expiring Soon'), Offer._name, soon, _('Current · next 24 hours'), 'clock-o')
        card('pending', _('Payment Pending'), Offer._name, pending, _('Current unresolved obligations'), 'hourglass-half')
        card('purchased', _('Completed Purchases'), Offer._name, purchased, _('Period · completion date'), 'check-circle')
        card('expired', _('Expired Offers'), Offer._name, expired, _('Period · safe expiry date'), 'calendar-times-o')
        totals = Offer._read_group(cohort, [], ['purchased_count:sum', 'resolved_count:sum', 'unresolved_count:sum'])[0]
        bought, resolved, unresolved = totals
        conversion = round(bought / resolved * 100, 2) if resolved else None
        card('conversion', _('Offer Conversion Rate'), Offer._name, cohort, _('Period · issuance cohort'), 'pie-chart',
            '%g%%' % conversion if conversion is not None else _('N/A'),
            _('Purchased / resolved offers in the issuance cohort. Unresolved offers are excluded. Later resolution changes older cohorts.'))
        financial = self._financial_access()
        sales = self._sales(purchased) if financial else None
        if financial:
            card('sales', _('Offer-Linked Sales Value'), Offer._name, purchased + [('sale_order_id.state', '=', 'sale')],
                _('Period · completed purchases, currently confirmed'), 'money',
                ' · '.join('%s: %s %s' % (row['company'], row['formatted'], row['currency']) for row in sales['companies'])
                    or (_('N/A · historical rate missing') if sales['missing_rate_companies'] else '0'),
                _('Confirmed eligible product-line untaxed value after standard line discounts; excludes delivery, cancelled orders and unrelated lines. Not collected cash or accounting revenue.'))
        exceptions = self._exception_domain(domain)
        card('exceptions', _('Operational Exceptions'), 'gt.bis.exception.report', exceptions, _('Current unresolved incidents'), 'exclamation-triangle')
        outcome_counts = dict(purchased=bought, expired=0, declined=0, cancelled=0, unresolved=unresolved)
        for state, count in Offer._read_group(cohort + [('resolved_count', '=', 1), ('state', '!=', 'purchased')], ['state'], ['__count']):
            outcome_counts[state] = count
        labels = dict(purchased=_('Purchased'), expired=_('Expired'), declined=_('Declined'), cancelled=_('Cancelled'), unresolved=_('Unresolved'))
        outcomes = [dict(state=state, label=labels[state], count=count) for state, count in outcome_counts.items()]
        demand = Wait._read_group(waiting, ['product_id'], ['__count', 'requested_qty:sum', 'registered_at:min'],
            order='requested_qty:sum desc', limit=10)
        upcoming = Offer.search_read(soon, ['name', 'product_id', 'allocated_qty', 'website_id', 'expires_at', 'notification_status', 'state'],
            order='expires_at, id', limit=10)
        for row in upcoming:
            row['remaining_hours'] = round((row['expires_at'] - now).total_seconds() / 3600, 1)
        incidents = self.env['gt.bis.exception.report'].search_read(exceptions,
            ['name', 'category', 'severity', 'product_id', 'detected_at', 'next_action'], limit=10, order='severity, detected_at')
        incident_fields = self.env['gt.bis.exception.report']._fields
        category_labels = dict(incident_fields['category']._description_selection(self.env))
        severity_labels = dict(incident_fields['severity']._description_selection(self.env))
        for row in incidents:
            row.update(category_label=category_labels.get(row['category'],row['category']),
                severity_label=severity_labels.get(row['severity'],row['severity']))
        events = self.env['gt.bis.event'].search_read(domain, ['event_type', 'event_datetime', 'product_id', 'offer_id'], limit=15)
        event_labels = dict(self.env['gt.bis.event']._fields['event_type']._description_selection(self.env))
        for row in events:
            row['label'] = event_labels.get(row['event_type'], row['event_type'])
        trends = {}
        for key, model, field, extra in [
            ('verified', Wait, 'verified_at', [('verified_at', '!=', False)]),
            ('issued', Offer, 'issued_at', []), ('purchased', Offer, 'purchased_at', [('purchased_at', '!=', False)]),
            ('expired', Offer, 'expired_at', [('expired_at', '!=', False)]),
            ('declined', Offer, 'declined_at', [('declined_at', '!=', False)])]:
            rows = model._read_group(self._period(domain + extra, field, start, end), [field + ':day'], ['__count'], limit=366, order=field + ':day desc')
            trends[key] = [{'date': fields.Date.to_string(day), 'count': count} for day, count in reversed(rows)]
        return dict(cards=cards, unique_customers=unique, server_now=now, period_start=start, period_end=end,
            cohort=dict(purchased=bought, resolved=resolved, unresolved=unresolved, conversion=conversion),
            outcomes=outcomes, demand=[dict(id=p.id, name=p.display_name, registrations=count, quantity=qty,
                uom=p.uom_id.display_name, oldest=oldest,
                action=self._action(Wait._name, waiting_action + [('product_id', '=', p.id)], p.display_name)) for p, count, qty, oldest in demand],
            upcoming=upcoming, exceptions=incidents, events=events, trends=trends, sales=sales,
            actions=dict(offers=self._action(Offer._name, cohort, _('Offer Performance'), 'list,graph,pivot,form'),
                demand=self._action(Wait._name, waiting_action, _('Waitlist Demand'), 'list,graph,pivot,form'),
                exceptions=self._action('gt.bis.exception.report', exceptions, _('Operational Exceptions'), 'list,graph,pivot,form')))

    @api.model
    def _exception_domain(self, domain):
        # SQL view has exactly the same scope fields as the business sources.
        result = []
        for term in domain:
            if term[0] == 'website_id':
                result += ['|', term, '&', ('website_id', '=', False), ('bucket_id.waitlist_ids.website_id', '=', term[2])]
            else:
                result.append(term)
        return result

    @api.model
    def _sales(self, domain):
        if not self._financial_access():
            raise AccessError(_('Financial reporting and underlying Sales access are required.'))
        offers = self.env['gt.bis.offer'].search(domain + [('sale_order_id.state', '=', 'sale')])
        lines = offers.sale_order_line_id
        lines.check_access('read')
        offers.sale_order_id.check_access('read')
        original, companies, trend = defaultdict(float), defaultdict(float), defaultdict(float)
        missing = set()
        for offer in offers:
            line, order = offer.sale_order_line_id, offer.sale_order_id
            if not line or line.is_delivery or line.product_id != offer.product_id:
                continue
            amount = line.price_subtotal
            currency, company = order.currency_id, order.company_id
            day = fields.Date.to_date(order.date_order)
            original[(company.id, currency.id)] += amount
            trend[(fields.Date.to_string(fields.Date.context_today(self, offer.purchased_at)), company.id, currency.id)] += amount
            target = company.currency_id
            if currency != target:
                rates = (currency | target)._get_rates(company, day)
                if any(not rates[c.id][1] or rates[c.id][1] > day for c in currency | target):
                    missing.add(company.id)
                    continue
            companies[company.id] += currency._convert(amount, target, company, day)
        def row(company_id, currency_id, amount):
            company = self.env['res.company'].browse(company_id)
            currency = self.env['res.currency'].browse(currency_id)
            return dict(company_id=company_id, company=company.display_name, currency_id=currency_id,
                currency=currency.name, amount=currency.round(amount), formatted='%.*f' % (currency.decimal_places, currency.round(amount)))
        return dict(original=[row(c, currency, amount) for (c, currency), amount in sorted(original.items())],
            companies=[row(c, self.env['res.company'].browse(c).currency_id.id, amount) for c, amount in sorted(companies.items()) if c not in missing],
            missing_rate_companies=[self.env['res.company'].browse(c).display_name for c in sorted(missing)],
            trend=[dict(row(c, currency, amount), date=day) for (day, c, currency), amount in sorted(trend.items())])

    @api.model
    def get_filter_options(self):
        self._authorize()
        companies = self.env.companies
        def options(model, domain):
            return self.env[model].search_read(domain, ['display_name'], limit=200)
        scope = [('company_id', 'in', companies.ids)]
        products = self.env['gt.bis.policy'].search(scope).product_tmpl_id.product_variant_ids
        return dict(company_id=[dict(id=c.id, display_name=c.display_name) for c in companies],
            website_id=options('website', scope), warehouse_id=options('stock.warehouse', scope),
            product_id=[dict(id=p.id, display_name=p.display_name) for p in products[:200]],
            product_tmpl_id=[dict(id=p.id, display_name=p.display_name) for p in products.product_tmpl_id[:200]],
            categ_id=[dict(id=c.id, display_name=c.display_name) for c in products.categ_id[:200]])
