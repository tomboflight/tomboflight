"""Create project-authorized maintenance Checkout sessions using existing billing records."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Iterable
from urllib.parse import urlencode, urlparse
from uuid import uuid4

import stripe
from bson import ObjectId
from pymongo import ReturnDocument

from app.config import settings
from app.core.package_catalog import get_package, normalize_package_code
from app.database import get_database
from app.services.paid_addon_service import _user_can_purchase_for_project
from app.services.project_entitlement_service import maintenance_scheduled_start_at


class MaintenanceCheckoutError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _normalize(value: Any) -> str:
    return str(value or "").strip()


def _stripe_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "to_dict_recursive"):
        return dict(value.to_dict_recursive())
    return dict(value)


def _stripe_id(value: Any) -> str:
    return _normalize(value.get("id") if isinstance(value, dict) else value)


def _id_candidates(value: Any) -> list[Any]:
    value = _normalize(value)
    return [value, ObjectId(value)] if ObjectId.is_valid(value) else [value]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _unavailable() -> MaintenanceCheckoutError:
    return MaintenanceCheckoutError(
        "maintenance_provider_unavailable",
        "Maintenance checkout could not be verified. Please retry shortly; contact support if this continues.",
        503,
    )


def _review(message: str) -> MaintenanceCheckoutError:
    return MaintenanceCheckoutError("maintenance_billing_review_required", message)


def _pending(message: str) -> MaintenanceCheckoutError:
    return MaintenanceCheckoutError("maintenance_checkout_pending", message)


def _require_stripe() -> None:
    secret = _normalize(settings.stripe_secret_key)
    if not secret:
        raise _unavailable()
    stripe.api_key = secret


def _stripe_call(call: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return _stripe_dict(call(*args, **kwargs))
    except Exception as exc:
        # Retrieval failures never create a replacement customer or a new attempt.
        raise _unavailable() from exc


def _iter_items(response: Any) -> Iterable[dict[str, Any]]:
    if hasattr(response, "auto_paging_iter"):
        for item in response.auto_paging_iter():
            yield _stripe_dict(item)
        return
    payload = _stripe_dict(response)
    if payload.get("has_more"):
        raise _unavailable()
    for item in payload.get("data") or []:
        yield _stripe_dict(item)


def maintenance_price_matches(
    price: dict[str, Any], package_code: str, interval: str, *, require_active: bool = True
) -> bool:
    """Match a complete, fixed recurring price to the approved server catalog."""
    package = get_package(package_code) or {}
    product = price.get("product") or {}
    if not package or not isinstance(product, dict) or interval not in {"month", "year"}:
        return False
    metadata = product.get("metadata") or {}
    product_code = _normalize(metadata.get("package_code") or metadata.get("package_slug"))
    product_code = product_code.lower().replace("-", "_").replace(" ", "_")
    for suffix in ("_maintenance_monthly", "_maintenance_yearly", "_monthly", "_yearly"):
        if product_code.endswith(suffix):
            product_code = product_code[:-len(suffix)]
            break
    name = " ".join(_normalize(product.get("name")).lower().split())
    display_name = " ".join(_normalize(package.get("display_name")).lower().split())
    periods = ("monthly",) if interval == "month" else ("yearly", "annual")
    product_matches = (
        normalize_package_code(product_code) == package_code
        and (_normalize(metadata.get("item_type")).lower() == "maintenance" or "maintenance" in name)
    ) if product_code else name in {f"{display_name} maintenance {period}" for period in periods}
    recurring = price.get("recurring") or {}
    amount_key = "maintenance_annual_usd" if interval == "year" else "maintenance_monthly_usd"
    expected_cents = round(float(package.get(amount_key) or 0) * 100)
    return bool(
        product_matches and price.get("id") and product.get("id") and expected_cents > 0
        and (not require_active or (price.get("active") is not False and product.get("active") is not False))
        and _normalize(price.get("currency")).lower() == "usd"
        and price.get("unit_amount") == expected_cents
        and price.get("billing_scheme", "per_unit") == "per_unit"
        and not price.get("transform_quantity") and not price.get("custom_unit_amount")
        and recurring.get("interval") == interval and recurring.get("interval_count", 1) == 1
        and recurring.get("usage_type", "licensed") == "licensed"
    )


def _resolve_price_id(package_code: str, interval: str) -> str:
    try:
        prices = stripe.Price.list(
            active=True, currency="usd", type="recurring", limit=100, expand=["data.product"]
        )
        matches = [price for price in _iter_items(prices) if maintenance_price_matches(price, package_code, interval)]
    except Exception as exc:
        raise _unavailable() from exc
    if len(matches) != 1:
        raise MaintenanceCheckoutError(
            "maintenance_price_unavailable",
            "The approved maintenance price needs review. Contact Tomb of Light support before paying.",
        )
    return _normalize(matches[0]["id"])


def _ensure_no_existing_subscription(customer_id: str, project_id: str) -> None:
    try:
        subscriptions = list(_iter_items(stripe.Subscription.list(customer=customer_id, status="all", limit=100)))
    except Exception as exc:
        raise _unavailable() from exc
    for subscription in subscriptions:
        if subscription.get("status") in {"canceled", "incomplete_expired"}:
            continue
        metadata = subscription.get("metadata") or {}
        if metadata.get("item_type") == "addon":
            continue
        linked_project = _normalize(metadata.get("project_id"))
        if linked_project == project_id:
            raise _pending("A maintenance subscription already exists for this project. Refresh Billing or open the billing portal; contact support if it is missing.")
        if not linked_project:
            raise _review("An existing subscription needs to be linked to its project. Contact support before starting another maintenance subscription.")


def _public_app_base() -> str:
    parsed = urlparse(_normalize(settings.stripe_billing_portal_return_url_clean))
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise _unavailable()
    return f"{parsed.scheme}://{parsed.netloc}"


def _metadata(attempt: dict[str, Any]) -> dict[str, str]:
    return {
        "item_type": "maintenance",
        "user_id": attempt["user_id"],
        "project_id": attempt["project_id"],
        "package_code": attempt["package_code"],
        "billing_interval": attempt["billing_interval"],
        "price_id": attempt["price_id"],
        "maintenance_checkout_attempt": attempt["attempt_id"],
    }


def _session_params(attempt: dict[str, Any]) -> dict[str, Any]:
    metadata = _metadata(attempt)
    subscription_data: dict[str, Any] = {"metadata": metadata}
    if attempt.get("trial_end"):
        subscription_data["trial_end"] = attempt["trial_end"]
    reference = "tol:" + urlencode({
        "v": "1", "u": attempt["user_id"], "p": attempt["project_id"],
        "k": attempt["package_code"], "t": "maintenance", "b": attempt["billing_interval"],
    })
    return {
        "mode": "subscription",
        "customer": attempt["customer_id"],
        "line_items": [{"price": attempt["price_id"], "quantity": 1}],
        "client_reference_id": reference,
        "metadata": metadata,
        "subscription_data": subscription_data,
        "allow_promotion_codes": False,
        "automatic_tax": {"enabled": True},
        "billing_address_collection": "required",
        "customer_update": {"address": "auto"},
        # This webhook flow binds on completed checkout. Delayed settlement
        # methods need a separate async-success path before they can be offered.
        "payment_method_types": ["card"],
        "payment_method_collection": "always",
        "expires_at": attempt["expires_at"],
        "success_url": (
            f"{attempt['app_base']}/thank-you.html?session_id={{CHECKOUT_SESSION_ID}}"
            f"&type=maintenance&package={attempt['package_code']}_maintenance_{attempt['billing_interval']}"
        ),
        "cancel_url": f"{attempt['app_base']}/billing.html?{urlencode({'project_id': attempt['project_id']})}",
        "idempotency_key": f"tol-maintenance-{attempt['project_id']}-{attempt['attempt_id']}",
    }


def _verify_session(session: dict[str, Any], attempt: dict[str, Any]) -> None:
    metadata = session.get("metadata") or {}
    if (
        not _stripe_id(session).startswith("cs_") or session.get("mode") != "subscription"
        or _stripe_id(session.get("customer")) != attempt["customer_id"]
        or any(metadata.get(key) != value for key, value in _metadata(attempt).items())
        or (attempt.get("session_id") and _stripe_id(session) != attempt["session_id"])
        or session.get("expires_at") != attempt["expires_at"]
    ):
        raise _review("The saved checkout could not be matched to this project. Contact support before paying.")


def _session_result(session: dict[str, Any], attempt: dict[str, Any], now: datetime) -> dict[str, Any]:
    _verify_session(session, attempt)
    if session.get("status") == "complete":
        raise _pending("Checkout has already completed. Refresh Billing while the subscription is linked; contact support if it remains pending.")
    if session.get("status") != "open" or session["expires_at"] <= int(now.timestamp()):
        raise _pending("This checkout is no longer open. Refresh Billing to check its status before trying again.")
    checkout_url = _normalize(session.get("url"))
    parsed = urlparse(checkout_url)
    if parsed.scheme != "https" or parsed.netloc != "checkout.stripe.com":
        raise _unavailable()
    return {
        "session_id": session["id"], "checkout_url": checkout_url,
        "project_id": attempt["project_id"], "billing_interval": attempt["billing_interval"],
        "scheduled_start_at": datetime.fromtimestamp(attempt["scheduled_start_at"], UTC).isoformat(),
        "expires_at": session["expires_at"],
    }


def create_maintenance_checkout_session(
    *, user: dict[str, Any], project_id: str, billing_interval: str
) -> dict[str, Any]:
    if billing_interval not in {"monthly", "yearly"}:
        raise MaintenanceCheckoutError("maintenance_interval_invalid", "Choose monthly or annual maintenance.", 400)
    db = get_database()
    user_id = _normalize(user.get("_id") or user.get("id") or user.get("user_id"))
    owner = db["users"].find_one({"_id": {"$in": _id_candidates(user_id)}}) if user_id else None
    project = db["projects"].find_one({"_id": {"$in": _id_candidates(project_id)}})
    if not owner or not project or not _user_can_purchase_for_project(owner, project):
        raise MaintenanceCheckoutError("maintenance_project_forbidden", "Open a project you own or manage for billing before choosing maintenance.", 403)
    project_id = _normalize(project["_id"])
    collection = db["project_entitlements"]
    entitlement = collection.find_one({"project_id": {"$in": _id_candidates(project_id)}})
    now = _utcnow()
    purchased_at = _datetime((entitlement or {}).get("purchased_at"))
    package_code = normalize_package_code((entitlement or {}).get("package_code"))
    if (not entitlement or entitlement.get("status") != "active" or not purchased_at
            or purchased_at > now or not get_package(package_code)):
        raise _review("The paid project and purchase date need verification. Contact support before starting maintenance.")
    if entitlement.get("maintenance_stripe_subscription_id"):
        raise _pending("This project already has a maintenance subscription. Use the billing portal or contact support to change or restart it.")
    customer_id = _normalize(owner.get("stripe_customer_id"))
    if not customer_id.startswith("cus_"):
        raise _review("Your existing purchase needs its billing profile linked. Contact Tomb of Light support before paying for maintenance.")
    stored_customer = _normalize(entitlement.get("maintenance_stripe_customer_id"))
    if stored_customer and stored_customer != customer_id:
        raise _review("This project's billing profile belongs to another billing owner. Contact support before paying.")
    _require_stripe()
    customer = _stripe_call(stripe.Customer.retrieve, customer_id)
    metadata_user = _normalize((customer.get("metadata") or {}).get("user_id"))
    if customer.get("deleted") or _stripe_id(customer) != customer_id or (metadata_user and metadata_user != user_id):
        raise _review("Your stored billing profile could not be verified. Contact support before paying.")
    _ensure_no_existing_subscription(customer_id, project_id)
    price_id = _resolve_price_id(package_code, "month" if billing_interval == "monthly" else "year")
    scheduled_start = maintenance_scheduled_start_at(purchased_at)
    previous_attempt = entitlement.get("maintenance_checkout")
    attempt = previous_attempt if isinstance(previous_attempt, dict) else None
    if previous_attempt is not None and not attempt:
        raise _review("The previous checkout needs review. Contact support before starting another subscription.")
    if attempt:
        if any(attempt.get(key) != value for key, value in {
            "project_id": project_id, "user_id": user_id, "customer_id": customer_id,
        }.items()):
            raise _review("Another billing owner started checkout for this project. Contact support before paying.")
        if not attempt.get("attempt_id") or not isinstance(attempt.get("expires_at"), int):
            raise _review("The previous checkout needs review. Contact support before starting another subscription.")
        if attempt.get("session_id"):
            session = _stripe_call(stripe.checkout.Session.retrieve, attempt["session_id"])
            _verify_session(session, attempt)
            if session.get("status") == "expired":
                attempt = None
            else:
                if any(attempt.get(key) != value for key, value in {
                    "package_code": package_code, "billing_interval": billing_interval, "price_id": price_id,
                    "scheduled_start_at": int(scheduled_start.timestamp()),
                }.items()):
                    raise _pending("A different maintenance checkout is still open. Complete that checkout or wait for it to expire before choosing another plan.")
                return _session_result(session, attempt, now)
        else:
            if any(attempt.get(key) != value for key, value in {
                "package_code": package_code, "billing_interval": billing_interval, "price_id": price_id,
                "scheduled_start_at": int(scheduled_start.timestamp()),
            }.items()):
                raise _pending("A checkout request is still being verified. Retry the same plan or contact support before choosing another.")
            if attempt["expires_at"] - int(now.timestamp()) <= 30 * 60:
                raise _review("A previous checkout request could not be confirmed. Contact support before starting another subscription.")
    if attempt is None:
        # Stripe requires trial_end >=48h ahead. Reserve an extra hour for the
        # Checkout session so its completion cannot move the first charge early.
        if now < scheduled_start < now + timedelta(hours=49):
            raise MaintenanceCheckoutError(
                "maintenance_start_pending",
                f"Maintenance starts {scheduled_start.isoformat()}. Return on or after that time, or contact support; checkout is paused to prevent an early charge.",
            )
        attempt = {
            "attempt_id": uuid4().hex, "user_id": user_id, "project_id": project_id,
            "customer_id": customer_id, "package_code": package_code, "billing_interval": billing_interval,
            "price_id": price_id, "created_at": int(now.timestamp()),
            "expires_at": int((now + timedelta(hours=1)).timestamp()),
            "scheduled_start_at": int(scheduled_start.timestamp()),
            "trial_end": int(scheduled_start.timestamp()) if now < scheduled_start else None,
            "app_base": _public_app_base(),
        }
        claimed = collection.find_one_and_update(
            {"_id": entitlement["_id"], "maintenance_checkout": previous_attempt,
             "maintenance_stripe_subscription_id": entitlement.get("maintenance_stripe_subscription_id")},
            {"$set": {"maintenance_checkout": attempt}},
            return_document=ReturnDocument.AFTER,
        )
        if not claimed:
            raise _pending("Another maintenance checkout request is being processed. Retry shortly to resume it.")
    session = _stripe_call(stripe.checkout.Session.create, **_session_params(attempt))
    _verify_session(session, attempt)
    saved = collection.update_one(
        {"_id": entitlement["_id"], "maintenance_checkout.attempt_id": attempt["attempt_id"]},
        {"$set": {"maintenance_checkout.session_id": session["id"]}},
    )
    if not saved.matched_count:
        raise _pending("Checkout is being verified. Refresh Billing before trying again.")
    return _session_result(session, attempt, _utcnow())
