"""Admin endpoints. Auth — X-Admin-Api-Key header; never shipped to the
mobile app, used only from trusted admin tooling (support, promos,
compensations)."""

from fastapi import APIRouter, Header

from app.config import settings
from app.deps import DB
from app.errors import ApiError, not_found
from app.models import User
from app.schemas import AdminGrantCreditsRequest, AdminGrantCreditsResponse, CreditsResponse
from app.services import credits

router = APIRouter(prefix="/admin", tags=["Admin"])


def _require_admin(key: str | None) -> None:
    if key is None or key != settings.admin_api_key:
        raise ApiError(401, "UNAUTHORIZED", "Невалидный admin API key")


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
        raise not_found("Пользователь")
    await credits.grant(
        db, user.id, body.amount, "admin_adjustment",
        body.reason or "Начисление администратором",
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
