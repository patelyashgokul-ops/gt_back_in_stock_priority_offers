# Back-in-Stock Priority Offers

Golok Technology · Odoo 20 Community only · 20.0.1.0.0 · USD 99 · OPL-1

Give verified waiting customers a time-limited opportunity to buy limited stock,
in FIFO order. Each product variant has its own queue. Invitations authorize one
customer and quantity; safely resolved offers rotate to the next eligible buyer.
Installation leaves production activation and scheduled actions disabled.

This release candidate is provisional. Publisher design approval and the final
publication decision are outstanding. Do not treat this archive as an approved
Apps Store release.

## Installation and dependencies

Back up your database and test in a disposable copy first. Place the single
`gt_back_in_stock_priority_offers` folder in your configured custom addons
directory, restart Odoo, update the Apps list and install **Back-in-Stock Priority
Offers**. Install without demo data for production. Optional demo records are
unpublished sample catalog items and a synthetic contact; they do not activate
policies, create payments or send customer invitations.

Required standard Community modules: `website_sale_stock`, `payment_buckaroo`,
`website_sale`, `sale_stock`, `stock`, `mail`, and their native dependencies.
No Enterprise module or external addon is required. Do not install this application
on other Odoo releases without a separately verified port.

## Roles and permissions

Assign **Back-in-Stock Operator** to staff reviewing queues, offers, operational
exceptions and dashboards. **Back-in-Stock Manager** includes operator access and
permits policy configuration, explicit website activation, cancellation with a
reason, notification retries and supported exception review. Financial visibility
also requires **Back-in-Stock Financial Reporting** and native Sales Order/line
read permissions. Assign only the companies each user needs. Public and portal
customers use verified website flows and cannot browse internal business records.

The dedicated restricted scheduler identity must have the intended companies
configured by an administrator. Do not replace it with an arbitrary user. Native
administrators/database administrators remain trusted system operators.

## Website, warehouse, email and payment setup

1. Set the website company, explicit warehouse and trusted public HTTPS domain.
   Website, warehouse, policy and provider must belong to the same company.
   Warehouses with overlapping location trees are rejected. Websites sharing a
   warehouse share the same company/warehouse/variant stock pool, including a
   website without its own priority policy.
2. Use sellable, storable, untracked products in the standard Unit UoM. Fractional
   quantities, services, kits and tracked inventory are outside the supported scope.
   Configure native inventory receipts and website stock behavior correctly.
3. Configure a company sender address and outgoing mail server. Test mail delivery
   and HTTPS links independently. Native Sent means submitted to the mail transport,
   not inbox delivery. Keep relay, mail archive and backup access restricted.
4. Configure the native Buckaroo hosted redirect provider in the correct company
   and website. Activation requires the selected published live provider with its
   native credentials. Obtain normal merchant sandbox acceptance before deployment;
   local integration tests do not establish merchant connectivity or settlement.
5. Under **Configuration → Priority Policies**, select website and product. Set
   whole-unit offer quantity, validity (positive, at most 720 hours), and optionally
   a reminder strictly inside the offer validity window. Default duration is 24
   hours, quantity 1 and reminder lead time 2 hours when enabled.
6. Review allocation preview and existing commitments. Use the website's explicit
   priority activation action after operational checks. Enable website registration
   and the relevant policy's allocation action intentionally. Configure and enable
   allocation, expiry, stock reconciliation, notification, retention and payment
   reconciliation scheduled actions with their supplied identity and company scope.
   Simply enabling a cron or policy does not bypass the readiness checks.

No activation step should be performed merely to test a newly installed production
database. Use synthetic customers, a separate database and test providers for tests.

## Daily customer and staff workflow

Customers select an out-of-stock variant, join its waitlist and verify email
ownership. The verified queue-entry time determines FIFO, with a stable record
tie-breaker. Duplicate active registrations for the same verified identity and
scope are rejected/reused. An unverified submission does not gain earlier priority.
This is transactional identity verification, not a marketing subscription.

Complete an actual inventory receipt before allocation. Incoming or forecast stock
alone cannot fund an offer. Authorized allocation considers physical stock, native
reserved and unreserved confirmed demand, unresolved logical offers and coordinated
ordinary website payment commitments. Shared websites use one pool.

An invitation identifies the variant, allocated quantity and expiration. Customers
must prove the invited identity; forwarding a link does not transfer ownership.
Existing account holders must sign in to the matching account. Never share raw
links, verification codes or purchase tokens with support.

Accepting an offer opens a dedicated cart with one offer and its authorized quantity.
Complete the standard Odoo address, delivery and payment flow. Other shopping can
be resumed using the ordinary-cart action. Price is calculated using normal Odoo
pricing; the invitation does not lock a price. Priority express checkout, mixed
reward carts, saved payment tokens and direct API payments are unsupported.

A successful validated payment and order confirmation mark the offer and waitlist
purchased exactly once and transfer logical coverage into native Sales Order demand.
Native reservations can be immediate, delayed or partial. They are not deducted
twice. Pending/authorized/uncertain payments retain protection beyond the countdown.
Customers should use the status page and contact the store instead of paying again.

Eligible offers can be declined or cancelled by an authorized action with an audit
reason. Expiry checks outstanding order/payment obligations before releasing stock.
Managers use **Cancel Priority Offer** on an active or claimed offer and enter a
reason of 10–2000 characters. Outstanding or uncertain payment/order obligations
block cancellation; reconcile them first. The action never refunds a payment.
Expired links fail. Only safely released units rotate to the next eligible customer.
Abandoned carts with no unresolved financial obligation can expire safely; elapsed
time alone never proves that a payment failed.

## Payment compatibility

The production boundary is native **Buckaroo hosted online redirect**: local form
signing, native signed returns/webhooks, pending, success, failure/cancel, duplicate
callbacks, authorized versus captured, and late/conflicting outcomes. Verification
uses isolated locally signed fixtures, without external gateway submission. Actual
merchant credentials, connectivity and bank settlement are deployment checks.

Native demo payments are test-only on an unactivated isolated website with Odoo's
server test flag. They are rejected on activated sites. Zero-total orders use native
confirmation without inventing a payment. Other providers, manual bank transfer,
COD, payment tokenization and direct API initiation are excluded for protected
stock. Unrelated ordinary orders retain standard Odoo payment behavior.

Late success after safe release creates a financial review exception; it does not
resurrect an expired offer or take another customer's allocation. No automatic
refund is implemented. Verify financial facts through native payment records and
the provider before taking an authorized financial action.

## Exceptions and audit history

Review Operational Exceptions, payment-pending offers, stock scopes and the
notification queue daily. External stock reductions can create a shortage: review
native reservations and orders, replenish stock or resolve the actual obligation.
Do not clear protected flags or change SQL records manually. Use supported native
payment reconciliation and the explicitly audited delivery-review action where
available. A delivery review cannot settle a financial uncertainty.

Audit events preserve lifecycle decisions, quantities, actors and reasons.
Operators cannot rewrite FIFO times, fabricate purchases or delete history.
Native order cancellation releases only verified safe commitments. Refunds without
a physical return do not create inventory. Historical purchases remain in history.

## Dashboard, reporting and export

Dashboard cards show verified waiting customers, active offers, logical units,
offers expiring soon, payment pending, completed purchases, expired offers,
conversion, permitted offer-linked sales value and current operational exceptions.
Each card opens its matching domain. Current obligation cards include older
unresolved commitments; they must not disappear because of a recent date filter.
Offer cohorts use issuance dates; historical event reports use event dates.

**Conversion = purchased offers / resolved offers × 100.** Resolved means valid
terminal purchased, expired, declined or cancelled outcomes; unresolved financial
obligations are excluded. Zero resolved offers displays **N/A**. Purchased history
is retained after native order cancellation.

**Offer-Linked Sales Value** is the currently confirmed, untaxed subtotal of the
exact unique priority product line, including native line pricing/discounts. It
excludes delivery/unrelated lines, cancelled orders and pending purchases. It is
not incremental revenue, collected cash, accounting revenue or profit. Refunds
and order-level adjustments are not allocated to a priority line automatically.

Original values are separated by company and currency. Company-currency conversion
uses the native order confirmation date and native rounding. Missing suitable
historical rates withhold that company's converted total and display a warning.
Never sum exported original currencies together. Financial reporting requires
both the dedicated group and native Sales access. Export only the necessary
columns with company/currency context; invitation secrets are not exportable.

## Multi-company operation and scope

Company record rules apply across operational records and reports. Select the
correct allowed companies before setup and reporting. Provider, warehouse and
website cannot be mixed across companies. Offer sessions are website-specific;
changing the website or customer invalidates authority.

Stock protection is **coordinated website-level logical allocation**. It does not
guarantee a physical warehouse reservation against unrelated POS, manual Sales
Orders, inventory adjustments or integrations. External operations can reduce
availability and require shortage review. There is no guaranteed revenue uplift,
automatic refund, universal provider support or inventory fabrication.

Configure merchant privacy notices and verified-customer retention/legal holds
according to your requirements. Automatic cleanup of temporary unverified proof
does not constitute a full legal retention/anonymization policy.

## Troubleshooting

| Question | Safe checks and action |
|---|---|
| No offer after receipt? | Confirm receipt is Done and stock is sellable in the configured warehouse. Check active policy, verified eligible waiters, quantity, existing native/logical commitments, readiness, scheduler identity/company scope and shortage exceptions. |
| Ordinary buyers see no stock? | Outstanding priority holds and shared-warehouse website commitments consume availability. Review them; do not bypass checkout validation. |
| Expired offer still holds stock? | A pending/authorized/uncertain payment or order may remain. Keep reconciliation enabled and establish the real outcome before release. |
| Invitation missing? | Review notification queue eligibility/failure/retry, sender/SMTP and offer validity. A retry can invalidate older links. Sent is not proof of inbox delivery. |
| Forwarded link fails? | Invitations are tied to verified identity and website. The intended customer must complete proof/sign in. |
| Conversion is N/A? | No valid resolved offers exist in the selected issuance cohort. |
| External sale used stock? | Logical website protection cannot lock unrelated stock operations. Review the shortage and native demand; replenish or reconcile safely. |
| Installation or upgrade fails? | Check exact Community version, dependencies, addon path, full server traceback and database backup. Reproduce in a disposable copy and contact support. |

## Safe deactivation, upgrade and removal

Back up before upgrades. Verify existing FIFO timestamps, offer expiry snapshots,
payment commitments, order links and reports in a copy. Development phase version
labels are not public release history; do not assume a downgrade is a migration.

To stop business, disable new registrations and policy allocation with the supplied
actions. Keep expiry, notification/payment and stock reconciliation available while
existing obligations drain. Verify provider outcomes for every uncertain transaction,
finish/cancel supported native orders safely, resolve exceptions, and export required
history under your retention policy. Disabling intake does not release obligations.

Do not uninstall with unresolved offers, payments or active checkout commitments.
The module uninstall hook rejects such removal across all companies. This is an
operational safeguard, not a defense against forced SQL/database administration.
After a verified drain and backup, use native Apps uninstall. Native Sales Orders,
payments and stock movements should remain; custom queue/history records are
removed. Reinstalling does not restore deleted custom history: restore a suitable
backup if required. Validate native shop operation after removal.

## Support and demonstration

[Request Demo](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Back-in-Stock%20Priority%20Offers)
· [Support](mailto:patelyash.gokul@gmail.com?subject=Support%20-%20Back-in-Stock%20Priority%20Offers)

Send version, company/website scope, relevant record references, exact error and
safe reproduction steps. Redact customer details and secrets. Do not email passwords,
purchase links, provider keys or an unredacted production database.
