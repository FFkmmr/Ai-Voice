"""Credit economy: 1 credit = 1 second of generated audio (rounded up).

Lifecycle per job:
  create  -> hold row (negative, excluded from balance)
  success -> hold row converted to debit with the actual amount
  failure -> hold row converted to debit + compensating refund row (net 0)
"""

import math
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import insufficient_credits
from app.models import CreditLedger, Subscription
from app.services import catalog


def charge(seconds: float, rate: float = 1) -> int:
    """Credits for a duration at a tariff (credits per second); rate 0 = free."""
    if rate <= 0:
        return 0
    return max(1, math.ceil(math.ceil(seconds) * rate))


def estimate_tts_cost(text: str, rate: float = 1) -> int:
    return charge(len(text) / 15, rate)


def estimate_duration_cost(duration_sec: float, rate: float = 1) -> int:
    return charge(duration_sec, rate)


async def get_balance(db: AsyncSession, user_id: str) -> tuple[int, int]:
    """Returns (balance, held). balance excludes hold rows; held is the
    positive sum reserved by active holds."""
    balance = (
        await db.execute(
            select(func.coalesce(func.sum(CreditLedger.amount), 0)).where(
                CreditLedger.user_id == user_id, CreditLedger.type != "hold"
            )
        )
    ).scalar_one()
    held = (
        await db.execute(
            select(func.coalesce(func.sum(CreditLedger.amount), 0)).where(
                CreditLedger.user_id == user_id, CreditLedger.type == "hold"
            )
        )
    ).scalar_one()
    return int(balance), int(-held)


async def require_and_hold(
    db: AsyncSession, user_id: str, amount: int, job_id: str, description: str
) -> CreditLedger:
    """Validates available credits and reserves the estimate. Raises 402."""
    balance, held = await get_balance(db, user_id)
    available = balance - held
    if available < amount:
        raise insufficient_credits(required=amount, balance=available)
    hold = CreditLedger(
        user_id=user_id,
        type="hold",
        amount=-amount,
        source=f"job:{job_id}",
        description=description,
        render_job_id=job_id,
    )
    db.add(hold)
    return hold


async def _find_hold(db: AsyncSession, job_id: str) -> CreditLedger | None:
    return (
        await db.execute(
            select(CreditLedger).where(
                CreditLedger.render_job_id == job_id, CreditLedger.type == "hold"
            )
        )
    ).scalar_one_or_none()


async def settle_success(db: AsyncSession, job_id: str, actual_amount: int) -> int:
    """Converts the hold into a debit with the actual amount. Returns charged."""
    hold = await _find_hold(db, job_id)
    if hold is None:
        return 0
    hold.type = "debit"
    hold.amount = -actual_amount
    return actual_amount


async def settle_failure(db: AsyncSession, job_id: str) -> None:
    """Releases the hold: debit + compensating refund (net 0, audit-visible)."""
    hold = await _find_hold(db, job_id)
    if hold is None:
        return
    amount = -hold.amount
    hold.type = "debit"
    db.add(
        CreditLedger(
            user_id=hold.user_id,
            type="refund",
            amount=amount,
            source=hold.source,
            description="Refund for failed generation",
            render_job_id=job_id,
        )
    )


async def grant(
    db: AsyncSession, user_id: str, amount: int, source: str, description: str,
    entry_type: str = "grant",
) -> None:
    db.add(
        CreditLedger(
            user_id=user_id, type=entry_type, amount=amount,
            source=source, description=description,
        )
    )


async def get_subscription(db: AsyncSession, user_id: str) -> Subscription:
    sub = (
        await db.execute(select(Subscription).where(Subscription.user_id == user_id))
    ).scalar_one_or_none()
    if sub is None:  # should not happen — created on signup
        sub = Subscription(user_id=user_id)
        db.add(sub)
        await db.flush()
    # lazily expire a lapsed paid plan (active or canceled-but-still-in-period)
    if sub.plan != "free" and sub.renew_at and sub.renew_at < datetime.now(timezone.utc).replace(tzinfo=None):
        if sub.status in ("active", "grace_period"):
            sub.status = "expired"
            sub.plan = "free"
    return sub


async def monthly_grant(db: AsyncSession, sub: Subscription) -> int | None:
    return await catalog.plan_grant(db, sub.plan, sub.product_id)


async def apply_product(
    db: AsyncSession,
    user_id: str,
    product_id: str,
    *,
    expires_at: datetime | None,
    original_transaction_id: str | None = None,
) -> bool:
    """Applies a purchased product: subscription -> plan + its credits,
    credit pack -> purchase entry. Returns False for unknown products.
    Idempotency is the caller's responsibility (ProcessedTransaction)."""
    product = await catalog.get(db, product_id)
    if product is None:
        return False
    if product.purchase_kind == catalog.SUBSCRIPTION:
        plan = product.plan or "plus"
        sub = await get_subscription(db, user_id)
        sub.plan = plan
        sub.status = "active"
        sub.product_id = product_id
        if original_transaction_id:
            sub.original_transaction_id = original_transaction_id
        sub.renew_at = expires_at
        await grant(
            db, user_id, product.tokens, "subscription_renewal", f"Monthly {plan.capitalize()} credits"
        )
        return True
    await grant(
        db, user_id, product.tokens, f"credit_pack_{product.tokens}", f"Credit pack +{product.tokens}",
        entry_type="purchase",
    )
    return True
