# One checkout for a package and its maintenance

This branch is a sandbox pilot. The public payment links remain unchanged. The API rejects production environments and live Stripe keys even when the feature flag is set. The browser switch is local only.

## Purchase rules

- Show both billing options before sending a buyer to Stripe. Clear the consent checkbox whenever the selection changes. Record the selected terms, amounts, policy version, and acceptance time on the server.
- Collect the one-time package price immediately. In the same Stripe Checkout Session, start a subscription for the selected plan with 30 included days. Require card collection. The maintenance clock starts at Stripe's trial start and the first renewal is due 30 days later.
- Check that the card on the first successful invoice is the subscription's own default payment method and belongs to the same Stripe customer. Keep card details at Stripe. Leave the account-wide default and existing customers alone.
- The first invoice must have a positive paid amount. Limit sandbox promotions to package-only discounts that leave a positive balance. Verify tax, amount, identity, price, and every line before provisioning. An unverified order must stay retryable.
- Storage is a separate, explicitly purchased monthly or annual subscription. The first upgrade charge occurs at upgrade checkout. Issue a one-hour quote only for an eligible project with a verified package purchase inside its first 30 days or a current paid maintenance period. An unknown purchase date cannot create a fresh included period.
- A canceled storage subscription removes its extra allowance. Uploaded files remain intact. A payment failure during retries records past due. A delayed event must use the latest subscription state. Repeated payments for the same invoice must create at most one finance record.

## Isolated verification

1. Use a disposable test database, a Stripe sandbox, test-only webhook signing secret, and a separate HTTPS return URL and webhook receiver. Use no production records. Use the existing automatic provisioning mode in the test environment only.
2. Recreate active catalog product labels and unique USD prices in the sandbox. Enable the card-only payment method configuration and test automatic tax. Configure Billing Portal for canceling subscriptions and changing payment methods. Enable trial reminders and failed-payment notices.
3. Set GUIDED_CHECKOUT_ENABLED=true, MANUAL_FULFILLMENT_MODE=false and STRIPE_GUIDED_CARD_CONFIGURATION to the sandbox payment method configuration ID. Use a test Stripe secret key, a nonproduction environment and the sandbox app's portal return URL. On a local storefront set window.TOL_CONFIG.GUIDED_CHECKOUT_ENABLED to true before loading config.js.
4. Send signed checkout.session.completed, checkout.session.async_payment_succeeded, customer.subscription.created, customer.subscription.updated, customer.subscription.deleted, invoice.paid and invoice.payment_failed events to /webhooks/stripe in the test environment. Deliver events in multiple orders, including an invoice before the checkout and a replay after cancellation.
5. Run monthly and annual guest and returning-buyer checkouts. With a saved card A, pay using card B. Confirm the first invoice covers only the package plus applicable tax less approved discounts, card B is selected for that subscription, and a different subscription still uses card A. Reopen the same session before completing it and verify that retries create one order and one project.
6. Use a test-clock customer to move past the 30-day mark. Confirm a single correct renewal and no second package charge. Exercise a declined renewal, recovery, a card change, cancellation before the trial ends, and storage purchased separately. Compare Stripe invoices, the project entitlement, Billing, and the customer's actual upload limit after each event.
7. Check the failure path for missing proof of consent, a replaced customer, an additional line, a different card, and a paid session interrupted before binding. Reconcile unmatched paid subscriptions before enabling any further traffic. Never ask a customer to pay a second time for an unbound order.

## Release boundary

A live launch needs a separate reviewed change. Verify sandbox receipts, the hosted trial dates and method selection, customer notices, account and project ownership, refund handling, repeat purchases after cancellation, and portal controls. Restrict promotions to the intended items. Review all purchase entry points including static links, configure the production webhook subscriptions, and retain handlers for subscriptions already created during any rollback. A passing mock test cannot authorize a live charge.
