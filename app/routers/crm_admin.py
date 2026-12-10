"""Broad CRM Admin API (contract v1 + economics, settings, daily costs, credentials).

Prefix /v1/admin, auth X-Admin-Key (X-Admin-Api-Key is accepted too) with
ADMIN_API_KEY. Errors are {"detail": ...} — the CRM's envelope, not the mobile one.
"""

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.deps import DB
from app.routers.admin import admin_key_valid
from app.services import catalog, credentials, crm_runtime, crm_users, provider_costs
from app.services.crm_runtime import CrmBadRequest, CrmConflict, CrmNotFound


class CrmRoute(APIRoute):
    def get_route_handler(self) -> Callable[..., Any]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)
            except RequestValidationError as exc:
                errors = [
                    {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()
                ]
                return JSONResponse({"detail": jsonable_encoder(errors)}, 422)
            except CrmBadRequest as exc:
                return JSONResponse({"detail": str(exc)}, 400)
            except CrmNotFound as exc:
                return JSONResponse({"detail": str(exc)}, 404)
            except CrmConflict as exc:
                return JSONResponse({"detail": str(exc)}, 409)
            except credentials.CredentialUnavailable as exc:
                return JSONResponse({"detail": str(exc)}, 503)

        return handler


def require_crm_admin(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    x_admin_api_key: str | None = Header(default=None, alias="X-Admin-Api-Key"),
) -> None:
    if not admin_key_valid(x_admin_key, x_admin_api_key):
        raise HTTPException(401, detail="Invalid admin key")


router = APIRouter(
    prefix="/admin",
    route_class=CrmRoute,
    dependencies=[Depends(require_crm_admin)],
    include_in_schema=False,
)

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
Actor = Annotated[str | None, Header(alias="X-Admin-Actor", max_length=255)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TokensBody(Strict):
    amount: int = Field(ge=-1_000_000_000, le=1_000_000_000)


class SubscriptionBody(Strict):
    product_id: str = Field(min_length=1, max_length=255)
    expires_in_days: int = Field(gt=0, le=3660)
    grant_id: str = Field(min_length=1, max_length=255)


class ProductCreate(Strict):
    product_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    purchase_kind: Literal["subscription", "one_time"]
    tokens: int = Field(ge=0)
    avatar_tokens: int | None = None
    is_default: bool | None = None

    @field_validator("product_id")
    @classmethod
    def _no_whitespace(cls, value: str) -> str:
        if any(ch.isspace() for ch in value):
            raise ValueError("product_id must not contain whitespace")
        return value


class ProductPatch(Strict):
    tokens: int | None = Field(default=None, ge=0)
    avatar_tokens: int | None = None
    archived: bool | None = None
    is_default: bool | None = None
    if_updated_at: datetime | None = None


class TariffPatch(Strict):
    tokens: float = Field(ge=0)
    if_updated_at: datetime | None = None


class SettingPatch(Strict):
    value: Any = Field(...)
    if_updated_at: datetime | None = None


class CredentialPatch(Strict):
    value: str | None = Field(...)


def _reject_unsupported(body: ProductCreate | ProductPatch) -> None:
    if body.avatar_tokens is not None:
        raise CrmBadRequest("avatar_tokens is not supported by this service")
    if body.is_default is not None:
        raise CrmBadRequest("is_default is not supported by this service")


# ---------- users v1 ----------

@router.get("/users")
async def list_users(
    db: DB, limit: Limit = 50, offset: Offset = 0,
    search: Annotated[str | None, Query(max_length=255)] = None,
    date_from: Annotated[str | None, Query(max_length=40)] = None,
    date_to: Annotated[str | None, Query(max_length=40)] = None,
    is_paid: bool | None = None,
):
    return await crm_users.list_users(
        db, limit=limit, offset=offset, search=search,
        date_from=crm_users.parse_bound(date_from),
        date_to=crm_users.parse_bound(date_to, end=True),
        is_paid=is_paid,
    )


@router.get("/users/{user_id}")
async def get_user(user_id: str, db: DB):
    return await crm_users.get_user(db, user_id)


@router.get("/users/{user_id}/payments")
async def list_payments(user_id: str, db: DB, limit: Limit = 50, offset: Offset = 0):
    return await crm_users.list_payments(db, user_id, limit, offset)


@router.get("/users/{user_id}/requests")
async def list_requests(user_id: str, db: DB, limit: Limit = 50, offset: Offset = 0):
    return await crm_users.list_requests(db, user_id, limit, offset)


@router.get("/stats")
async def get_stats(
    db: DB,
    date_from: Annotated[str | None, Query(max_length=40)] = None,
    date_to: Annotated[str | None, Query(max_length=40)] = None,
):
    return await crm_users.stats(
        db, crm_users.parse_bound(date_from), crm_users.parse_bound(date_to, end=True)
    )


@router.post("/users/{user_id}/tokens")
async def adjust_tokens(user_id: str, body: TokensBody, db: DB):
    return await crm_users.adjust_tokens(db, user_id, body.amount)


@router.post("/users/{user_id}/subscription")
async def grant_subscription(user_id: str, body: SubscriptionBody, db: DB):
    return await crm_users.grant_subscription(db, user_id, **body.model_dump())


# ---------- economics ----------

@router.get("/capabilities")
async def capabilities():
    features = [
        "products.read", "products.write_tokens", "products.write_archived",
        "products.create", "products.delete",
        "pricing.read", "pricing.write_tokens",
        "settings.write", "requests.costs", "credentials.read",
    ]
    if credentials.encryption_configured():
        features.append("credentials.write")
    return {
        "contract_version": 1,
        "features": features,
        "limits": {
            "product_tokens_max": catalog.PRODUCT_TOKENS_MAX,
            "tariff_tokens_max": crm_runtime.TARIFF_TOKENS_MAX,
            "tariff_decimal_places": crm_runtime.TARIFF_DECIMAL_PLACES,
        },
        "cache_effective_after_seconds": 0,
    }


@router.get("/products")
async def list_products(db: DB, scope: Literal["grantable", "all"] = "grantable"):
    items = [product.item() for product in (await catalog.load(db)).values()]
    if scope == "grantable":
        items = [item for item in items if item["grantable"]]
    return {"items": items}


@router.post("/products", status_code=201)
async def create_product(body: ProductCreate, db: DB, actor: Actor = None):
    _reject_unsupported(body)
    return await catalog.create(
        db, product_id=body.product_id, name=body.name, purchase_kind=body.purchase_kind,
        tokens=body.tokens, actor=actor,
    )


@router.patch("/products/{product_id}")
async def update_product(product_id: str, body: ProductPatch, db: DB, actor: Actor = None):
    _reject_unsupported(body)
    if body.tokens is None and body.archived is None:
        raise CrmBadRequest("Provide tokens and/or archived")
    return await catalog.update(
        db, product_id, tokens=body.tokens, archived=body.archived,
        if_updated_at=body.if_updated_at, actor=actor,
    )


@router.delete("/products/{product_id}", status_code=204)
async def delete_product(product_id: str, db: DB):
    await catalog.delete(db, product_id)
    return Response(status_code=204)


@router.get("/pricing")
async def list_pricing(db: DB):
    return {"items": await crm_runtime.list_tariffs(db)}


@router.patch("/pricing/{tariff_id}")
async def update_pricing(tariff_id: str, body: TariffPatch, db: DB, actor: Actor = None):
    return await crm_runtime.update_tariff(db, tariff_id, body.tokens, body.if_updated_at, actor)


@router.get("/settings")
async def list_settings(db: DB):
    return {"items": await crm_runtime.list_settings(db)}


@router.patch("/settings/{setting_id}")
async def update_setting(setting_id: str, body: SettingPatch, db: DB, actor: Actor = None):
    return await crm_runtime.update_setting(db, setting_id, body.value, body.if_updated_at, actor)


# ---------- costs ----------

@router.get("/costs/daily")
async def daily_costs(
    db: DB,
    date_from: Annotated[str | None, Query(max_length=32)] = None,
    date_to: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
    offset: Offset = 0,
):
    try:
        start, end = provider_costs.parse_cost_period(date_from, date_to)
    except provider_costs.CostPeriodError as exc:
        raise CrmBadRequest(str(exc)) from exc
    return await provider_costs.daily(db, start, end, limit, offset)


# ---------- credentials ----------

@router.get("/credentials")
async def list_credentials(db: DB):
    return {"items": await credentials.describe(db)}


@router.patch("/credentials/{credential_id}")
async def update_credential(credential_id: str, body: CredentialPatch, db: DB):
    return await credentials.update(db, credential_id, body.value)
