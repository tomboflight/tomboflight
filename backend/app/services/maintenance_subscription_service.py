from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl

from bson import ObjectId

from app.core.checkout_replay_policy import checkout_is_retired
from app.database import get_database
from app.services.paid_addon_service import (
    sync_paid_addon_invoice_event,
    sync_paid_addon_subscription_event,
)
from app.services.project_entitlement_service import (
    maintenance_scheduled_start_at,
    update_project_entitlement_maintenance,
)


def _normalize(value: Any) -> str:
    return str(value or "").strip()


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
    client_reference_id = _normalize(payload.get("client_reference_id"))
    context_project_id = ""
    if client_reference_id.startswith("tol:"):
        try:
            parsed = dict(parse_qsl(client_reference_id[4:], keep_blank_values=False))
            context_project_id = _normalize(parsed.get("p"))
        except Exception:
            context_project_id = ""
    return _normalize(
        metadata.get("project_id")
        or metadata.get("upgrade_project_id")
        or metadata.get("existing_project_id")
        or metadata.get("target_project_id")
        or context_project_id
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
    client_reference_id = _normalize(payload.get("client_reference_id"))
    if client_reference_id.startswith("tol:"):
        try:
            return _normalize(
                dict(parse_qsl(client_reference_id[4:], keep_blank_values=False)).get("t")
            ).lower()
        except Exception:
            return ""
    return ""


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

    project_id = _metadata_project_id(payload)
    if not project_id:
        return {"updated": False, "reason": "missing_project_id"}

    subscription_id = _normalize(payload.get("subscription"))
    customer_id = _normalize(payload.get("customer"))
    created_at = _to_datetime(payload.get("created")) or datetime.now(UTC)
    scheduled_start = _maintenance_schedule(project_id, purchased_at=created_at)
    maintenance_status = _status_respecting_maintenance_start(
        "active",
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
        maintenance_stripe_subscription_id=subscription_id or None,
        maintenance_stripe_customer_id=customer_id or None,
        maintenance_stripe_status="incomplete",
    )
    return {
        "updated": bool(updated),
        "project_id": project_id,
        "subscription_id": subscription_id or None,
    }


def sync_maintenance_subscription_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = ((event.get("data") or {}).get("object") or {}) if isinstance(event, dict) else {}
    if not isinstance(payload, dict):
        return {"updated": False, "reason": "invalid_payload"}
    if _metadata_item_type(payload) == "addon":
        return sync_paid_addon_subscription_event(event)

    subscription_id = _normalize(payload.get("id"))
    if not subscription_id:
        return {"updated": False, "reason": "missing_subscription_id"}

    project_id = _metadata_project_id(payload) or _find_project_id_by_subscription_id(subscription_id)
    if not project_id:
        return {"updated": False, "reason": "missing_project_id"}

    status_value = _normalize(payload.get("status")).lower()
    cancel_at_period_end = bool(payload.get("cancel_at_period_end"))
    current_period_start = _to_datetime(payload.get("current_period_start"))
    current_period_end = _to_datetime(payload.get("current_period_end"))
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
    if _metadata_item_type(payload) == "addon":
        return sync_paid_addon_invoice_event(event)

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

    project_id = _metadata_project_id(payload) or _find_project_id_by_subscription_id(subscription_id)
    if not project_id:
        return {"updated": False, "reason": "missing_project_id"}

    event_type = _normalize(event.get("type")).lower()
    scheduled_start = _maintenance_schedule(
        project_id,
        purchased_at=_to_datetime(payload.get("created")),
    )
    maintenance_status = _status_respecting_maintenance_start(
        "active" if event_type == "invoice.paid" else "past_due",
        scheduled_start,
    )

    updated = update_project_entitlement_maintenance(
        project_id=project_id,
        maintenance_status=maintenance_status,
        maintenance_scheduled_start_at=scheduled_start,
        maintenance_started_at=(
            scheduled_start if maintenance_status == "active" else None
        ),
        clear_maintenance_started_at=maintenance_status == "scheduled",
        maintenance_stripe_subscription_id=subscription_id,
        maintenance_stripe_status=(
            "paid" if event_type == "invoice.paid" else "past_due"
        ),
    )
    return {
        "updated": bool(updated),
        "project_id": project_id,
        "subscription_id": subscription_id,
        "maintenance_status": maintenance_status,
    }
