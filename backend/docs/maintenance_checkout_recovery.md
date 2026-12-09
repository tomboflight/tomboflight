# Maintenance checkout recovery

## Why the checkout entry point changed

Shared recurring Payment Links could collect a payment without a verified project association or create a Stripe customer different from the application's stored customer. New maintenance starts now enter authenticated Billing and call `POST /billing/projects/{project_id}/maintenance-checkout` with only `billing_interval` (`monthly` or `yearly`).

The server resolves the authenticated user, project, active paid entitlement, original purchase date, existing Stripe customer, and exactly one matching active recurring catalog price. It does not create replacement customers or prices when records are missing or ambiguous. Existing subscriptions are handled through the billing portal or support.

The project entitlement holds a checkout attempt with a stable idempotency key and the resulting Stripe session ID. A completed Checkout event may establish a new maintenance binding only for that authorized session. Subsequent subscription and invoice events use the stored binding and current Stripe subscription state. Client metadata cannot move the subscription to another project.

## Billing behavior

- The existing maintenance start policy remains purchase date plus 30 days.
- Future starts use that exact trial end. Within 49 hours of a future start, new checkout is temporarily unavailable because Stripe's trial timing requirement must still hold when the one-hour Checkout session completes. The buyer gets return-date/support guidance instead of an early charge.
- Checkout collects a card and billing address, enables automatic tax, and uses the existing customer. Account tax configuration and actual price/product data must be verified in Stripe before release.
- Card payments are explicit because the existing dispatcher does not implement asynchronous payment-success fulfillment.
- A pending attempt is reused. An expired session can be replaced only after Stripe confirms its expiration. Uncertain attempts require review rather than another possible charge.

## Required rollout sequence

This source change is not sufficient to cut over live billing on its own.

1. Restore and verify the authoritative application database. Preserve a recoverable backup before reconciling records.
2. Inventory existing maintenance subscriptions, paid checkouts, and in-flight shared Payment Link sessions. Match each to its correct customer and project through verified records. Resolve missing bindings before enabling the new-session requirement.
3. Verify each sold package has one unambiguous active recurring USD price for each supported interval, with product metadata or naming matching the server catalog. Correct duplicate/ambiguous prices deliberately; the application must not pick one arbitrarily.
4. Verify paid users have their correct canonical Stripe customer IDs. Do not replace or merge customer identities merely because an email matches.
5. Retire the legacy recurring Payment Links in Stripe in coordination with the cutover. Removing links from HTML does not disable URLs already present in email or bookmarks. Resolve outstanding legacy sessions before deploying the stricter association checks.
6. Rehearse monthly and yearly test-mode Checkout, trial timing, tax, duplicate events, cancellation, recovery, and concurrent webhook delivery. Verify the actual order/entitlement records and customer-visible Billing state.
7. Deploy only after these checks and the repository gates pass. Monitor webhook failures and unresolved paid events after rollout.

## Verification boundaries

The automated tests use mocked Stripe calls and test database storage. They check authorization, price validation, customer identity, timing, idempotency, session binding, event ordering, and frontend routing. They do not establish live Stripe configuration, payment settlement, or production database recovery.

If rollout must be reversed, preserve established subscription/customer/project bindings and checkout attempts. Reverting frontend code alone does not retire a Stripe subscription or safely reopen a shared Payment Link. Reconcile affected records and pending events before changing the entry path again.
