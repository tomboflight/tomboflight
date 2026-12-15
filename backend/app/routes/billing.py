from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field, StrictBool, StrictInt

from app.dependencies.auth import _get_token_from_request, bearer_scheme, get_current_user, is_customer_account
from app.services import guided_checkout_service as guided
from app.schemas.billing import (
    BillingConfigResponse,
    BillingOverviewResponse,
    BillingPortalSessionResponse,
    PaymentMethodActionResponse,
    SetupIntentResponse,
    build_payment_method_summary,
    build_subscription_summary,
)
from app.services.billing_service import (
    create_billing_portal_session_for_user,
    create_setup_intent_for_user,
    detach_payment_method_for_user,
    get_billing_config,
    get_billing_overview,
    set_default_payment_method_for_user,
)
from app.services.maintenance_checkout_service import (
    MaintenanceCheckoutError,
    create_maintenance_checkout_session,
)

router = APIRouter(prefix="/billing", tags=["Billing"])


def _require_customer_billing(user: dict[str, Any]) -> None:
    if not is_customer_account(user):
        raise HTTPException(status_code=403, detail="Billing is available only in customer accounts.")


class BillingPortalRequest(BaseModel):
    return_url: str | None = Field(default=None, max_length=500)


class MaintenanceCheckoutRequest(BaseModel):
    billing_interval: Literal["monthly", "yearly"]


@router.post("/projects/{project_id}/maintenance-checkout")
def create_maintenance_checkout_route(
    project_id: str,
    payload: MaintenanceCheckoutRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    _require_customer_billing(current_user)
    try:
        return create_maintenance_checkout_session(
            user=current_user, project_id=project_id, billing_interval=payload.billing_interval,
        )
    except MaintenanceCheckoutError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "maintenance_provider_unavailable",
                "message": "Maintenance checkout is temporarily unavailable. Please retry shortly or contact support.",
            },
        ) from exc


@router.get("/config", response_model=BillingConfigResponse)
def billing_config_route(current_user: dict[str, Any] = Depends(get_current_user)):
    _require_customer_billing(current_user)
    return get_billing_config()


@router.get("/overview", response_model=BillingOverviewResponse)
def billing_overview_route(current_user: dict[str, Any] = Depends(get_current_user)):
    _require_customer_billing(current_user)
    try:
        payload = get_billing_overview(current_user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return BillingOverviewResponse(
        customer_id=payload.get("customer_id"),
        error_code=payload.get("error_code"),
        message=payload.get("message"),
        max_cards=int(payload.get("max_cards") or 3),
        cards_on_file=int(payload.get("cards_on_file") or 0),
        can_add_card=bool(payload.get("can_add_card")),
        default_payment_method_id=payload.get("default_payment_method_id"),
        payment_methods=[
            build_payment_method_summary(
                item,
                default_payment_method_id=payload.get("default_payment_method_id"),
            )
            for item in payload.get("payment_methods") or []
        ],
        subscriptions=[
            build_subscription_summary(item)
            for item in payload.get("subscriptions") or []
        ],
    )


@router.post("/setup-intent", response_model=SetupIntentResponse)
def create_setup_intent_route(
    current_user: dict[str, Any] = Depends(get_current_user),
):
    _require_customer_billing(current_user)
    try:
        return create_setup_intent_for_user(current_user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post(
    "/payment-methods/{payment_method_id}/default",
    response_model=PaymentMethodActionResponse,
)
def set_default_payment_method_route(
    payment_method_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    _require_customer_billing(current_user)
    try:
        return set_default_payment_method_for_user(current_user, payment_method_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.delete(
    "/payment-methods/{payment_method_id}",
    response_model=PaymentMethodActionResponse,
)
def detach_payment_method_route(
    payment_method_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    _require_customer_billing(current_user)
    try:
        return detach_payment_method_for_user(current_user, payment_method_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/portal-session", response_model=BillingPortalSessionResponse)
def create_billing_portal_session_route(
    payload: BillingPortalRequest | None = None,
    current_user: dict[str, Any] = Depends(get_current_user),
):
    _require_customer_billing(current_user)
    try:
        return create_billing_portal_session_for_user(
            current_user,
            return_url=payload.return_url if payload else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


class GuidedCheckoutRequest(BaseModel, extra="forbid"):
    code: str = Field(pattern=r"^[a-z0-9_]{1,64}$")
    plan: Literal["monthly", "yearly"]
    email: EmailStr | None = None
    project_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{24}$")
    version: str = Field(max_length=16)
    due_cents: StrictInt
    renewal_cents: StrictInt
    accepted: StrictBool
    request_id: UUID


@router.get("/guided-checkout/{code}")
def guided_options(code: str):
    if not guided.enabled():
        raise HTTPException(status_code=404, detail="Checkout pilot is unavailable.")
    plans = guided.INTERVALS if code in guided.get_package_catalog() else (
        [code.rsplit("_", 1)[-1]] if code in guided.STORAGE else []
    )
    if not plans:
        raise HTTPException(status_code=404, detail="Unknown selection.")
    return {"options": [guided.quote(code, plan) for plan in plans]}


@router.post("/guided-checkout")
def guided_checkout(payload: GuidedCheckoutRequest, request: Request,
                    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)):
    token, _ = _get_token_from_request(request, credentials)
    user = get_current_user(request, credentials) if token else None
    if user:
        _require_customer_billing(user)
    try:
        return guided.create_checkout(payload, user)
    except MaintenanceCheckoutError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Check the project and billing information.") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Unable to verify checkout. Try again shortly.") from exc
