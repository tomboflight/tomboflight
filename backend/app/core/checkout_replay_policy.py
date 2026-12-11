"""Privacy-minimized, non-expiring retirement markers for Stripe fulfillment.

Only digests of retired Checkout Session / PaymentIntent identifiers belong
in the private runtime configuration. Never commit actual production values.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

_CONFIG_NAME = "STRIPE_RETIRED_PAYMENT_IDS_SHA256"
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")


class RetiredPaymentError(ValueError):
    """An intentionally retired payment is not eligible for fulfillment."""


def parse_retired_payment_digests(raw: str) -> frozenset[str]:
    """Reject malformed configuration rather than silently allowing a replay."""
    if not isinstance(raw, str):
        raise RuntimeError(f"{_CONFIG_NAME} must be a comma-separated string.")
    if not raw.strip():
        return frozenset()
    entries = [entry.strip() for entry in raw.split(",")]
    if any(not _DIGEST_PATTERN.fullmatch(entry) for entry in entries):
        raise RuntimeError(f"{_CONFIG_NAME} contains an invalid SHA-256 digest.")
    if len(set(entries)) != len(entries):
        raise RuntimeError(f"{_CONFIG_NAME} contains duplicate digests.")
    return frozenset(entries)


def is_retired_payment_id(value: Any) -> bool:
    # Import lazily so startup validation can import the pure parser.
    from app.config import settings

    digests = parse_retired_payment_digests(settings.stripe_retired_payment_ids_sha256)
    if isinstance(value, dict):
        value = value.get("id")
    if not isinstance(value, str) or not value.strip():
        return False
    if settings.is_production_environment and not digests:
        # Keep authentication and non-payment operations available, but never
        # silently accept a payment identity when production lost its registry.
        raise RuntimeError(f"{_CONFIG_NAME} must be configured before production payment fulfillment.")
    digest = hashlib.sha256(value.strip().encode("utf-8")).hexdigest()
    return digest in digests


def checkout_is_retired(payload: dict[str, Any]) -> bool:
    return is_retired_payment_id(payload.get("id")) or is_retired_payment_id(
        payload.get("payment_intent")
    )


def require_checkout_not_retired(value: Any) -> None:
    if is_retired_payment_id(value):
        raise RetiredPaymentError("This historical checkout is no longer eligible for fulfillment.")


def require_checkout_payload_not_retired(payload: dict[str, Any]) -> None:
    if checkout_is_retired(payload):
        raise RetiredPaymentError("This historical checkout is no longer eligible for fulfillment.")
