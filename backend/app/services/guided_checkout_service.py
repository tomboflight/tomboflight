"""A single hosted Checkout for a new package + maintenance, or a storage upgrade.

This pilot only accepts Stripe test keys. No browser-provided Customer, Price,
PaymentMethod, tax, discount, return URL or trial duration enters a Stripe call.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlparse
from uuid import uuid4

import stripe
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.core.package_catalog import get_addon, get_addon_catalog, get_package_catalog
from app.database import get_database
from app.services import maintenance_checkout_service as mc
from app.services import paid_addon_service as paid
from app.services.project_entitlement_service import maintenance_scheduled_start_at

VERSION = "card-v1"
INTERVALS = {"monthly": "month", "yearly": "year"}
STORAGE = frozenset(
    code for code, addon in get_addon_catalog().items()
    if addon.get("entitlement_code") == "extra_storage"
    and addon.get("billing_type") in INTERVALS and addon.get("status") == "active"
)


def enabled() -> bool:
    return bool(
        settings.guided_checkout_enabled
        and not settings.is_production_environment
        and str(settings.stripe_secret_key).startswith(("sk_test_", "rk_test_"))
        and str(settings.stripe_guided_card_configuration).startswith("pmc_")
    )


def _require_pilot():
    if not enabled():
        raise mc.MaintenanceCheckoutError("pilot_unavailable", "Checkout pilot is unavailable.", 404)
    mc._require_stripe()


def _check(ok, message="Checkout details could not be verified. Refresh and try again."):
    if not ok:
        raise mc.MaintenanceCheckoutError("checkout_mismatch", message)


def quote(code: str, plan: str) -> dict:
    _check(plan in INTERVALS)
    package = get_package_catalog().get(code)
    if package:
        due = package["base_price_usd"]
        recurring = package["maintenance_annual_usd" if plan == "yearly" else "maintenance_monthly_usd"]
        name = package["display_name"]
    else:
        addon = get_addon(code) or {}
        _check(code in STORAGE and addon.get("billing_type") == plan)
        recurring = due = addon["price_usd"]
        name = addon["display_name"]
    _check(recurring > 0 and due > 0)
    return {"code": code, "name": name, "plan": plan, "due_cents": round(due * 100),
            "renewal_cents": round(recurring * 100), "included_days": 30 if package else 0,
            "version": VERSION, "kind": "package" if package else "addon"}


def _price_id(q: dict) -> str:
    from app.services.order_service import _payment_link_addon_code

    base = q["kind"] == "package"
    items = stripe.Price.list(
        currency="usd", active=True, limit=100, type="one_time" if base else "recurring", expand=["data.product"]
    )
    matches = []
    for price in mc._iter_items(items):
        product = price.get("product") or {}
        tags = product.get("metadata") or {}
        if not (price.get("active") and product.get("active") and price.get("id")
                and price.get("currency") == "usd" and price.get("unit_amount") == q["due_cents"]
                and price.get("billing_scheme") == "per_unit" and not price.get("transform_quantity")
                and not price.get("custom_unit_amount")):
            continue
        if base:
            if (tags.get("item_type") != "package" or tags.get("package_code") != q["code"]
                    or price.get("type") != "one_time" or price.get("recurring")):
                continue
        else:
            try:
                # Check the same expanded product and recurring terms as fulfillment.
                found = _payment_link_addon_code({"mode": "subscription", "subscription": "sub_preview"}, price)
            except ValueError:
                continue
            if found != q["code"]:
                continue
        matches.append(price["id"])
    _check(len(matches) == 1, "A unique catalog price could not be verified.")
    return matches[0]


def eligible_for_storage(user, project_id, code, now):
    """Accept only an authoritative purchase clock or a current paid period."""
    from app.services import order_service as orders

    project = paid.validate_paid_addon_purchase_target(user=user, project_id=project_id, addon_code=code)
    ent = paid._entitlement(project["_id"])
    package = ent.get("package_code")
    _check(package and package == (project.get("package_code") or project.get("package_slug"))
           and ent.get("status", "active") == "active",
           "Choose an active project before adding storage.")
    _check(not STORAGE.intersection(ent.get("active_addons") or []),
           "This project already has extra storage. Manage it in Billing.")
    purchase = paid._db()["orders"].find_one({
        "project_id": {"$in": paid._id_candidates(project["_id"])}, "item_type": "package",
        "stripe_session_id": project.get("stripe_session_id"),
        "package_code": package, "source": {"$in": ["stripe_verified", "stripe_webhook"]},
        "status": {"$in": list(paid.PAID_ORDER_STATUSES)},
    }, sort=[("purchased_at", -1)])
    start = mc._datetime((purchase or {}).get("purchased_at"))
    if (start and purchase.get("stripe_session_id") and not orders._order_payment_retired(purchase)
            and start <= now < maintenance_scheduled_start_at(start)):
        return True

    end = mc._datetime(ent.get("maintenance_current_period_end"))
    sid = ent.get("maintenance_stripe_subscription_id")
    _check(ent.get("maintenance_status") == "active" and sid and end and now < end
           and ent.get("maintenance_stripe_customer_id"),
           "Current maintenance or a verified purchase within 30 days is required for new storage.")
    sub = mc._stripe_call(stripe.Subscription.retrieve, sid, expand=["items.data.price.product"])
    items = sub.get("items") or {}
    lines = items.get("data") or []
    _check(sub.get("id") == sid and sub.get("status") == "active"
           and mc._stripe_id(sub.get("customer")) == ent["maintenance_stripe_customer_id"]
           and not items.get("has_more") and len(lines) == 1 and lines[0].get("quantity") == 1
           and mc.maintenance_price_matches(lines[0]["price"], package,
                                            INTERVALS.get(ent.get("maintenance_plan")), require_active=False))
    return True


def _metadata(a):
    q = a["quote"]
    return {k: v for k, v in {
        "checkout_version": VERSION, "checkout_attempt": a["attempt"], "item_type": q["kind"],
        "package_code" if q["kind"] == "package" else "addon_code": q["code"],
        "billing_interval": q["plan"], "user_id": a["user_id"], "project_id": a["project_id"],
    }.items() if v}


def _params(a):
    q, meta, origin = a["quote"], _metadata(a), a["origin"]
    base = q["kind"] == "package"
    lines = [{"price": a["initial_price"], "quantity": 1}]
    subscription = {"metadata": {**meta, "item_type": "maintenance" if base else "addon"}}
    if base:
        lines.append({"price": a["recurring_price"], "quantity": 1})
        subscription.update(trial_period_days=30, trial_settings={"end_behavior": {"missing_payment_method": "cancel"}})
    when = "after the included 30 days" if base else "starting today"
    label = "maintenance" if base else "storage"
    terms = (f"Use the card you choose here for {label} at "
             f"${q['renewal_cents']/100:.2f} per {INTERVALS[q['plan']]} plus applicable tax "
             f"{when}. Renews automatically until canceled. Manage your plan in Billing.")
    customer = ({"customer": a["customer"], "customer_update": {"address": "auto"}}
                if a["customer"] else {"customer_email": a["email"]})
    return {
        "mode": "subscription", "payment_method_collection": "always",
        "payment_method_configuration": a["configuration"], "line_items": lines,
        "subscription_data": subscription, "metadata": meta, **customer,
        "automatic_tax": {"enabled": True}, "billing_address_collection": "required",
        "allow_promotion_codes": base, "custom_text": {"submit": {"message": terms}},
        "expires_at": a["expires"], "idempotency_key": f"tol-guided-{a['attempt']}",
        "success_url": (f"{origin}/thank-you.html?session_id={{CHECKOUT_SESSION_ID}}"
                        f"&type={q['kind']}&package={q['code']}"),
        "cancel_url": f"{origin}/pricing.html",
    }


def create_checkout(request, user):
    _require_pilot()
    q = quote(request.code, request.plan)
    _check(request.accepted is True and request.version == VERSION
           and (request.due_cents, request.renewal_cents) == (q["due_cents"], q["renewal_cents"]),
           "The quote changed. Review the updated terms before continuing.")
    now, db = mc._utcnow(), get_database()
    uid = str((user or {}).get("_id") or (user or {}).get("id") or "")
    email = str((user or {}).get("email") or request.email or "").strip().lower()
    _check(email, "Enter the email you will use for your account.")
    _check(not request.email or str(request.email).strip().lower() == email,
           "The signed-in account changed. Refresh and review your email.")
    if not uid:
        from app.services.order_service import _get_user_by_email
        _check(not _get_user_by_email(email), "Sign in to continue with this email.")
    customer = str((user or {}).get("stripe_customer_id") or "")
    if customer:
        owner = mc._stripe_call(stripe.Customer.retrieve, customer)
        _check(owner.get("id") == customer and not owner.get("deleted")
               and (owner.get("metadata") or {}).get("user_id", uid) == uid
               and str(owner.get("email") or "").strip().lower() == email)
    pid = request.project_id or ""
    if q["kind"] == "addon":
        _check(uid and pid and customer, "Sign in and select your project in Billing first.")
        eligible_for_storage(user, pid, request.code, now)
        scope = "storage/" + pid
    else:
        _check(not pid)
        _check(not settings.manual_fulfillment_mode,
               "This pilot requires automatic package provisioning in the sandbox.")
        scope = "package/" + email
        if customer:
            subs = stripe.Subscription.list(customer=customer, status="all", limit=100)
            _check(all(s.get("status") in {"canceled", "incomplete_expired"}
                       or (s.get("metadata") or {}).get("item_type") == "addon"
                       for s in mc._iter_items(subs)), "Manage your existing plan in Billing.")
    # Eligibility is determined when quoting. Honor the quote until Stripe expires it.
    end = now + timedelta(hours=1)
    key = sha256(scope.encode()).hexdigest()
    attempts = db["guided_checkout_attempts"]
    a = attempts.find_one({"_id": key})
    if (a and a["quote"] != q and a["request_id"] == str(request.request_id)
            and a["user_id"] == uid and a["email"] == email and a["customer"] == customer
            and a.get("session_id") and not a.get("verified_at") and a["expires"] > int(now.timestamp())):
        # A buyer can return from Stripe and choose a different plan. Invalidate
        # only their own still-open session, never an already-paid subscription.
        previous = mc._stripe_call(stripe.checkout.Session.retrieve, a["session_id"])
        _check(previous.get("id") == a["session_id"] and previous.get("livemode") is False
               and previous.get("metadata") == _metadata(a) and previous.get("status") == "open"
               and previous.get("payment_status") == "unpaid")
        expired = mc._stripe_call(stripe.checkout.Session.expire, a["session_id"])
        _check(expired.get("status") == "expired" and expired.get("id") == a["session_id"])
        attempts.delete_one({"_id": key, "attempt": a["attempt"], "session_id": a["session_id"]})
        a = None
    if a and a["expires"] <= int(now.timestamp()):
        # Never guess the outcome of a lost Stripe response or replace a completed checkout.
        _check(a.get("session_id") and mc._stripe_call(
            stripe.checkout.Session.retrieve, a["session_id"]).get("status") == "expired",
            "This checkout is being verified. Check Billing before paying again.")
        attempts.delete_one({"_id": key, "attempt": a["attempt"], "session_id": a["session_id"]})
        a = None
    if not a:
        initial = _price_id(q)
        recurring = (mc._resolve_price_id(q["code"], INTERVALS[q["plan"]])
                     if q["kind"] == "package" else initial)
        a = {"_id": key, "attempt": uuid4().hex, "request_id": str(request.request_id),
             "quote": q, "accepted_at": now, "expires": int(end.timestamp()), "user_id": uid,
             "project_id": pid, "email": email, "customer": customer, "origin": mc._public_app_base(),
             "configuration": settings.stripe_guided_card_configuration,
             "initial_price": initial, "recurring_price": recurring}
        try:
            attempts.insert_one(a)
        except DuplicateKeyError:
            a = attempts.find_one({"_id": key})
    _check(a and a["user_id"] == uid and a["customer"] == customer and a["email"] == email
           and a["quote"] == q and a["request_id"] == str(request.request_id),
           "Another checkout is open. Return to it before starting a new one.")
    session = (mc._stripe_call(stripe.checkout.Session.retrieve, a["session_id"]) if a.get("session_id")
               else mc._stripe_call(stripe.checkout.Session.create, **_params(a)))
    _check(session.get("livemode") is False and session.get("mode") == "subscription"
           and session.get("status") == "open" and session.get("expires_at") == a["expires"]
           and session.get("payment_method_types") == ["card"]
           and session.get("payment_method_collection") == "always"
           and session.get("id", "").startswith("cs_test_")
           and session.get("metadata") == _metadata(a)
           and (not customer or mc._stripe_id(session.get("customer")) == customer)
           and urlparse(session.get("url") or "").scheme == "https"
           and urlparse(session["url"]).netloc == "checkout.stripe.com")
    result = attempts.update_one({"_id": key, "attempt": a["attempt"],
                                  "session_id": {"$in": [None, session["id"]]}},
                                 {"$set": {"session_id": session["id"]}})
    _check(result.matched_count == 1)
    return {"checkout_url": session["url"]}


def _validated_payment(session, customer, sid):
    """Require the actual paid invoice and charge instrument, never an account default."""
    from app.core.checkout_replay_policy import require_checkout_not_retired

    invoice_id = mc._stripe_id(session.get("invoice"))
    _check(invoice_id.startswith("in_"))
    invoice = mc._stripe_call(stripe.Invoice.retrieve, invoice_id, expand=["payments.data.payment.payment_intent"])
    link = ((invoice.get("parent") or {}).get("subscription_details") or {}).get("subscription")
    payments = invoice.get("payments") or {}
    rows = payments.get("data") or []
    _check(invoice.get("livemode") is False and invoice.get("id") == invoice_id and invoice.get("status") == "paid"
           and invoice.get("billing_reason") == "subscription_create"
           and mc._stripe_id(invoice.get("subscription") or link) == sid
           and mc._stripe_id(invoice.get("customer")) == customer and invoice.get("currency") == "usd"
           and invoice.get("amount_paid") == session["amount_total"] > 0
           and not payments.get("has_more") and len(rows) == 1 and rows[0].get("status") == "paid")
    intent = (rows[0].get("payment") or {}).get("payment_intent")
    _check(isinstance(intent, dict) and intent.get("id", "").startswith("pi_"))
    require_checkout_not_retired(intent["id"])
    _check(intent.get("livemode") is False and intent.get("status") == "succeeded" and mc._stripe_id(intent.get("customer")) == customer
           and intent.get("amount_received") == session["amount_total"] and intent.get("currency") == "usd")
    card = mc._stripe_id(intent.get("payment_method"))
    _check(card.startswith("pm_"))
    return intent["id"], card


def verify_checkout(session):
    """Validate a server-retrieved two-line purchase before using the one-item order verifier."""
    _require_pilot()
    metadata = session.get("metadata") or {}
    attempt = metadata.get("checkout_attempt")
    _check(attempt and session.get("livemode") is False and session.get("id", "").startswith("cs_test_"))
    db = get_database()
    a = db["guided_checkout_attempts"].find_one({"attempt": attempt, "session_id": session["id"]})
    _check(a and a.get("accepted_at") and _metadata(a) == metadata)
    q = a["quote"]
    base = q["kind"] == "package"
    customer, sid = mc._stripe_id(session.get("customer")), mc._stripe_id(session.get("subscription"))
    email = (session.get("customer_details") or {}).get("email") or session.get("customer_email") or ""
    _check(q == quote(q["code"], q["plan"]) and customer.startswith("cus_") and sid.startswith("sub_")
           and session.get("mode") == "subscription" and session.get("status") == "complete"
           and session.get("payment_method_types") == ["card"] and session.get("payment_method_collection") == "always"
           and session.get("payment_status") == "paid" and session.get("currency") == "usd"
           and email.strip().lower() == a["email"] and (not a["customer"] or customer == a["customer"]))
    cart = session.get("line_items") or {}
    lines = cart.get("data") or []
    _check(not cart.get("has_more") and len(lines) == (2 if base else 1)
           and all(type(line.get("quantity")) is int and line["quantity"] == 1 for line in lines))
    by_price = {mc._stripe_id(line.get("price")): line for line in lines}
    _check(set(by_price) == {a["initial_price"], a["recurring_price"]} and len(by_price) == len(lines))
    initial = by_price[a["initial_price"]]
    if base:
        recurring = by_price[a["recurring_price"]]
        tags = initial["price"]["product"].get("metadata") or {}
        _check(tags.get("package_code") == q["code"] and tags.get("item_type") == "package"
               and recurring.get("amount_total") == 0
               and not any(recurring.get(field) for field in ("amount_discount", "amount_tax", "amount_subtotal"))
               and mc.maintenance_price_matches(recurring["price"], q["code"], INTERVALS[q["plan"]]))
    sub = mc._stripe_call(stripe.Subscription.retrieve, sid, expand=["items.data.price.product", "default_payment_method"])
    items = sub.get("items") or {}
    rows = items.get("data") or []
    _check(sub.get("id") == sid and sub.get("livemode") is False
           and sub.get("collection_method") == "charge_automatically"
           and mc._stripe_id(sub.get("customer")) == customer
           and not items.get("has_more") and len(rows) == 1 and rows[0].get("quantity") == 1
           and mc._stripe_id(rows[0].get("price")) == a["recurring_price"]
           and sub.get("metadata") == _params(a)["subscription_data"]["metadata"])
    if base:
        _check(isinstance(sub.get("trial_start"), int) and sub["trial_end"] - sub["trial_start"] == 30 * 86400)
    intent_id, card = _validated_payment(session, customer, sid)
    method = sub.get("default_payment_method") or {}
    if not a.get("verified_at"):
        _check(isinstance(method, dict) and method.get("type") == "card" and method.get("id") == card
               and mc._stripe_id(method.get("customer")) == customer)
    else:
        # Later card changes in Billing must not break a duplicate delivery.
        _check(a.get("subscription_id") == sid and a.get("buyer") == customer and a.get("intent_id") == intent_id)
    purchased = sub["trial_start"] if base else sub["created"]
    _check(int(mc._datetime(a["accepted_at"]).timestamp()) - 60 <= purchased <= a["expires"])
    verified = {**session, "created": purchased, "payment_intent": intent_id, "customer": customer,
                "subscription": sid, "line_items": {"data": [initial], "has_more": False},
                "mode": "payment" if base else "subscription"}
    from app.services.order_service import _extract_verified_catalog_purchase_from_session
    purchase = _extract_verified_catalog_purchase_from_session(verified)
    _check(purchase["item_type"] == q["kind"] and purchase["package_code"] == q["code"])
    if not a.get("verified_at"):
        result = db["guided_checkout_attempts"].update_one(
            {"_id": a["_id"], "attempt": attempt, "session_id": session["id"]},
            {"$set": {"verified_at": mc._utcnow(), "buyer": customer, "subscription_id": sid,
                      "intent_id": intent_id, "purchased_at": datetime.fromtimestamp(purchased, UTC)}},
        )
        _check(result.matched_count == 1)
    return verified


def complete_checkout(payload, result):
    """Bind a paid project once. Retry if payment storage won but binding failed."""
    from app.services import maintenance_subscription_service as maintenance, order_service as orders
    from app.services.recurring_addon_service import reconcile, serialized

    _require_pilot()
    meta = payload.get("metadata") or {}
    session_id = payload["id"]
    _check(payload.get("livemode") is False and result.get("order_id") and not result.get("error"))
    db = get_database()
    with serialized(db, "checkout/" + session_id):
        attempt = db["guided_checkout_attempts"].find_one(
            {"attempt": meta.get("checkout_attempt"), "session_id": session_id}
        )
        _check(attempt and attempt.get("verified_at") and meta == _metadata(attempt))
        q, sid, buyer = attempt["quote"], attempt["subscription_id"], attempt["buyer"]
        order = db["orders"].find_one({"stripe_session_id": session_id})
        _check(order and str(order["_id"]) == result["order_id"] and order.get("project_id")
               and order.get("source") == "stripe_webhook" and order.get("status") in paid.PAID_ORDER_STATUSES
               and order.get("stripe_subscription_id") == sid and not orders._order_payment_retired(order)
               and order.get("stripe_payment_intent_id") == attempt["intent_id"]
               and order.get("item_type") == q["kind"] and order.get("email") == attempt["email"]
               and order.get("catalog_amount_cents") == q["due_cents"]
               and order.get("addon_code" if q["kind"] == "addon" else "package_code") == q["code"]
               and mc._stripe_id(payload.get("subscription")) == sid
               and mc._stripe_id(payload.get("customer")) == buyer)
        pid, uid = str(order["project_id"]), str(order["user_id"])
        _check((not attempt["user_id"] or attempt["user_id"] == uid)
               and (not attempt["project_id"] or attempt["project_id"] == pid))
        user = db["users"].find_one({"_id": {"$in": paid._id_candidates(uid)}})
        project = paid._project(pid)
        _check(user and orders._checkout_identity_eligible(user)
               and user.get("stripe_customer_id") == buyer and paid._user_can_purchase_for_project(user, project))
        if attempt.get("bound_at"):
            _check(attempt["order_id"] == result["order_id"] and attempt["bound_project"] == pid)
            return {"updated": True, "project_id": pid, "subscription_id": sid}
        if q["kind"] == "package":
            ent = paid._entitlement(pid)
            _check(ent.get("package_code") == q["code"] and str(ent["user_id"]) == uid
                   and project.get("stripe_session_id") == session_id
                   and mc._datetime(ent.get("purchased_at")) == mc._datetime(attempt["purchased_at"])
                   and ent.get("maintenance_stripe_subscription_id") in {None, "", sid})
            authorization = {
                "session_id": session_id, "user_id": uid, "project_id": pid,
                "customer_id": buyer, "package_code": q["code"], "price_id": attempt["recurring_price"],
                "billing_interval": q["plan"], "checkout_attempt": attempt["attempt"],
            }
            if not ent.get("maintenance_checkout"):
                binding = db["project_entitlements"].update_one(
                    {"_id": ent["_id"], "maintenance_checkout": None, "maintenance_stripe_subscription_id": None,
                     "maintenance_sync_revision": ent.get("maintenance_sync_revision")},
                    {"$set": {"maintenance_checkout": authorization}},
                )
                _check(binding.matched_count == 1)
            else:
                _check(ent["maintenance_checkout"] == authorization)
            context = {**payload, "metadata": {**meta, "item_type": "maintenance", "project_id": pid, "user_id": uid}}
            state = maintenance.sync_maintenance_checkout_event({"data": {"object": context}})
        else:
            _check(q["code"] in STORAGE)
            state = reconcile({"type": "checkout.session.completed", "data": {"object": payload}}, sid, activate=True)
        _check(state and state.get("updated") and state.get("subscription_id") == sid)
        saved = db["guided_checkout_attempts"].update_one(
            {"_id": attempt["_id"], "attempt": attempt["attempt"], "session_id": session_id},
            {"$set": {"bound_at": mc._utcnow(), "order_id": result["order_id"], "bound_project": pid}},
        )
        _check(saved.matched_count == 1)
        return state
