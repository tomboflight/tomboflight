"""Storage disclosures, purchase eligibility and byte limits for the six recurring rates."""
from pathlib import Path
import re

import pytest
from fastapi import HTTPException

from app.core.package_catalog import (
    get_addon, get_addon_catalog, get_package_catalog, get_public_package_catalog,
)
from app.dependencies.auth import enforce_limit
from app.services.entitlement_service import can_purchase_addon, resolve_project_entitlements
from app.services.order_service import _match_addon_code_from_product


LIMITS = {
    "legacy_snapshot": (1, [10]),
    "legacy_portrait_intro": (2, [10]),
    "digital_legacy_portrait": (5, [10]),
    "household_foundation": (10, [10, 25]),
    "heirloom_legacy_tree": (25, [10, 25]),
    "legacy_plus": (50, [10, 25, 50]),
    "family_estate_concierge": (100, [10, 25, 50]),
    "command_structure_network": (25, [10, 25, 50]),
}
SKU = {10: "extra_storage_10gb", 25: "vault_expansion_25gb", 50: "vault_expansion_50gb"}


def check_limit(resolved, expected_gb):
    assert resolved["max_storage_gb"] == expected_gb
    context = {"resolved_entitlements": resolved}
    limit = expected_gb * 1024**3
    for value in (limit - 1, limit):
        enforce_limit("vault_storage_bytes", value, context=context)
    with pytest.raises(HTTPException) as exc:
        enforce_limit("vault_storage_bytes", limit + 1, context=context)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("plan", LIMITS)
def test_storage_disclosure_matches_entitlement(plan):
    gb, _ = LIMITS[plan]
    html = (Path(__file__).resolve().parents[2] / "pricing.html").read_text(encoding="utf-8")
    page = re.findall(r'<dt>Storage</dt><dd>([0-9.]+)GB.*?data-payment-link="([^"]+)"', html, re.S)
    assert len(page) == len(LIMITS)
    assert {k: float(v) for v, k in page}[plan] == gb
    assert get_package_catalog()[plan]["max_storage_gb"] == gb
    public = {pkg["package_code"]: pkg for pkg in get_public_package_catalog()}
    assert public[plan]["max_storage_gb"] == gb
    assert "extra_storage" not in public[plan]["allowed_addons"]
    assert not can_purchase_addon(plan, "extra-storage")
    check_limit(resolve_project_entitlements(plan), gb)


@pytest.mark.parametrize("plan", LIMITS)
@pytest.mark.parametrize("extra", SKU)
@pytest.mark.parametrize("period", ["monthly", "yearly"])
def test_storage_compatibility_and_idempotence(plan, extra, period):
    base, allowed = LIMITS[plan]
    code = SKU[extra] + "_" + period
    assert get_addon(code)["entitlement_effects"]["max_storage_gb_delta"] == extra
    assert can_purchase_addon(plan, code) == (extra in allowed)
    assert (code in get_package_catalog()[plan]["allowed_addons"]) == (extra in allowed)
    expected = base + (extra if extra in allowed else 0)
    resolved = resolve_project_entitlements(plan, [code, code])
    assert resolved == resolve_project_entitlements(plan, [code])
    check_limit(resolved, expected)
    assert resolved["active_addons"] == ([code] if extra in allowed else [])


def test_retired_storage_can_be_read_but_cannot_be_matched_for_sale():
    assert "extra_storage" not in get_addon_catalog()
    assert not _match_addon_code_from_product(raw_code="extra_storage", product_name="Extra Storage")
    assert not _match_addon_code_from_product(raw_code="", product_name="Add-On — Extra Storage")
    check_limit(resolve_project_entitlements("legacy_snapshot", ["extra_storage"]), 11)
    check_limit(resolve_project_entitlements("heirloom_legacy_tree", ["extra_storage"]), 25)
