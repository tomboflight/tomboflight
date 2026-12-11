# Recovery release: retired Stripe payment replay protection

## Scope
This narrowly scoped recovery change prevents previously retired checkout sessions and payment intents from re-entering automatic fulfillment after historical database cleanup. It does not change prices, subscription terms, tax, refunds, customer entitlements, or live Stripe settings. It retains the existing signed webhook, event claim, and unique checkout-order protections.

## Private deployment configuration
Set `STRIPE_RETIRED_PAYMENT_IDS_SHA256` in the private service environment to a comma-separated list of unique lower-case SHA-256 digests of exact retired Stripe Checkout Session and PaymentIntent IDs (UTF-8, without surrounding whitespace). Never put actual production IDs, digests, customer identifiers, or credentials in public source control. This list has no time-based expiry. An empty setting is valid for environments with no retired IDs; it is not a valid configuration for a production environment with known retired payments. Startup rejects malformed nonempty configuration. Production payment processing also fails closed for a nonempty payment identifier if the registry is missing or empty, without disabling normal authentication or API health.

Before enabling this release in production:
1. Reconcile the complete historical Stripe checkout/payment-intent inventory against retained authoritative orders; identify the exact retired transactions with owner authorization.
2. Generate the digests privately; verify that the retained paid checkout is not in the list and that both identifiers for each retired payment are present. Do not use email addresses or an indiscriminate date cutoff.
3. Record the private configuration in the service's recovery/change-management inventory. Do not delete these markers as ordinary event or account history.
4. Require all targeted regression tests and existing backend/CI security checks to pass; validate Stripe sandbox replay and normal checkout before production merge.
5. Configure the private environment and verify the deployed build actually uses it. Confirm healthy API, all retained identities/projects, and no changes to live payment settings or protected entitlements. Do not replay real live charges or fabricate processed-event receipts.

## Behavior
- A signed retired checkout fulfillment or payment-intent-success delivery is acknowledged without writing a replacement event, order, customer, or maintenance record.
- Authenticated checkout recording and order retrieval reject retired identifiers; manual fulfillment and the central project attachment boundary reject retired orders.
- A repair scan cannot recreate an authentication account from a historical order or reassign an explicit missing owner to a new account with the same email. Legacy email-only records may only resolve an existing eligible identity.
- A checkout insert race resolves the existing order with its original ownership check instead of provisioning twice. This complements, not replaces, the unique session index.
- New unrelated payments and retained orders remain eligible for normal validation; no financial refund/dispute event is suppressed by the fulfillment-only guard.

## Limitations / next contract work
This initial registry is configuration-backed and must be maintained. It is not an automatic retirement ledger for future account erasures. Any future authorized deletion of payment/order/event history must preserve non-expiring retirement markers before deleting those records. Integrate this requirement with the Continuity Kernel retention workflow in a subsequent reviewed change. Complete end-to-end payment lifecycle testing (including delayed payment methods, discounts, taxes, subscriptions, refunds/disputes and interrupted provisioning) separately during commerce modernization. Do not regard this patch as an end-to-end exactly-once fulfillment certification.

## Verification and rollback
Run the backend regression suite, including `test_checkout_replay_guard.py`, the existing order authority, webhook, and manual fulfillment tests. If the rollout fails, disable new checkout fulfillment using approved operational controls and investigate; do not simply erase the retirement registry or reintroduce the vulnerable version while accepting payments. Preserve the eight retained accounts and their assets. Never restore a production backup over live records without a separate validated recovery plan.
