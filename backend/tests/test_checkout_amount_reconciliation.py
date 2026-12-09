"""Regression coverage for catalog prices versus Stripe's final charged total."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bson import ObjectId

from app.services import finance_control_service, order_service


def _session(*, tax=0, discount=0, tax_behavior="exclusive", addon=False):
    code = "portrait_polish" if addon else "digital_legacy_portrait"
    name = "Portrait Polish" if addon else "Digital Legacy Portrait"
    base = 9900 if addon else 39900
    total = base - discount + (0 if tax_behavior == "inclusive" else tax)
    metadata = {"addon_code": code, "item_type": "addon"} if addon else {"package_code": code}
    return {
        "id": "cs_test_amount_reconciliation",
        "status": "complete",
        "payment_status": "paid",
        "mode": "payment",
        "currency": "usd",
        "metadata": metadata,
        "amount_subtotal": base,
        "amount_total": total,
        "total_details": {"amount_discount": discount, "amount_tax": tax, "amount_shipping": 0},
        "discounts": [{"promotion_code": "promo_test_authorized"}] if discount else [],
        "line_items": {
            "has_more": False,
            "data": [{
                "quantity": 1,
                "currency": "usd",
                "amount_subtotal": base,
                "amount_discount": discount,
                "amount_tax": tax,
                "amount_total": total,
                "price": {
                    "id": "price_test_catalog",
                    "unit_amount": base,
                    "currency": "usd",
                    "tax_behavior": tax_behavior,
                    "recurring": None,
                    "product": {"id": "prod_test_catalog", "name": name, "metadata": metadata},
                },
            }],
        },
    }


def _verify(session):
    return order_service._extract_verified_catalog_purchase_from_session(session)


@pytest.mark.parametrize("tax,discount", [(3292, 0), (0, 3990), (2963, 3990)])
def test_package_accepts_stripe_tax_and_authorized_discount(tax, discount):
    purchase = _verify(_session(tax=tax, discount=discount))
    assert purchase["package_code"] == "digital_legacy_portrait"
    # Catalog value remains distinct from Stripe's collected payment amount.
    assert purchase["amount_cents"] == 39900


@pytest.mark.parametrize("discount", [0, 3990])
def test_inclusive_tax_is_not_added_to_the_total_again(discount):
    purchase = _verify(_session(tax=3042, discount=discount, tax_behavior="inclusive"))
    assert purchase["amount_cents"] == 39900


def test_unspecified_price_can_use_account_default_inclusive_tax():
    session = _session(tax=3042, tax_behavior="inclusive")
    session["line_items"]["data"][0]["price"]["tax_behavior"] = "unspecified"
    assert _verify(session)["package_code"] == "digital_legacy_portrait"


def test_addon_accepts_stripe_tax_and_authorized_discount():
    purchase = _verify(_session(tax=735, discount=990, addon=True))
    assert purchase["addon_code"] == "portrait_polish"
    assert purchase["amount_cents"] == 9900


@pytest.mark.parametrize("addon", [False, True])
def test_legacy_unadjusted_expanded_session_still_matches_catalog(addon):
    session = _session(addon=addon)
    session.pop("amount_subtotal")
    session.pop("total_details")
    line = session["line_items"]["data"][0]
    for field in ("quantity", "amount_subtotal", "amount_discount", "amount_tax", "amount_total"):
        line.pop(field)
    assert _verify(session)["amount_cents"] == session["amount_total"]
    session["amount_total"] += 1
    with pytest.raises(ValueError):
        _verify(session)


@pytest.mark.parametrize("addon", [False, True])
@pytest.mark.parametrize("quantity", [0, 2, -1, True, "1", 1.0, None])
def test_invalid_or_multiple_quantities_are_rejected(quantity, addon):
    session = _session(addon=addon)
    session["line_items"]["data"][0]["quantity"] = quantity
    with pytest.raises(ValueError):
        _verify(session)


@pytest.mark.parametrize("addon", [False, True])
@pytest.mark.parametrize("change", ["extra", "more", "empty", "missing_price", "missing_product", "missing_quantity"])
def test_incomplete_or_multiple_line_items_are_rejected(change, addon):
    session = _session(addon=addon)
    lines = session["line_items"]
    if change == "extra":
        lines["data"].append(deepcopy(lines["data"][0]))
    elif change == "more":
        lines["has_more"] = True
    elif change == "empty":
        lines["data"] = []
    elif change == "missing_price":
        lines["data"][0]["price"] = None
    elif change == "missing_product":
        lines["data"][0]["price"]["product"] = "prod_not_expanded"
    else:
        lines["data"][0].pop("quantity")
    with pytest.raises(ValueError):
        _verify(session)


@pytest.mark.parametrize("field,value", [
    ("amount_total", None), ("amount_total", True), ("amount_total", "39900"),
    ("amount_total", 39900.0), ("amount_total", -1), ("amount_subtotal", None),
    ("amount_subtotal", -1), ("currency", "eur"), ("status", "open"),
    ("status", "expired"), ("status", None), ("payment_status", "unpaid"),
    ("payment_status", "no_payment_required"),
])
def test_invalid_session_amounts_currency_or_payment_state_are_rejected(field, value):
    session = _session()
    session[field] = value
    with pytest.raises(ValueError):
        _verify(session)


@pytest.mark.parametrize("addon", [False, True])
def test_tax_does_not_allow_a_wrong_catalog_unit_price(addon):
    session = _session(tax=3292, addon=addon)
    session["line_items"]["data"][0]["price"]["unit_amount"] = 100
    with pytest.raises(ValueError):
        _verify(session)


@pytest.mark.parametrize("addon", [False, True])
@pytest.mark.parametrize("change", ["total", "line_total", "subtotal", "tax", "discount", "shipping", "negative_tax", "bool_discount", "unexplained_total", "excessive_discount"])
def test_inconsistent_amount_breakdowns_are_rejected(change, addon):
    session = _session(tax=100, discount=500, addon=addon)
    line = session["line_items"]["data"][0]
    details = session["total_details"]
    if change == "total":
        session["amount_total"] += 1
    elif change == "line_total":
        line["amount_total"] += 1
    elif change == "subtotal":
        session["amount_subtotal"] += 1
    elif change == "tax":
        details["amount_tax"] += 1
    elif change == "discount":
        details["amount_discount"] += 1
    elif change == "shipping":
        details["amount_shipping"] = 100
    elif change == "negative_tax":
        details["amount_tax"] = line["amount_tax"] = -1
    elif change == "bool_discount":
        details["amount_discount"] = line["amount_discount"] = True
    elif change == "unexplained_total":
        session["amount_total"] = line["amount_total"] = 100
    else:
        details["amount_discount"] = line["amount_discount"] = session["amount_subtotal"] + 1
    with pytest.raises(ValueError):
        _verify(session)


def test_recurring_price_cannot_be_used_as_one_time_package_purchase():
    session = _session()
    session["line_items"]["data"][0]["price"]["recurring"] = {"interval": "month"}
    with pytest.raises(ValueError):
        _verify(session)


class _Cursor(list):
    def sort(self, *_args):
        return self

    def limit(self, count):
        return _Cursor(self[:count])


class _Orders:
    def __init__(self):
        self.docs = []

    def find(self, query):
        def matches(doc):
            return all(
                doc.get(key) in value["$in"] if isinstance(value, dict) and "$in" in value
                else doc.get(key) == value
                for key, value in query.items()
            )

        return _Cursor(deepcopy(doc) for doc in self.docs if matches(doc))

    def find_one(self, query, **_kwargs):
        return next(iter(self.find(query)), None)

    def insert_one(self, doc):
        stored = deepcopy(doc)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    def update_one(self, query, update):
        found = self.find_one(query)
        if found:
            for doc in self.docs:
                if doc["_id"] == found["_id"]:
                    doc.update(deepcopy(update.get("$set", {})))
        return SimpleNamespace(modified_count=int(found is not None))


def _persist_checkout(monkeypatch, *, path, discount=False):
    addon = path in {"addon", "escalated_addon"}
    tax_cents = 817 if addon else 3292
    discount_cents = 990 if addon else 3990
    session = _session(
        addon=addon, tax=0 if discount else tax_cents,
        discount=discount_cents if discount else 0,
    )
    user = {"_id": ObjectId("507f1f77bcf86cd799439011"), "email": "customer@example.com"}
    project_id = ObjectId("507f1f77bcf86cd799439012")
    session.update({"customer_email": user["email"], "payment_intent": "pi_test_collected_amount"})
    if path in {"addon", "upgrade"}:
        session["metadata"]["project_id"] = str(project_id)
    orders = _Orders()
    if path == "webhook_update":
        orders.insert_one({
            "stripe_session_id": session["id"], "user_id": user["_id"],
            "email": user["email"], "amount_total_cents": 39900,
        })

    monkeypatch.setattr(order_service, "_get_orders_collection", lambda: orders)
    monkeypatch.setattr(order_service, "_retrieve_checkout_session", lambda _session_id: session)
    monkeypatch.setattr(order_service, "_get_user_by_email", lambda _email: user)
    monkeypatch.setattr(order_service, "manual_fulfillment_mode_enabled", lambda: path != "upgrade")
    monkeypatch.setattr(order_service, "_trigger_package_provisioning", Mock())
    monkeypatch.setattr(order_service, "get_project_entitlement", lambda _project_id: {"package_code": "legacy_snapshot"})
    monkeypatch.setattr(order_service, "validate_paid_addon_purchase_target", lambda **_kwargs: {
        "_id": project_id, "package_code": "legacy_plus",
    })

    def attach(**kwargs):
        assert kwargs["target_project_id"] == str(project_id)
        orders.update_one({"_id": kwargs["order_id"]}, {"$set": {"project_id": project_id}})
        return {**kwargs["order_doc"], "project_id": project_id}

    monkeypatch.setattr(order_service, "_attach_project_to_paid_package_order", attach)
    monkeypatch.setattr(finance_control_service, "_db", lambda: {"orders": orders})
    monkeypatch.setattr(finance_control_service, "_project_for_order", lambda _order: None)

    if path == "direct":
        result = order_service.create_order_for_user(user, SimpleNamespace(
            package_code="digital_legacy_portrait", stripe_session_id=session["id"],
        ))
        assert result["status"] == "paid"
    else:
        event = {"type": "checkout.session.completed", "data": {"object": {"id": session["id"]}}}
        result = order_service.upsert_order_from_stripe_event(event)
        assert result.get("order_id"), result
        if path == "escalated_addon":
            assert result["reason"] == "addon_payment_escalated"
    saved = orders.find_one({"stripe_session_id": session["id"]})
    if path in {"addon", "upgrade"}:
        assert saved["project_id"] == project_id
    return session, saved, orders


@pytest.mark.parametrize("path", ["direct", "webhook_new", "webhook_update", "addon", "escalated_addon", "upgrade"])
@pytest.mark.parametrize("discount", [False, True], ids=["taxed", "discounted"])
def test_persisted_amount_drives_collected_revenue_and_refund_cap(monkeypatch, path, discount):
    session, saved, _orders = _persist_checkout(monkeypatch, path=path, discount=discount)
    paid_cents = session["amount_total"]
    assert saved["amount_total_cents"] == paid_cents
    assert saved["catalog_amount_cents"] == session["line_items"]["data"][0]["price"]["unit_amount"]

    preview = finance_control_service.preview_billing_adjustment(
        order_id=str(saved["_id"]), payload={"billing_action": "refund", "amount_cents": paid_cents},
    )
    assert not preview["blocked"], preview
    excessive = finance_control_service.preview_billing_adjustment(
        order_id=str(saved["_id"]), payload={"billing_action": "refund", "amount_cents": paid_cents + 1},
    )
    assert "refund_exceeds_order_total" in excessive["blocked_reasons"]
    report = finance_control_service.generate_finance_export(report_type="package_performance_report")
    assert report["summary"]["gross_revenue"] == paid_cents / 100


@pytest.mark.parametrize("discount", [False, True], ids=["taxed", "discounted"])
def test_refunding_actual_payment_is_classified_as_full_refund(monkeypatch, discount):
    session, saved, orders = _persist_checkout(monkeypatch, path="webhook_new", discount=discount)
    paid_cents = session["amount_total"]
    refund = Mock(return_value={"refund_id": "re_test", "amount": paid_cents, "status": "succeeded"})
    revoke = Mock(return_value={"revoked": True})
    monkeypatch.setattr(finance_control_service.stripe_admin_operations_service, "refund_payment", refund)
    monkeypatch.setattr(finance_control_service, "_revoke_refunded_package_access", revoke)
    monkeypatch.setattr(finance_control_service, "_record_finance_event", Mock(return_value="event_test"))
    monkeypatch.setattr(finance_control_service, "write_audit_log", Mock())
    finance_control_service.apply_billing_adjustment(
        order_id=str(saved["_id"]),
        payload={"billing_action": "refund", "amount_cents": paid_cents, "reason": "Test cancellation", "confirmed": True},
        actor={"email": "admin@example.com"},
    )
    refund.assert_called_once()
    assert refund.call_args.kwargs["amount_cents"] == paid_cents
    revoke.assert_called_once()
    assert orders.find_one({"_id": saved["_id"]})["status"] == "refunded"

