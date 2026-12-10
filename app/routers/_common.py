"""Shared helpers for routers creating generation jobs."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError, not_found, premium_voice_required
from app.models import User, Voice
from app.services import credits, crm_runtime, ratelimit


async def get_voice_checked(
    db: AsyncSession, user: User, voice_id: str, feature: str | None = None
) -> Voice:
    """Active voice + premium gating + feature support."""
    voice = await db.get(Voice, voice_id)
    if voice is None or not voice.is_active:
        raise not_found("Voice")
    if feature and feature not in (voice.supported_features or []):
        raise ApiError(400, "VALIDATION_ERROR", "This voice does not support this feature")
    if voice.is_premium:
        sub = await credits.get_subscription(db, user.id)
        if not sub.is_paid:
            raise premium_voice_required()
    return voice


async def check_jobs_rate_limit(db: AsyncSession, user: User) -> None:
    """Global anti-abuse limit on job creation (free 30 / paid 300 per 24h)."""
    sub = await credits.get_subscription(db, user.id)
    rl_jobs_total = (await crm_runtime.effective_settings(db)).rl_jobs_total
    limit = rl_jobs_total[1] if sub.is_paid else rl_jobs_total[0]
    ratelimit.check("jobs_total", user.id, limit)


async def plan_limit(db: AsyncSession, user: User, free_paid: tuple[int, int]) -> int:
    sub = await credits.get_subscription(db, user.id)
    return free_paid[1] if sub.is_paid else free_paid[0]
