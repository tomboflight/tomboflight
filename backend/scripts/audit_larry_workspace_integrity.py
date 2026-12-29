"""Read-only Legacy Plus household workspace audit.

Supply MONGO_URI (with read-only credentials), MONGO_DB_NAME and
WORKSPACE_AUDIT_TARGET_JSON through a private environment. The JSON object
must contain email, project_id, family_root_id, household_id and intake_id
as non-empty strings. There are no default accounts, projects or databases.
Do not commit configuration, print raw documents, or pass credentials on the
command line. This check reads metadata only and never invokes repair services.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

from bson import ObjectId
from pymongo import MongoClient
from pymongo.errors import OperationFailure

EXPECTED_PACKAGE_CODE = "legacy_plus"
EXPECTED_LANE = "household"
EXPECTED_ROLE = "customer"

REQUIRED_ENTITLEMENTS_TRUE = [
    "can_build_household",
    "can_build_family_tree",
    "can_upload_portraits",
    "can_upload_verification_docs",
    "can_use_viewer",
    "can_use_narration",
    "can_use_lineage_certificate",
    "can_open_family_intake",
    "can_use_link_keys",
    "can_manage_link_keys",
]

# ---------------------------------------------------------------------------
# Result tracking
# ---------------------------------------------------------------------------

_results: list[dict[str, str]] = []


def _record(
    status: str,
    check: str,
    evidence: str,
    collection: str,
    suggested_fix: str = "",
) -> None:
    _results.append(
        {
            "STATUS": status,
            "CHECK": check,
            "EVIDENCE": evidence,
            "COLLECTION / FILE": collection,
            "SUGGESTED FIX": suggested_fix,
        }
    )
    icon = {"PASS": "✅", "FAIL": "❌", "WARNING": "⚠️"}.get(status, "ℹ️")
    print(f"  {icon} [{status}] {check}")
    if status != "PASS":
        print(f"       Evidence: {evidence}")
        if suggested_fix:
            print(f"       Suggested fix: {suggested_fix}")


def _pass(check: str, evidence: str, collection: str) -> None:
    _record("PASS", check, evidence, collection)


def _fail(check: str, evidence: str, collection: str, suggested_fix: str = "") -> None:
    _record("FAIL", check, evidence, collection, suggested_fix)


def _warn(check: str, evidence: str, collection: str, suggested_fix: str = "") -> None:
    _record("WARNING", check, evidence, collection, suggested_fix)


# ---------------------------------------------------------------------------
# ObjectId / string helpers
# ---------------------------------------------------------------------------

def _str_id(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _normalize_package_code(doc: dict[str, Any]) -> str:
    """Extract and normalize package code from a document, handling slug variants."""
    raw = doc.get("package_code") or doc.get("package_slug") or ""
    return str(raw).replace("-", "_")


def _ids_match(a: Any, b: Any) -> bool:
    return _str_id(a) == _str_id(b) and _str_id(a) != ""


@dataclass(frozen=True, repr=False)
class Target:
    email: str
    project_id: str
    family_root_id: str
    household_id: str
    intake_id: str


def _configuration() -> tuple[str, str, Target]:
    uri = os.environ.get("MONGO_URI", "").strip()
    database = os.environ.get("MONGO_DB_NAME", "").strip()
    if not uri or not database or os.environ.get("DRY_RUN", "true").strip().lower() not in {"true", "1"}:
        raise ValueError("Missing database configuration or invalid read-only mode")
    values = json.loads(os.environ.get("WORKSPACE_AUDIT_TARGET_JSON", ""))
    if not isinstance(values, dict) or set(values) != set(Target.__annotations__):
        raise ValueError("Expected an explicit workspace target")
    if not all(isinstance(value, str) and value.strip() for value in values.values()):
        raise ValueError("Target values must be non-empty strings")
    values = {key: value.strip() for key, value in values.items()}
    values["email"] = values["email"].lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", values["email"]) or any(
        not re.fullmatch(r"[\w-]{1,128}", value) for key, value in values.items() if key != "email"
    ):
        raise ValueError("Invalid workspace target")
    return uri, database, Target(**values)


def _candidates(value: str) -> dict[str, list[Any]]:
    return {"$in": [value, ObjectId(value)] if ObjectId.is_valid(value) else [value]}


def _document_id(value: str) -> dict[str, Any]:
    return {"$or": [{"_id": _candidates(value)}, {"id": _candidates(value)}]}


def _one(db: Any, collection: str, query: dict, fields: str) -> dict | None:
    records = list(db[collection].find(query, dict.fromkeys(fields.split(), 1)).limit(2))
    if len(records) != 1:
        _fail(f"One matching record in {collection}", "Record is missing or ambiguous", collection)
        return None
    _pass(f"One matching record in {collection}", "Confirmed", collection)
    return records[0]


_OWNER_FIELDS = "owner_user_id owner_id user_id owner_email email"


def _matches_owner(record: dict, user: dict) -> bool:
    # An email match must never override another user's identifier.
    owner_ids = [record.get(key) for key in ("owner_user_id", "owner_id", "user_id") if record.get(key)]
    emails = [str(record[key]).strip().lower() for key in ("owner_email", "email") if record.get(key)]
    return bool(owner_ids or emails) and all(
        _ids_match(value, user.get("_id") or user.get("id")) for value in owner_ids
    ) and all(value == user["email"] for value in emails)


def audit_user(db: Any, target: Target) -> dict | None:
    flags = ("is_admin", "is_superadmin", "super_admin", "is_staff")
    user = _one(db, "users", {"email": target.email},
                "id email role access_tier billing_customer_id stripe_customer_id " + " ".join(flags))
    if user is None:
        return None
    role = user.get("role") or user.get("access_tier") or ""
    if role.lower() not in (EXPECTED_ROLE, "user") or any(user.get(flag) for flag in flags):
        _fail("Customer role without admin privileges", "Unexpected role or elevated access flag", "users")
        return None
    _pass("Customer role without admin privileges", "Confirmed", "users")
    return user


def audit_project(db: Any, target: Target, user: dict) -> dict | None:
    project = _one(db, "projects", _document_id(target.project_id),
                   "id household_id family_id intake_submission_id project_lane " + _OWNER_FIELDS)
    if project is None:
        return None
    if not _matches_owner(project, user):
        _fail("Project belongs to the selected user", "Owner mismatch or missing ownership", "projects")
        return None
    if not _ids_match(project.get("household_id"), target.household_id):
        _fail("Project household matches", "Household mismatch or missing household", "projects")
        return None
    if project.get("project_lane") and project["project_lane"] != EXPECTED_LANE:
        _fail("Household project lane", "Unexpected project lane", "projects")
        return None
    _pass("Project owner and household match", "Confirmed", "projects")
    return project


def audit_orders(db: Any, target: Target, user: dict) -> dict | None:
    fields = "project_id package_slug package_code status item_type " + _OWNER_FIELDS
    orders = db["orders"].find({"project_id": _candidates(target.project_id)},
                               dict.fromkeys(fields.split(), 1)).sort("created_at", -1)
    paid = [
        order for order in orders
        if str(order.get("status")).lower() in {"paid", "complete", "completed", "succeeded"}
        and str(order.get("item_type") or "package").lower() == "package"
        and _matches_owner(order, user)
    ]
    if not paid:
        _fail("Paid package order for this project and owner", "No matching paid order", "orders")
        return None
    if sum(_normalize_package_code(order) == EXPECTED_PACKAGE_CODE for order in paid) > 1:
        _warn("Unique paid package order", "Multiple paid orders for the same package", "orders")
    if _normalize_package_code(paid[0]) != EXPECTED_PACKAGE_CODE:
        _fail("Latest paid package order is Legacy Plus", "Package mismatch", "orders")
    else:
        _pass("Latest paid package order is Legacy Plus", "Confirmed", "orders")
    return paid[0]


def audit_family(db: Any, target: Target, project: dict) -> bool:
    if not _ids_match(project.get("family_id"), target.family_root_id):
        _fail("Family root matches project", "Family link is missing or inconsistent", "projects")
        return False
    family = _one(db, "families", _document_id(target.family_root_id), "project_id")
    if family is None:
        return False
    if family.get("project_id") and not _ids_match(family["project_id"], target.project_id):
        _fail("Family belongs to the project", "Project mismatch", "families")
        return False
    _pass("Family root matches project", "Confirmed", "families")
    return True


def audit_entitlements(db: Any, target: Target) -> None:
    collection = "project_entitlements"
    flags = [*REQUIRED_ENTITLEMENTS_TRUE, "can_use_household_vault"]
    ent = _one(db, collection, {"project_id": _candidates(target.project_id), "status": "active"},
               "package_code package_slug package_lane resolved_entitlements " + " ".join(flags))
    if ent is None:
        return
    if _normalize_package_code(ent) != EXPECTED_PACKAGE_CODE or (
        ent.get("package_lane") and ent["package_lane"] != EXPECTED_LANE
    ):
        _fail("Legacy Plus household entitlement", "Package or lane mismatch", collection)
    else:
        _pass("Legacy Plus household entitlement", "Confirmed", collection)
    resolved = ent.get("resolved_entitlements", ent)
    if not isinstance(resolved, dict):
        _fail("Resolved entitlement flags", "Invalid entitlement format", collection)
        return
    for flag in flags:
        if resolved.get(flag) is True:
            _pass(f"Entitlement {flag} is true", "Confirmed", collection)
        elif resolved.get(flag) is False:
            _fail(f"Entitlement {flag} is true", "Disabled", collection)
        else:
            _warn(f"Entitlement {flag} present", "Missing or invalid flag", collection)


def audit_intake(db: Any, target: Target, user: dict, project: dict) -> None:
    if project.get("intake_submission_id") and not _ids_match(project["intake_submission_id"], target.intake_id):
        _fail("Project intake matches", "Intake mismatch", "projects")
        return
    intake = _one(db, "intake_submissions", _document_id(target.intake_id),
                  "project_id household_id family_root_id status review_status " + _OWNER_FIELDS)
    if intake is None:
        return
    if not _matches_owner(intake, user) or any(
        intake.get(field) and not _ids_match(intake[field], getattr(target, field))
        for field in ("project_id", "household_id", "family_root_id")
    ):
        _fail("Intake belongs to the workspace owner", "Owner or workspace mismatch", "intake_submissions")
        return
    status = intake.get("status") or intake.get("review_status") or ""
    if status.lower() in {"approved", "completed", "delivered", "active", "provisioned",
                          "build_ready", "in_production", "qa_review", "client_review"}:
        _pass("Intake approved or in progress", "Confirmed", "intake_submissions")
    else:
        _warn("Intake approved or in progress", "Check intake status", "intake_submissions")


def audit_members(db: Any, target: Target, user: dict) -> None:
    members = list(db["project_members"].find({"project_id": _candidates(target.project_id)},
                                             {"user_id": 1, "email": 1, "status": 1}))
    active = [m for m in members if (m.get("status") or "active").lower() in {"active", "accepted"}]
    _pass(f"Project members ({len(active)} active of {len(members)})", "Metadata only", "project_members")
    if not any(_matches_owner(m, user) for m in active):
        _warn("Active owner membership", "Check whether access relies on owner fallback", "project_members")


def audit_uploads(db: Any, target: Target) -> None:
    files = db["uploaded_files"].find({"project_id": _candidates(target.project_id)}, {"category": 1, "_id": 0})
    total = vault = 0
    for upload in files:
        total += 1
        if upload.get("category") in {"vault", "private_media", "household_vault"}:
            vault += 1
    _pass(f"Upload metadata ({vault} vault records of {total})", "File contents untested", "uploaded_files")


def audit_certificates(db: Any, target: Target) -> None:
    query = {"$or": [{"family_id": _candidates(target.family_root_id)}, {"project_id": _candidates(target.project_id)}]}
    certs = db["issued_certificates"].find(query, {"family_id": 1, "project_id": 1, "_id": 0})
    count = sum(1 for cert in certs if
                (not cert.get("project_id") or _ids_match(cert["project_id"], target.project_id)) and
                (not cert.get("family_id") or _ids_match(cert["family_id"], target.family_root_id)))
    _pass(f"Certificate count ({count})", "Metadata only", "issued_certificates")


def audit_billing(user: dict) -> None:
    if user.get("billing_customer_id") or user.get("stripe_customer_id"):
        _pass("Billing profile reference exists", "Provider untested", "users")
    else:
        _warn("Billing profile reference exists", "Profile may be created at first setup", "users")


def audit_objectid_string_risks(project: dict, order: dict | None) -> None:
    if order is not None:
        if _ids_match(order.get("project_id"), project.get("_id") or project.get("id")):
            _pass("Order project_id matches project._id", "Confirmed", "orders")
        else:
            _warn("Order project_id matches project._id", "Check legacy identifier aliases", "orders")


def audit_viewer_manifest(db: Any, target: Target) -> None:
    try:
        manifests = db["viewer_manifests"].find({"project_id": _candidates(target.project_id)}, {"_id": 1})
        count = sum(1 for _ in manifests)
    except OperationFailure as exc:
        if exc.code not in {13, 26}:  # Unauthorized or NamespaceNotFound
            raise
        _warn("Optional viewer manifests", "Collection unavailable or inaccessible", "viewer_manifests")
        return
    _pass(f"Stored viewer manifests ({count})", "Live viewer untested", "viewer_manifests")


def _audit(db: Any, target: Target) -> None:
    user = audit_user(db, target)
    if user is None:
        return
    project = audit_project(db, target, user)
    if project is None:
        return
    order = audit_orders(db, target, user)
    if audit_family(db, target, project):
        audit_certificates(db, target)
    audit_entitlements(db, target)
    audit_intake(db, target, user, project)
    audit_members(db, target, user)
    audit_uploads(db, target)
    audit_billing(user)
    audit_objectid_string_risks(project, order)
    audit_viewer_manifest(db, target)


def main() -> int:
    _results.clear()
    print("Tomb of Light workspace integrity audit (read-only, metadata only)")
    try:
        uri, database, target = _configuration()
    except (ValueError, TypeError):
        print("Provide MONGO_URI, MONGO_DB_NAME and valid WORKSPACE_AUDIT_TARGET_JSON in read-only mode.")
        return 1
    try:
        with MongoClient(uri, serverSelectionTimeoutMS=10000, retryWrites=False) as client:
            _audit(client[database], target)
    except Exception:
        # Driver errors can include credentials, identifiers or query values.
        print("Unable to complete the read-only audit. Check the connection, access and record format privately.")
        return 1
    failures = sum(row["STATUS"] == "FAIL" for row in _results)
    warnings = sum(row["STATUS"] == "WARNING" for row in _results)
    print(f"Checks {len(_results)} | Failures {failures} | Warnings {warnings}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
