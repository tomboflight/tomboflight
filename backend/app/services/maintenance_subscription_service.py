from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl

import stripe
from bson import ObjectId

from app.core.checkout_replay_policy import checkout_is_retired
from app.core.package_catalog import normalize_package_code
from app.database import get_database
from app.services.maintenance_checkout_service import maintenance_price_matches
from app.services.paid_addon_service import (
    _user_can_purchase_for_project,
)
from app.services.project_entitlement_service import (
    maintenance_scheduled_start_at,
    update_project_entitlement_maintenance,
)


def _normalize(value: Any) -> str:
    return str(value or "").strip()


def _stripe_id(value: Any) -> str:
    return _normalize(value.get("id") if isinstance(value, dict) else value)


def _id_candidates(value: Any) -> list[Any]:
    normalized = _normalize(value)
    return [normalized, ObjectId(normalized)] if ObjectId.is_valid(normalized) else [normalized]


def _checkout_context(payload: dict[str, Any]) -> dict[str, str]:
    reference = _normalize(payload.get("client_reference_id"))
    if not reference.startswith("tol:"):
        return {}
    return dict(parse_qsl(reference[4:], keep_blank_values=False))


def _retrieve_subscription(subscription_id: str) -> dict[str, Any]:
    subscription = stripe.Subscription.retrieve(
        subscription_id, expand=["items.data.price.product"]
    )
    if hasattr(subscription, "to_dict_recursive"):
        return subscription.to_dict_recursive()
    return dict(subscription)


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except Exception:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)


def _maintenance_schedule(
    project_id: str,
    *,
    purchased_at: datetime | None = None,
) -> datetime:
    candidates: list[Any] = [project_id]
    if ObjectId.is_valid(project_id):
        candidates.append(ObjectId(project_id))
    existing = get_database()["project_entitlements"].find_one(
        {"project_id": {"$in": candidates}},
        {"maintenance_scheduled_start_at": 1, "purchased_at": 1},
    )
    stored_schedule = _to_datetime(
        (existing or {}).get("maintenance_scheduled_start_at")
    )
    stored_purchase = _to_datetime((existing or {}).get("purchased_at"))
    # The package purchase timestamp is the source of truth. Recompute from it
    # so a previously persisted purchase-time/otherwise stale schedule is
    # repaired by the next Stripe event. Keep a stored schedule only for
    # historical rows that do not yet have a recoverable purchase timestamp.
    if stored_purchase is not None:
        return maintenance_scheduled_start_at(stored_purchase)
    return stored_schedule or maintenance_scheduled_start_at(purchased_at)


def _status_respecting_maintenance_start(
    desired_status: str,
    scheduled_start: datetime,
) -> str:
    if desired_status == "active" and datetime.now(UTC) < scheduled_start:
        return "scheduled"
    return desired_status


def _metadata_project_id(payload: dict[str, Any]) -> str:
    metadata = payload.get("metadata") or {}
    return _normalize(
        metadata.get("project_id")
        or metadata.get("upgrade_project_id")
        or metadata.get("existing_project_id")
        or metadata.get("target_project_id")
        or _checkout_context(payload).get("p")
    )


def _metadata_item_type(payload: dict[str, Any]) -> str:
    metadata = payload.get("metadata") or {}
    item_type = _normalize(metadata.get("item_type")).lower()
    if item_type:
        return item_type
    parent_metadata = (
        ((payload.get("parent") or {}).get("subscription_details") or {}).get("metadata")
        or {}
    )
    item_type = _normalize(parent_metadata.get("item_type")).lower()
    if item_type:
        return item_type
    return _normalize(_checkout_context(payload).get("t")).lower()


def _subscription_interval(payload: dict[str, Any]) -> str:
    try:
        items = ((payload.get("items") or {}).get("data")) or []
        if items:
            first = items[0] or {}
            recurring = ((first.get("price") or {}).get("recurring")) or {}
            interval = _normalize(recurring.get("interval"))
            if interval:
                return interval
            interval = _normalize((first.get("plan") or {}).get("interval"))
            if interval:
                return interval
    except Exception:
        pass
    return "month"


def _find_project_id_by_subscription_id(subscription_id: str) -> str:
    db = get_database()
    if db is None:
        return ""

    entitlement = db["project_entitlements"].find_one(
        {"maintenance_stripe_subscription_id": subscription_id},
        {"project_id": 1},
    )
    return _normalize((entitlement or {}).get("project_id"))


def _bound_project_id(payload: dict[str, Any], subscription_id: str) -> str:
    """Only a verified checkout may establish a new subscription association."""
    project_id = _find_project_id_by_subscription_id(subscription_id)
    if not project_id:
        raise ValueError("maintenance_subscription_not_bound")
    metadata_project_id = _metadata_project_id(payload)
    if metadata_project_id and metadata_project_id != project_id:
        raise ValueError("maintenance_project_association_mismatch")
    entitlement = get_database()["project_entitlements"].find_one(
        {"project_id": {"$in": _id_candidates(project_id)}}
    ) or {}
    expected_customer = _normalize(entitlement.get("maintenance_stripe_customer_id"))
    if expected_customer and _stripe_id(payload.get("customer")) != expected_customer:
        raise ValueError("maintenance_customer_association_mismatch")
    return project_id


def _maintenance_sync_revision(project_id: str) -> str:
    entitlement = get_database()["project_entitlements"].find_one(
        {"project_id": {"$in": _id_candidates(project_id)}},
        {"maintenance_sync_revision": 1},
    ) or {}
    return _normalize(entitlement.get("maintenance_sync_revision"))


def _validate_checkout_binding(
    payload: dict[str, Any], subscription: dict[str, Any], project_id: str
) -> None:
    """Validate customer ownership and the recurring catalog item before binding."""
    subscription_id = _stripe_id(subscription)
    customer_id = _stripe_id(subscription.get("customer"))
    if not subscription_id or not customer_id or customer_id != _stripe_id(payload.get("customer")):
        raise ValueError("maintenance_customer_association_mismatch")
    bound_project_id = _find_project_id_by_subscription_id(subscription_id)
    if bound_project_id:
        if bound_project_id != project_id:
            raise ValueError("maintenance_project_association_mismatch")
        _bound_project_id(subscription, subscription_id)
        return

    db = get_database()
    entitlement = db["project_entitlements"].find_one(
        {"project_id": {"$in": _id_candidates(project_id)}}
    )
    project = db["projects"].find_one({"_id": {"$in": _id_candidates(project_id)}})
    if not entitlement or not project:
        raise ValueError("maintenance_project_not_found")
    if entitlement.get("maintenance_stripe_subscription_id"):
        raise ValueError("maintenance_subscription_already_bound")
    context = _checkout_context(payload)
    user_id = _normalize((payload.get("metadata") or {}).get("user_id") or context.get("u"))
    attempt = entitlement.get("maintenance_checkout") or {}
    if (
        not attempt.get("session_id") or attempt["session_id"] != _stripe_id(payload)
        or attempt.get("user_id") != user_id or attempt.get("project_id") != project_id
        or attempt.get("customer_id") != customer_id
    ):
        raise ValueError("maintenance_checkout_not_authorized")
    user = db["users"].find_one({"_id": {"$in": _id_candidates(user_id)}}) if user_id else None
    if not user:
        raise ValueError("maintenance_customer_association_mismatch")
    expected_customer = _normalize(user.get("stripe_customer_id"))
    if not expected_customer or expected_customer != customer_id:
        raise ValueError("maintenance_customer_association_mismatch")
    if not _user_can_purchase_for_project(user, project):
        raise ValueError("maintenance_project_ownership_mismatch")

    package_code = normalize_package_code(
        entitlement.get("package_code") or project.get("package_code") or project.get("package_slug")
    )
    items_payload = subscription.get("items") or {}
    items = items_payload.get("data") or []
    if len(items) != 1 or items_payload.get("has_more") or items[0].get("quantity") != 1:
        raise ValueError("maintenance_subscription_item_mismatch")
    price = items[0].get("price") or {}
    interval = _normalize((price.get("recurring") or {}).get("interval"))
    if (
        not maintenance_price_matches(price, package_code, interval, require_active=False)
        or attempt.get("package_code") != package_code or attempt.get("price_id") != price.get("id")
        or attempt.get("billing_interval") != ("yearly" if interval == "year" else "monthly")
    ):
        raise ValueError("maintenance_product_price_mismatch")


def sync_maintenance_checkout_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = ((event.get("data") or {}).get("object") or {}) if isinstance(event, dict) else {}
    if not isinstance(payload, dict):
        return {"updated": False, "reason": "invalid_payload"}
    if checkout_is_retired(payload):
        return {"updated": False, "reason": "retired_payment"}

    mode = _normalize(payload.get("mode")).lower()
    if mode != "subscription":
        return {"updated": False, "reason": "not_subscription_checkout"}
    if _metadata_item_type(payload) == "addon":
        return {"updated": False, "reason": "paid_addon_checkout_not_maintenance"}
    if _normalize(payload.get("payment_status")) not in {"paid", "no_payment_required"}:
        return {"updated": False, "reason": "maintenance_checkout_not_paid"}

    project_id = _metadata_project_id(payload)
    if not project_id:
        return {"updated": False, "reason": "missing_project_id"}

    subscription_id = _stripe_id(payload.get("subscription"))
    if not subscription_id:
        return {"updated": False, "reason": "missing_subscription_id"}
    revision = _maintenance_sync_revision(project_id)
    subscription = _retrieve_subscription(subscription_id)
    try:
        if _stripe_id(subscription) != subscription_id:
            raise ValueError("maintenance_subscription_association_mismatch")
        _validate_checkout_binding(payload, subscription, project_id)
    except ValueError as exc:
        return {"updated": False, "reason": str(exc)}
    return _apply_subscription(subscription, project_id, expected_sync_revision=revision)


def sync_maintenance_subscription_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = ((event.get("data") or {}).get("object") or {}) if isinstance(event, dict) else {}
    if not isinstance(payload, dict):
        return {"updated": False, "reason": "invalid_payload"}

    subscription_id = _normalize(payload.get("id"))
    if not subscription_id:
        return {"updated": False, "reason": "missing_subscription_id"}

    return _route_subscription_event(event, payload, subscription_id)


def _sync_bound_subscription_state(
    payload: dict[str, Any], subscription_id: str
) -> dict[str, Any]:
    try:
        project_id = _bound_project_id(payload, subscription_id)
    except ValueError as exc:
        return {"updated": False, "reason": str(exc)}
    # Retrieve current state so a late checkout, subscription, or invoice event
    # cannot undo a newer annual plan, cancellation, or payment recovery.
    revision = _maintenance_sync_revision(project_id)
    subscription = _retrieve_subscription(subscription_id)
    try:
        if _stripe_id(subscription) != subscription_id:
            raise ValueError("maintenance_subscription_association_mismatch")
        _bound_project_id(subscription, subscription_id)
    except ValueError as exc:
        return {"updated": False, "reason": str(exc)}
    return _apply_subscription(subscription, project_id, expected_sync_revision=revision)


def _apply_subscription(
    payload: dict[str, Any], project_id: str, *, expected_sync_revision: str
) -> dict[str, Any]:
    subscription_id = _stripe_id(payload)
    status_value = _normalize(payload.get("status")).lower()
    cancel_at_period_end = bool(payload.get("cancel_at_period_end"))
    items = (payload.get("items") or {}).get("data") or []
    first_item = items[0] if items else {}
    current_period_start = _to_datetime(payload.get("current_period_start") or first_item.get("current_period_start"))
    current_period_end = _to_datetime(payload.get("current_period_end") or first_item.get("current_period_end"))
    scheduled_start = _maintenance_schedule(
        project_id,
        purchased_at=_to_datetime(payload.get("created")),
    )
    customer_id = payload.get("customer")
    if isinstance(customer_id, dict):
        customer_id = customer_id.get("id")

    maintenance_status = "scheduled"
    if status_value in {"active", "trialing"}:
        maintenance_status = "active"
    elif status_value in {"past_due", "unpaid", "incomplete_expired"}:
        maintenance_status = "past_due"
    elif status_value in {"canceled", "cancelled"}:
        maintenance_status = "canceled"
    elif cancel_at_period_end and status_value == "active":
        maintenance_status = "active"
    maintenance_status = _status_respecting_maintenance_start(
        maintenance_status,
        scheduled_start,
    )

    updated = update_project_entitlement_maintenance(
        project_id=project_id,
        maintenance_plan="yearly" if _subscription_interval(payload) == "year" else "monthly",
        maintenance_status=maintenance_status,
        maintenance_scheduled_start_at=scheduled_start,
        maintenance_started_at=(
            scheduled_start if maintenance_status == "active" else None
        ),
        clear_maintenance_started_at=maintenance_status == "scheduled",
        maintenance_current_period_start=current_period_start,
        maintenance_renews_at=current_period_end,
        maintenance_current_period_end=current_period_end,
        maintenance_stripe_subscription_id=subscription_id,
        maintenance_stripe_customer_id=_normalize(customer_id) or None,
        maintenance_stripe_status=status_value or None,
        expected_maintenance_sync_revision=expected_sync_revision,
    )
    return {
        "updated": bool(updated),
        "project_id": project_id,
        "subscription_id": subscription_id,
        "maintenance_status": maintenance_status,
    }


def sync_maintenance_invoice_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = ((event.get("data") or {}).get("object") or {}) if isinstance(event, dict) else {}
    if not isinstance(payload, dict):
        return {"updated": False, "reason": "invalid_payload"}

    subscription = payload.get("subscription")
    if not subscription:
        subscription = (
            ((payload.get("parent") or {}).get("subscription_details") or {}).get("subscription")
        )
    if isinstance(subscription, dict):
        subscription = subscription.get("id")
    subscription_id = _normalize(subscription)
    if not subscription_id:
        return {"updated": False, "reason": "missing_subscription_id"}

    return _route_subscription_event(event, payload, subscription_id)


def _route_subscription_event(event, payload, subscription_id):
    from app.services.recurring_addon_service import reconcile

    # Maintenance has an authoritative project binding. Reject a conflicting
    # add-on claim instead of relying on a client reference or event metadata.
    bound = _find_project_id_by_subscription_id(subscription_id)
    if not bound or _metadata_item_type(payload) == "addon" or get_database()["orders"].find_one(
        {"stripe_subscription_id": subscription_id, "item_type": "addon"}
    ):
        try:
            result = reconcile(event, subscription_id, invoice=event["type"].startswith("invoice."))
        except ValueError as exc:
            return {"updated": False, "reason": str(exc)}
        if result is not None:
            return result
        if _metadata_item_type(payload) == "addon":
            return {"updated": False, "reason": "paid_addon_order_not_found"}
    return _sync_bound_subscription_state(payload, subscription_id)
