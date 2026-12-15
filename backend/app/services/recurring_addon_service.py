"""Route recurring add-ons by a verified order, even when the invoice has no tags."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from app.services import paid_addon_service as paid


@contextmanager
def serialized(db, key):
    """Serialize subscription updates across workers. Expired leases are recoverable."""
    now, token = datetime.now(UTC), uuid4().hex
    locks = db["billing_sync_leases"]
    try:
        locks.update_one(
            {"_id": key, "until": {"$lte": now}},
            {"$set": {"token": token, "until": now + timedelta(minutes=5)}},
            upsert=True,
        )
    except DuplicateKeyError as exc:
        raise ValueError("billing_sync_in_progress") from exc
    try:
        yield
    finally:
        locks.delete_one({"_id": key, "token": token})


def reconcile(event, sid, *, invoice=False, activate=False):
    """Return None only for a subscription with no add-on association."""
    from app.services import maintenance_subscription_service as maint, order_service as orders

    db = paid._db()
    query = {"stripe_subscription_id": sid, "item_type": "addon"}
    if not db["orders"].find_one(query):
        return None
    body = event["data"]["object"]
    with serialized(db, "subscription/" + sid):
        matched = list(db["orders"].find(query, limit=2))
        if len(matched) != 1 or maint._find_project_id_by_subscription_id(sid):
            raise ValueError("ambiguous_subscription")
        order = matched[0]
        if (not order.get("project_id") or not order.get("payment_verified_at")
                or not order.get("paid_addon_verified") or not order.get("stripe_session_id")
                or order.get("source") != "stripe_webhook"
                or order.get("status") not in paid.PAID_ORDER_STATUSES
                or orders._order_payment_retired(order)):
            raise ValueError("unverified_addon_order")
        user = db["users"].find_one({"_id": {"$in": paid._id_candidates(order.get("user_id"))}})
        project = paid._project(str(order["project_id"]))
        customer = (user or {}).get("stripe_customer_id")
        if (not customer or not orders._checkout_identity_eligible(user)
                or not paid._user_can_purchase_for_project(user, project)
                or maint._stripe_id(body.get("customer")) != customer):
            raise ValueError("addon_customer_mismatch")
        current = maint._retrieve_subscription(sid)
        items = current.get("items") or {}
        rows = items.get("data") or []
        meta = current.get("metadata") or {}
        if (current.get("id") != sid or maint._stripe_id(current.get("customer")) != customer
                or meta.get("item_type", "addon") != "addon"
                or meta.get("project_id", str(project["_id"])) != str(project["_id"])
                or meta.get("user_id", str(user["_id"])) != str(user["_id"])
                or len(rows) != 1 or items.get("has_more") or rows[0].get("quantity") != 1):
            raise ValueError("addon_subscription_mismatch")
        price = rows[0].get("price") or {}
        code = orders._payment_link_addon_code(
            {"mode": "subscription", "subscription": sid, "metadata": meta}, price
        )
        if (not code or code != order.get("addon_code") or price.get("currency") != "usd"
                or price.get("unit_amount") != order.get("catalog_amount_cents")
                or (order.get("stripe_recurring_price_id") and order["stripe_recurring_price_id"] != price.get("id"))):
            raise ValueError("addon_product_mismatch")
        # Old invoices are delivery notifications, never authority to reinstate access.
        status = current.get("status")
        if not status:
            raise ValueError("missing_subscription_status")
        if (invoice and body.get("id") and maint._stripe_id(current.get("latest_invoice")) == body["id"]
                and ((status == "active" and event["type"] == "invoice.paid" and body.get("status") == "paid")
                     or (status == "past_due" and event["type"] == "invoice.payment_failed"))):
            if body.get("currency") != "usd":
                raise ValueError("unexpected_invoice_currency")
            paid.sync_paid_addon_invoice_event(event)
        if activate and status == "active" and order.get("addon_entitlement_status") != "active":
            paid.activate_paid_addon_order(
                order=order, actor={"full_name": "Stripe Webhook"},
                reason="verified_storage_checkout", idempotency_key=f"storage:{sid}",
            )
        return paid.sync_paid_addon_subscription_event({
            "type": "customer.subscription.updated", "data": {"object": current}
        })
