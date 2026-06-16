"""Admin endpoints. Auth — X-Admin-Api-Key header; never shipped to the
mobile app, used only from trusted admin tooling (support, promos,
compensations)."""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header

from app.config import settings
from app.deps import DB
from app.errors import ApiError, not_found
from app.models import User
from app.schemas import (
    AdminGrantCreditsRequest,
    AdminGrantCreditsResponse,
    AdminSetSubscriptionRequest,
    AdminSubscriptionResponse,
    CreditsResponse,
    SubscriptionResponse,
)
from app.services import credits

router = APIRouter(prefix="/admin", tags=["Admin"])


def _require_admin(key: str | None) -> None:
    if key is None or key != settings.admin_api_key:
        raise ApiError(401, "UNAUTHORIZED", "Invalid admin API key")


@router.post("/users/credits", response_model=AdminGrantCreditsResponse)
async def admin_grant_credits(
    body: AdminGrantCreditsRequest,
    db: DB,
    x_admin_api_key: str | None = Header(default=None, alias="X-Admin-Api-Key"),
):
    """Manual credit top-up for a user found by user_id."""
    _require_admin(x_admin_api_key)
    user = await db.get(User, body.user_id)
    if user is None:
        raise not_found("User")
    await credits.grant(
        db, user.id, body.amount, "admin_adjustment",
        body.reason or "Admin adjustment",
    )
    await db.commit()

    sub = await credits.get_subscription(db, user.id)
    balance, held = await credits.get_balance(db, user.id)
    return AdminGrantCreditsResponse(
        user_id=user.id,
        credits=CreditsResponse(
            balance=balance,
            held=held,
            available=balance - held,
            monthly_grant=credits.monthly_grant_for(sub.plan),
            grant_renews_at=sub.renew_at,
        ),
    )


@router.post("/users/subscription", response_model=AdminSubscriptionResponse)
async def admin_set_subscription(
    body: AdminSetSubscriptionRequest,
    db: DB,
    x_admin_api_key: str | None = Header(default=None, alias="X-Admin-Api-Key"),
):
    """Manually set a user's plan (promo / support / testing) without an Adapty
    purchase. plus/pro -> active until now + duration_days, optionally granting
    the plan's monthly credits; free -> downgrade."""
    _require_admin(x_admin_api_key)
    user = await db.get(User, body.user_id)
    if user is None:
        raise not_found("User")

    sub = await credits.get_subscription(db, user.id)
    if body.plan == "free":
        sub.plan = "free"
        sub.status = "expired"
        sub.renew_at = None
    else:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        sub.plan = body.plan
        sub.status = "active"
        sub.renew_at = now + timedelta(days=body.duration_days)
        if body.grant_credits:
            monthly = credits.monthly_grant_for(body.plan) or 0
            if monthly:
                await credits.grant(
                    db, user.id, monthly, "admin_subscription",
                    f"Admin {body.plan} subscription",
                )
    await db.commit()

    balance, held = await credits.get_balance(db, user.id)
    return AdminSubscriptionResponse(
        user_id=user.id,
        subscription=SubscriptionResponse(
            plan=sub.plan, status=sub.status, renew_at=sub.renew_at, premium_voices=sub.is_paid
        ),
        credits=CreditsResponse(
            balance=balance,
            held=held,
            available=balance - held,
            monthly_grant=credits.monthly_grant_for(sub.plan),
            grant_renews_at=sub.renew_at,
        ),
    )
