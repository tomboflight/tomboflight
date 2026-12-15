"""Synthetic Checkout, subscription and invoice responses. No network or real cards."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import stripe
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.routes import billing, stripe_webhooks as webhooks
from app.services import (
    guided_checkout_service as guided, maintenance_checkout_service as mc,
    maintenance_subscription_service as maintenance, order_service as orders,
    paid_addon_service as paid, project_service as projects, project_entitlement_service as entitlements,
)
from test_linking_tree_vault import FakeCollection
from test_stripe_webhooks import FakeStripeEventsCollection


class Collection(FakeCollection):
    def find_one(self, query, projection=None, sort=None):
        return super().find_one(query)

    def find(self, query=None, projection=None, limit=100):
        return super().find(query, projection)[:limit]

    def update_one(self, query, update, upsert=False):
        if upsert:
            if self.find_one({"_id": query["_id"]}):
                raise DuplicateKeyError("lease held")
            return self.insert_one({"_id": query["_id"], **update["$set"]})
        result = super().update_one(query, update)
        return SimpleNamespace(matched_count=result.modified_count)

    delete_one = FakeCollection.delete_many


class Database(dict):
    def __missing__(self, name):
        self[name] = Collection()
        return self[name]

    def __getattr__(self, name):
        return self[name]

    def get_collection(self, name):
        return self[name]


@pytest.fixture
def sandbox(monkeypatch):
    db = Database(stripe_events=FakeStripeEventsCollection())
    for module in (billing.guided, maintenance, orders, projects, entitlements, paid, webhooks):
        monkeypatch.setattr(module, "get_database", lambda: db)
    for key, value in dict(
        guided_checkout_enabled=True, stripe_guided_card_configuration="pmc_test_card",
        environment="test", stripe_secret_key="sk_test_synthetic", manual_fulfillment_mode=False,
    ).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(stripe, "api_key", None)
    monkeypatch.setattr(mc, "_public_app_base", lambda: "https://shop.example.com")
    monkeypatch.setattr(orders, "_find_matching_approved_project", lambda **kw: None)
    monkeypatch.setattr(orders, "_trigger_package_provisioning", Mock())
    monkeypatch.setattr(orders, "store_stripe_customer_reference", Mock())
    monkeypatch.setattr(projects, "ensure_project_owner_membership", Mock())
    monkeypatch.setattr(paid, "write_audit_log", Mock())
    user = {"_id": ObjectId(), "email": "buyer@example.com", "status": "active", "stripe_customer_id": "cus_buyer"}
    db["users"].insert_one(user)
    monkeypatch.setattr(stripe.Customer, "retrieve", lambda cid: {"id": cid, "email": user["email"]})
    monkeypatch.setattr(stripe.Subscription, "list", lambda **kw: {"data": []})
    monkeypatch.setattr(stripe.Customer, "modify", Mock(side_effect=AssertionError("changed account default")))
    app = FastAPI()
    app.include_router(billing.router)
    client = TestClient(app)
    monkeypatch.setattr(billing, "get_current_user", lambda *args: user)
    client.headers["authorization"] = "Bearer test"
    return SimpleNamespace(db=db, user=user, client=client, patch=monkeypatch.setattr)


def checkout(s, code="legacy_snapshot", plan="monthly", *, guest=False):
    options = s.client.get("/billing/guided-checkout/" + code).json()["options"]
    q = next(item for item in options if item["plan"] == plan)
    base = q["kind"] == "package"
    now = int(mc._utcnow().timestamp())
    interval = guided.INTERVALS[plan]
    pid = None
    if guest:
        s.client.headers.pop("authorization")
        s.db["users"].documents.clear()
        s.patch(orders, "create_pending_checkout_user", lambda *a, **kw: (
            s.db["users"].insert_one(s.user) and s.user
        ))
    if not base:
        project = projects.create_project_from_paid_order(
            user=s.user, package_code="family_estate_concierge", package_name="Concierge",
            stripe_session_id="cs_test_original", purchased_at=datetime.now(UTC) - timedelta(days=2),
        )
        pid = str(project["_id"])
        s.db["orders"].insert_one({
            "project_id": project["_id"], "source": "stripe_webhook", "item_type": "package",
            "package_code": project["package_code"], "status": "paid", "stripe_session_id": "cs_test_original",
            "purchased_at": datetime.now(UTC) - timedelta(days=2),
        })
    args = {key: q[key] for key in ("code", "plan", "due_cents", "renewal_cents", "version")}
    args.update(accepted=True, email=s.user["email"], project_id=pid, request_id=str(uuid4()))
    def price(recurring):
        kind = "maintenance" if recurring else "package"
        tags = {"package_code": code, "item_type": kind}
        name = q["name"]
        if not base:
            tags = {"product_family": "add_on", "addon_code": code.rsplit("_", 1)[0], "billing_type": "recurring"}
            name = "Add-On — " + name.rsplit(" ", 1)[0]
        return {
            "id": "price_" + kind, "currency": "usd", "active": True,
            "product": {"id": "prod_" + kind, "metadata": tags, "name": name, "active": True},
            "unit_amount": q["renewal_cents" if recurring else "due_cents"],
            "type": "recurring" if recurring else "one_time", "billing_scheme": "per_unit",
            "recurring": {"interval": interval, "interval_count": 1, "usage_type": "licensed"} if recurring else None,
        }
    first, rate = price(not base), price(True)
    s.patch(stripe.Price, "list", lambda **kw: {"data": [price(kw["type"] == "recurring")]})
    def hosted(**params):
        return {"id": "cs_test_pilot", "url": "https://checkout.stripe.com/c/pay/cs_test_pilot",
                "metadata": params["metadata"], "payment_method_types": ["card"], "payment_method_collection": "always",
                "mode": "subscription", "livemode": False, "status": "open",
                "customer": params.get("customer"), "expires_at": params["expires_at"]}
    create = Mock(side_effect=hosted)
    s.patch(stripe.checkout.Session, "create", create)
    response = s.client.post("/billing/guided-checkout", json=args)
    assert response.status_code == 200, response.text
    params = create.call_args.kwargs
    assert params["payment_method_collection"] == "always"
    assert params["payment_method_configuration"] == "pmc_test_card"
    assert params["automatic_tax"] == {"enabled": True}
    assert ("customer_email" in params) == guest
    assert len(params["line_items"]) == (2 if base else 1)
    assert params["subscription_data"].get("trial_period_days", 0) == q["included_days"]
    s.patch(stripe.checkout.Session, "retrieve", lambda *a, **kw: hosted(**params))
    assert s.client.post("/billing/guided-checkout", json=args).json() == response.json()
    assert create.call_count == 1
    assert s.client.post("/billing/guided-checkout", json={**args, "request_id": str(uuid4())}).status_code == 409
    cents = q["due_cents"]
    line = {"price": first, "quantity": 1, "amount_subtotal": cents, "amount_discount": 0,
            "amount_tax": 50, "amount_total": cents + 50}
    lines = [{"price": rate, "quantity": 1, "amount_total": 0}, line] if base else [line]
    sess = {**hosted(**params), "object": "checkout.session", "status": "complete", "payment_status": "paid",
            "customer": "cus_buyer", "customer_details": {"email": s.user["email"]}, "currency": "usd",
            "invoice": "in_first", "subscription": "sub_choice", "amount_subtotal": cents, "amount_total": cents + 50,
            "total_details": {"amount_discount": 0, "amount_shipping": 0, "amount_tax": 50},
            "line_items": {"data": lines, "has_more": False}}
    sub = {"id": "sub_choice", "customer": "cus_buyer", "livemode": False, "created": now,
           "collection_method": "charge_automatically", "metadata": params["subscription_data"]["metadata"],
           "default_payment_method": {"type": "card", "id": "pm_selected", "customer": "cus_buyer"},
           "items": {"data": [{"quantity": 1, "price": rate, "current_period_end": now + 30 * 86400}]},
           "status": "trialing" if base else "active"}
    if base:
        sub.update(trial_start=now, trial_end=now + 30 * 86400)
    intent = {"id": "pi_example", "status": "succeeded", "currency": "usd", "amount_received": cents + 50,
              "customer": "cus_buyer", "payment_method": "pm_selected", "livemode": False}
    invoice = {"id": "in_first", "status": "paid", "customer": "cus_buyer", "currency": "usd",
               "billing_reason": "subscription_create", "amount_paid": cents + 50, "livemode": False,
               "parent": {"subscription_details": {"subscription": "sub_choice"}},
               "payments": {"data": [{"status": "paid", "payment": {"payment_intent": intent}}]}}
    s.patch(stripe.checkout.Session, "retrieve", lambda *a, **kw: stripe.checkout.Session.construct_from(sess, None))
    s.patch(stripe.Invoice, "retrieve", lambda *a, **kw: deepcopy(invoice))
    s.patch(stripe.Subscription, "retrieve", lambda *a, **kw: deepcopy(sub))
    s.subscription, s.invoice, s.intent, s.session = sub, invoice, intent, sess
    return s


def deliver(s):
    payload = {k: v for k, v in s.session.items() if k != "line_items"}
    return webhooks._process_verified_event({
        "id": "evt_" + uuid4().hex, "type": "checkout.session.completed", "data": {"object": payload},
    })


@pytest.mark.parametrize("plan", ["monthly", "yearly"])
@pytest.mark.parametrize("code", list(guided.get_package_catalog()))
def test_automatic_checkout(sandbox, code, plan):
    s = checkout(sandbox, code, plan, guest=plan == "yearly")
    deliver(s)
    ent = s.db["project_entitlements"].documents[0]
    assert ent["maintenance_status"] == "scheduled"
    assert ent["maintenance_plan"] == plan
    assert ent["maintenance_stripe_subscription_id"] == "sub_choice"
    assert ent["maintenance_scheduled_start_at"] == ent["purchased_at"] + timedelta(days=30)
    assert "pm_selected" not in str(s.db["guided_checkout_attempts"].documents)
    s.subscription["default_payment_method"]["id"] = "pm_changed_later"
    deliver(s)
    assert len(s.db["orders"].documents) == len(s.db["projects"].documents) == 1
    assert s.db["guided_checkout_attempts"].documents[0].get("bound_at")


@pytest.mark.parametrize("code", sorted(guided.STORAGE))
def test_storage_lifecycle(sandbox, code):
    s = checkout(sandbox, code, code.rsplit("_", 1)[1])
    deliver(s)
    ent = s.db["project_entitlements"].documents[0]
    assert ent["active_addons"] == [code]
    s.subscription.update(status="canceled", metadata={})
    invoice = {**s.invoice, "metadata": {}}
    event = {"type": "invoice.paid", "data": {"object": invoice}}
    assert maintenance.sync_maintenance_invoice_event(event)["updated"]
    assert ent["active_addons"] == []
    assert ent["resolved_entitlements"]["max_storage_gb"] == 100
    assert maintenance.sync_maintenance_invoice_event(event)["updated"]
    assert ent["active_addons"] == []


@pytest.mark.parametrize("case", ["card", "account", "amount", "consent", "interval", "session", "method", "cart"])
def test_mismatched_proof_never_provisions(sandbox, case):
    s = checkout(sandbox)
    if case == "card":
        s.intent["payment_method"] = "pm_other"
    elif case == "account":
        s.intent["customer"] = "cus_other"
    elif case == "amount":
        s.invoice["amount_paid"] -= 1
    elif case == "consent":
        s.db["guided_checkout_attempts"].documents[0].pop("accepted_at")
    elif case == "interval":
        s.subscription["trial_end"] += 60
    elif case == "session":
        s.session["id"] = "cs_test_wrong"
    elif case == "method":
        s.subscription["default_payment_method"]["type"] = "bank"
    elif case == "cart":
        s.session["line_items"]["data"].append(s.session["line_items"]["data"][0])
    with pytest.raises(mc.MaintenanceCheckoutError):
        guided.verify_checkout(s.session)
    assert not s.db["orders"].documents and not s.db["projects"].documents


def test_guards(sandbox, monkeypatch):
    client = sandbox.client
    post = "/billing/guided-checkout"
    payload = {"code": "legacy_snapshot", "plan": "monthly", "version": "card-v1", "accepted": False,
               "due_cents": 9900, "renewal_cents": 1900, "request_id": str(uuid4())}
    assert client.post(post, json=payload).status_code == 409
    assert client.post(post, json={**payload, "accepted": True, "renewal_cents": 1}).status_code == 409
    assert client.post(post, json={**payload, "customer": "cus_wrong"}).status_code == 422
    monkeypatch.setattr(settings, "environment", "production")
    assert client.get(post + "/legacy_snapshot").status_code == 404
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_live_synthetic")
    assert client.get(post + "/legacy_snapshot").status_code == 404


def test_storage_eligibility_uses_actual_purchase_clock(sandbox):
    s = checkout(sandbox, "family_estate_concierge")
    deliver(s)
    order = s.db["orders"].documents[0]
    code = "extra_storage_10gb_monthly"
    start = order["purchased_at"]
    project = str(order["project_id"])
    assert guided.eligible_for_storage(s.user, project, code, start + timedelta(days=30, seconds=-1))
    with pytest.raises(mc.MaintenanceCheckoutError):
        guided.eligible_for_storage(s.user, project, code, start + timedelta(days=30))
    order["purchased_at"] = None
    with pytest.raises(mc.MaintenanceCheckoutError):
        guided.eligible_for_storage(s.user, project, code, start + timedelta(days=1))
    order["purchased_at"] = start
    order["stripe_session_id"] = "cs_test_other"
    with pytest.raises(mc.MaintenanceCheckoutError):
        guided.eligible_for_storage(s.user, project, code, start + timedelta(days=1))


def test_first_renewal_and_late_invoice_follow_current_subscription(sandbox):
    s = checkout(sandbox, "household_foundation", "yearly")
    deliver(s)
    ent = s.db["project_entitlements"].documents[0]
    ent["purchased_at"] -= timedelta(days=31)
    s.subscription.update(status="active", latest_invoice="in_renew")
    s.subscription["items"]["data"][0].update(current_period_end=int(datetime.now(UTC).timestamp()) + 365 * 86400)
    event = {"type": "invoice.paid", "data": {"object": {
        "customer": "cus_buyer", "id": "in_renew", "subscription": "sub_choice",
    }}}
    assert maintenance.sync_maintenance_invoice_event(event)["maintenance_status"] == "active"
    assert ent["maintenance_plan"] == "yearly"
    assert ent["maintenance_current_period_end"] > datetime.now(UTC) + timedelta(days=360)
    s.subscription.update(status="past_due", latest_invoice="in_failed")
    assert maintenance.sync_maintenance_invoice_event(event)["maintenance_status"] == "past_due"
    s.subscription.update(status="canceled")
    assert maintenance.sync_maintenance_invoice_event(event)["maintenance_status"] == "canceled"
    assert ent["resolved_entitlements"]["max_storage_gb"] == 10


def test_persisted_order_retries_if_binding_was_interrupted(sandbox):
    from fastapi import HTTPException

    s = checkout(sandbox)
    real = guided.complete_checkout
    s.patch(guided, "complete_checkout", Mock(side_effect=RuntimeError("simulated interruption")))
    with pytest.raises(HTTPException) as failure:
        deliver(s)
    assert failure.value.status_code == 503
    assert len(s.db["orders"].documents) == 1
    s.patch(guided, "complete_checkout", real)
    deliver(s)
    assert len(s.db["orders"].documents) == len(s.db["projects"].documents) == 1
    assert s.db["project_entitlements"].documents[0]["maintenance_stripe_subscription_id"] == "sub_choice"


def test_plan_change_only_expires_this_buyers_open_session(sandbox):
    s = checkout(sandbox)
    a = s.db["guided_checkout_attempts"].documents[0]
    request = {"code": "legacy_snapshot", "plan": "yearly", "version": "card-v1", "accepted": True,
               "due_cents": 9900, "renewal_cents": 19000, "request_id": a["request_id"]}
    expired = Mock(return_value={"id": s.session["id"], "status": "expired"})
    s.patch(stripe.checkout.Session, "expire", expired)
    assert s.client.post("/billing/guided-checkout", json=request).status_code == 409
    expired.assert_not_called()
    s.session.update(status="open", payment_status="unpaid")
    assert s.client.post("/billing/guided-checkout", json={**request, "request_id": str(uuid4())}).status_code == 409
    expired.assert_not_called()
    # A new annual Price is deliberately absent from the synthetic provider.
    assert s.client.post("/billing/guided-checkout", json=request).status_code == 409
    expired.assert_called_once_with("cs_test_pilot")
