from __future__ import annotations

import re
from datetime import timezone
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.config import settings
from app.database import get_database
from app.dependencies.auth import get_current_user
from app.services.mint_record_service import build_mint_status
from app.services.order_service import get_orders_for_user
from app.services.poster_asset_service import render_v1_cover
from app.services.project_entitlement_service import get_project_entitlement
from app.services.public_manifest_service import get_public_manifest_for_mint_record
from app.services.r2_storage_service import read_minted_poster
from app.services.workspace_access_service import resolve_workspace_context

router = APIRouter(tags=["Asset Delivery"])


def _normalize(value: Any) -> str:
    return str(value or "").strip()


def _current_user_id(user: dict[str, Any]) -> str:
    raw_id = user.get("id") or user.get("_id") or user.get("user_id")
    if raw_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user id is missing.",
        )
    return str(raw_id)


def _project_for_request(
    current_user: dict[str, Any], project_id: str
) -> dict[str, Any]:
    try:
        context = resolve_workspace_context(current_user, project_id=project_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    project = context.get("project")
    if not isinstance(project, dict):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )
    return project


PAID_PACKAGE_ORDER_STATUSES = {
    "paid",
    "complete",
    "completed",
    "succeeded",
    "active",
    "fulfilled",
    "confirmed",
}


def _project_id_candidates(project_id: str) -> list[Any]:
    normalized_project_id = _normalize(project_id)
    if not normalized_project_id:
        return []
    candidates: list[Any] = [normalized_project_id]
    if ObjectId.is_valid(normalized_project_id):
        candidates.append(ObjectId(normalized_project_id))
    return candidates


def _is_paid_package_order(order: dict[str, Any] | None) -> bool:
    if not isinstance(order, dict):
        return False
    item_type = _normalize(order.get("item_type") or "package").lower()
    status_value = _normalize(order.get("status")).lower()
    return item_type == "package" and status_value in PAID_PACKAGE_ORDER_STATUSES


def _resolve_order_for_project(
    current_user: dict[str, Any], project_id: str
) -> dict[str, Any] | None:
    """Return the most recent paid order associated with this project, or None."""
    project_id_values = _project_id_candidates(project_id)
    db = get_database()
    if db is not None and project_id_values:
        cursor = db["orders"].find(
            {"project_id": {"$in": project_id_values}}
        ).sort("created_at", -1)
        for order_doc in cursor:
            if not _is_paid_package_order(order_doc):
                continue
            serialized = dict(order_doc)
            serialized.setdefault("id", str(order_doc.get("_id") or ""))
            serialized.setdefault(
                "project_id",
                _normalize(order_doc.get("project_id")),
            )
            return serialized

    # Fallback for legacy paid orders that were not linked to a project id.
    try:
        orders = get_orders_for_user(current_user)
    except Exception:
        return None

    normalized_project_id = _normalize(project_id)
    for order in orders:
        if not _is_paid_package_order(order):
            continue
        order_project_id = _normalize(order.get("project_id"))
        if order_project_id and order_project_id == normalized_project_id:
            return order

    for order in orders:
        if _is_paid_package_order(order):
            return order

    return None


@router.get("/projects/{project_id}/digital-collectible")
def get_digital_collectible_delivery(
    project_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Returns the full digital collectible delivery payload for a project.

    Combines project entitlement, order, and mint status data so the
    front-end delivery page can render all live details in one request.
    """
    project = _project_for_request(current_user, project_id)

    project_doc_id = _normalize(project.get("_id") or project.get("id"))
    project_name = _normalize(
        project.get("project_name") or project.get("name")
    ) or "Your Workspace"
    created_at = project.get("created_at")

    # --- Entitlement ---
    entitlement = get_project_entitlement(project_doc_id) or {}
    package_code = _normalize(
        entitlement.get("package_code") or project.get("package_code") or ""
    )
    package_name = _normalize(
        entitlement.get("package_name") or entitlement.get("resolved_package_name") or ""
    )
    package_lane = _normalize(
        entitlement.get("package_lane") or project.get("project_lane") or ""
    )
    entitlement_status = _normalize(entitlement.get("status") or "")
    delivered_at = entitlement.get("delivered_at")
    maintenance_plan = _normalize(entitlement.get("maintenance_plan") or "")

    # --- Order ---
    order = _resolve_order_for_project(current_user, project_doc_id)
    order_id = _normalize((order or {}).get("id") or (order or {}).get("_id") or "")
    order_status = _normalize((order or {}).get("status") or "")
    order_created_at = (order or {}).get("created_at")
    order_package_name = _normalize((order or {}).get("package_name") or "")

    if not package_name and order_package_name:
        package_name = order_package_name

    # --- Mint Status ---
    try:
        mint_data = build_mint_status(project_doc_id)
    except Exception:
        mint_data = {}

    mint_enabled = bool(mint_data.get("mint_enabled"))
    mint_current_status = _normalize(
        mint_data.get("current_status") or mint_data.get("canonical_status") or ""
    )
    latest = mint_data.get("latest") or {}
    mint_record_id = _normalize(latest.get("mint_record_id") or "")
    chain = _normalize(latest.get("chain") or "")
    contract_address = _normalize(latest.get("contract_address") or "")
    token_id = _normalize(latest.get("token_id") or "")
    tx_hash = _normalize(latest.get("tx_hash") or "")
    public_token_id = _normalize(latest.get("public_token_id") or "")
    wallet = _normalize(latest.get("wallet") or latest.get("customer_wallet") or "")
    metadata_uri = _normalize(latest.get("metadata_uri") or "")
    poster_image_uri_public = _normalize(latest.get("poster_image_uri_public") or "")
    minted_at = latest.get("minted_at")
    version_number = latest.get("version_number")
    token_type = _normalize(latest.get("token_type") or "")

    # Determine what files / actions are currently available.
    has_poster = bool(poster_image_uri_public)
    has_metadata = bool(metadata_uri)
    is_minted = mint_current_status == "minted"
    is_mint_pending = mint_enabled and mint_current_status in {
        "pending",
        "queued",
        "approved",
        "minting",
        "pending_approval",
        "draft",
    }

    def _fmt_datetime(dt: Any) -> str | None:
        if dt is None:
            return None
        try:
            if hasattr(dt, "isoformat"):
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.isoformat()
            return str(dt)
        except Exception:
            return str(dt)

    return {
        # Project
        "project_id": project_doc_id,
        "project_name": project_name,
        "project_created_at": _fmt_datetime(created_at),
        # Package / Entitlement
        "package_code": package_code,
        "package_name": package_name,
        "package_lane": package_lane,
        "entitlement_status": entitlement_status,
        "delivered_at": _fmt_datetime(delivered_at),
        "maintenance_plan": maintenance_plan,
        # Order
        "order_id": order_id,
        "order_status": order_status,
        "order_created_at": _fmt_datetime(order_created_at),
        # Mint / NFT / Legacy Anchor
        "mint_enabled": mint_enabled,
        "mint_status": mint_current_status,
        "mint_record_id": mint_record_id,
        "chain": chain,
        "contract_address": contract_address,
        "token_id": token_id,
        "tx_hash": tx_hash,
        "public_token_id": public_token_id,
        "wallet": wallet,
        # Backward-compatible alias for consumers still reading customer_wallet.
        "customer_wallet": wallet,
        "minted_at": _fmt_datetime(minted_at),
        "version_number": version_number,
        "token_type": token_type,
        # Downloadable asset URIs
        "metadata_uri": metadata_uri,
        "poster_image_uri_public": poster_image_uri_public,
        # Availability flags
        "has_poster": has_poster,
        "has_metadata": has_metadata,
        "is_minted": is_minted,
        "is_mint_pending": is_mint_pending,
    }


def _generated_cover(
    *, manifest: dict[str, Any], latest: dict[str, Any], token: str, filename: str,
) -> bytes | None:
    """Only reproduce approved, versioned SVG templates. Photos always use storage."""
    if not filename.endswith(".svg") or manifest.get("schema_version") != "tol-nft-1.0":
        return None
    data = manifest.get("payload")
    spec = data.get("tol") if isinstance(data, dict) else None
    if not isinstance(spec, dict):
        raise HTTPException(status_code=404, detail="Poster not available.")
    version = manifest.get("version_number")
    style = spec.get("poster_style")
    if (
        spec.get("schema_version") != manifest["schema_version"]
        or data.get("image") != manifest["poster_image_uri_public"]
        or style not in ("abstract_cover", "symbolic_cover")
        or type(version) is not int or version < 1
        or type(spec.get("version_number")) is not int or spec["version_number"] != version
        or type(latest.get("version_number")) is not int or latest["version_number"] != version
        or not re.fullmatch(r"TOL-[0-9]{4}-[A-Z0-9]{6}-V[0-9]{2,}", token)
        or not token.endswith(f"-{manifest['project_id'][-6:].upper()}-V{version:02d}")
        or filename != f"{token}-{style.replace('_', '-')}.svg"
    ):
        raise HTTPException(status_code=404, detail="Poster not available.")
    cover = render_v1_cover(
        style=style, version_number=version, public_token_id=token,
    ).encode("utf-8")
    if not cover or len(cover) > settings.upload_max_image_bytes:
        raise HTTPException(status_code=503, detail="Poster temporarily unavailable.")
    return cover


@router.get("/projects/{project_id}/delivery/poster")
def download_delivery_poster(
    project_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
    attachment: bool = False,
) -> Response:
    """
    Keep the public-safe preview redirect for existing clients. The download
    button requests an attachment so it never has to follow a cross-origin
    redirect with credentials.
    """
    project = _project_for_request(current_user, project_id)
    project_doc_id = _normalize(project.get("_id") or project.get("id"))

    try:
        mint_data = build_mint_status(project_doc_id)
    except Exception:
        mint_data = {}

    latest = mint_data.get("latest") or {}
    poster_url = _normalize(latest.get("poster_image_uri_public") or "")

    if not poster_url:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Poster image is not yet available for this project.",
        )

    if not attachment:
        return RedirectResponse(url=poster_url, status_code=302)

    # Resolve the approved manifest from the current record, never a client URL.
    token = _normalize(latest.get("public_token_id"))
    filename = poster_url.rsplit("/", 1)[-1]
    record_id = _normalize(latest.get("id"))
    if (
        mint_data.get("current_status") != "minted"
        or _normalize(latest.get("project_id")) != project_doc_id
        or not record_id
        or not token
        or poster_url != f"{settings.poster_base_url_clean}/{filename}"
    ):
        raise HTTPException(status_code=404, detail="Poster not available.")
    manifest = get_public_manifest_for_mint_record(record_id)
    if (
        not manifest
        or manifest.get("approval_status") != "approved"
        or manifest.get("project_id") != project_doc_id
        or manifest.get("mint_record_id") != record_id
        or manifest.get("public_token_id") != token
        or manifest.get("poster_image_uri_public") != poster_url
    ):
        raise HTTPException(status_code=404, detail="Poster not available.")
    payload = _generated_cover(manifest=manifest, latest=latest, token=token, filename=filename)
    if payload is not None:
        content_type = "image/svg+xml"
    else:
        try:
            payload, content_type = read_minted_poster(token=token, filename=filename)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Poster temporarily unavailable.") from exc
    return Response(
        content=payload,
        media_type=content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/projects/{project_id}/delivery/metadata")
def download_delivery_metadata(
    project_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> JSONResponse:
    """
    Returns the public metadata JSON for the digital collectible as a
    downloadable attachment.  Returns 404 when metadata is not yet available.
    """
    project = _project_for_request(current_user, project_id)
    project_doc_id = _normalize(project.get("_id") or project.get("id"))

    try:
        mint_data = build_mint_status(project_doc_id)
    except Exception:
        mint_data = {}

    latest = mint_data.get("latest") or {}
    metadata_uri = _normalize(latest.get("metadata_uri") or "")
    public_token_id = _normalize(latest.get("public_token_id") or "")

    if not metadata_uri:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Metadata record is not yet available for this project.",
        )

    # Build a safe filename from the public token ID or fall back to project id.
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", public_token_id or project_doc_id)
    filename = f"{safe_name}-metadata.json"

    # This attachment identifies the canonical public record without proxying it.
    content = {
        "metadata_uri": metadata_uri,
        "public_token_id": public_token_id,
        "project_id": project_doc_id,
    }

    return JSONResponse(
        content=content,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
