"""Product catalog: config products (.env / defaults) overlaid with `crm_products`.

The same effective catalog is published to the CRM and used to grant credits
when Adapty reports a purchase.
"""

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CrmProduct, utcnow
from app.services.crm_runtime import CrmBadRequest, CrmConflict, CrmNotFound, aware, check_version

PRODUCT_TOKENS_MAX = 1_000_000
SUBSCRIPTION = "subscription"
ONE_TIME = "one_time"


@dataclass(frozen=True)
class Product:
    product_id: str
    name: str
    purchase_kind: str
    plan: str | None  # plus | pro for subscriptions
    tokens: int
    archived: bool
    from_config: bool
    updated_at: datetime | None

    def item(self) -> dict:
        return {
            "product_id": self.product_id,
            "name": self.name,
            "price": None,
            "period": None,
            "purchase_kind": self.purchase_kind,
            "tokens": self.tokens,
            "avatar_tokens": None,
            "grantable": self.purchase_kind == SUBSCRIPTION,
            "archived": self.archived,
            "updated_at": aware(self.updated_at),
        }


def _config_products() -> dict[str, Product]:
    products: dict[str, Product] = {}
    for product_id, plan in settings.subscription_products.items():
        products[product_id] = Product(
            product_id, f"{plan.capitalize()} subscription", SUBSCRIPTION, plan,
            settings.plan_monthly_grant.get(plan, 0), False, True, None,
        )
    for product_id, amount in settings.credit_pack_products.items():
        products[product_id] = Product(
            product_id, f"Credit pack {amount}", ONE_TIME, None, amount, False, True, None,
        )
    return products


def _plan_for(product_id: str) -> str:
    """The app knows two paid tiers; a new subscription product is 'pro' only
    when its store identifier says so."""
    return "pro" if "pro" in re.split(r"[._\-]", product_id.lower()) else "plus"


def _merge(base: Product | None, row: CrmProduct) -> Product:
    if base is None:
        return Product(
            row.product_id, row.name or row.product_id, row.purchase_kind or ONE_TIME,
            row.plan, row.tokens or 0, row.archived, False, row.updated_at,
        )
    return Product(
        base.product_id, base.name, base.purchase_kind, base.plan,
        base.tokens if row.tokens is None else row.tokens,
        row.archived, True, row.updated_at,
    )


async def load(db: AsyncSession) -> dict[str, Product]:
    products = _config_products()
    for row in (await db.execute(select(CrmProduct).order_by(CrmProduct.product_id))).scalars():
        products[row.product_id] = _merge(products.get(row.product_id), row)
    return products


async def get(db: AsyncSession, product_id: str) -> Product | None:
    base = _config_products().get(product_id)
    row = await db.get(CrmProduct, product_id)
    if row is None:
        return base
    return _merge(base, row)


async def plan_grant(db: AsyncSession, plan: str, product_id: str | None = None) -> int | None:
    """Credits granted per period for a subscriber: by the product last applied,
    else by the first catalog subscription of the plan."""
    if plan == "free":
        return settings.plan_monthly_grant.get(plan)
    if product_id:
        product = await get(db, product_id)
        if product is not None and product.purchase_kind == SUBSCRIPTION:
            return product.tokens
    for product in (await load(db)).values():
        if product.purchase_kind == SUBSCRIPTION and product.plan == plan:
            return product.tokens
    return settings.plan_monthly_grant.get(plan)


def _check_tokens(tokens: int) -> None:
    if not 0 <= tokens <= PRODUCT_TOKENS_MAX:
        raise CrmBadRequest(f"tokens must be between 0 and {PRODUCT_TOKENS_MAX}")


async def create(
    db: AsyncSession, *, product_id: str, name: str, purchase_kind: str, tokens: int, actor: str | None
) -> dict:
    _check_tokens(tokens)
    if await get(db, product_id) is not None:
        raise CrmConflict("Product already exists")
    row = CrmProduct(
        product_id=product_id, name=name, purchase_kind=purchase_kind,
        plan=_plan_for(product_id) if purchase_kind == SUBSCRIPTION else None,
        tokens=tokens, archived=False, actor=(actor or "admin")[:255], updated_at=utcnow(),
    )
    db.add(row)
    await db.commit()
    return {**_merge(None, row).item(), "effective_after_seconds": 0}


async def update(
    db: AsyncSession, product_id: str, *, tokens: int | None, archived: bool | None,
    if_updated_at: datetime | None, actor: str | None,
) -> dict:
    base = _config_products().get(product_id)
    row = await db.get(CrmProduct, product_id)
    if base is None and row is None:
        raise CrmBadRequest("Unknown product")
    check_version(row.updated_at if row is not None else None, if_updated_at)
    if tokens is not None:
        _check_tokens(tokens)
    before = _merge(base, row) if row is not None else base
    changed = (tokens is not None and tokens != before.tokens) or (
        archived is not None and archived != before.archived
    )
    if changed:
        if row is None:
            row = CrmProduct(product_id=product_id, archived=False)
            db.add(row)
        if tokens is not None:
            row.tokens = tokens
        if archived is not None:
            row.archived = archived
        row.actor = (actor or "admin")[:255]
        row.updated_at = utcnow()
        await db.commit()
    after = _merge(base, row) if row is not None else base
    return {
        **after.item(),
        "previous_tokens": before.tokens,
        "changed": changed,
        "effective_after_seconds": 0,
    }


async def delete(db: AsyncSession, product_id: str) -> None:
    if product_id in _config_products():
        raise CrmBadRequest("Product is defined by the instance configuration and cannot be deleted")
    row = await db.get(CrmProduct, product_id)
    if row is None:
        raise CrmNotFound("Product not found")
    await db.delete(row)
    await db.commit()
