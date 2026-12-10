"""Paid provider usage: the price table, per-call rows, daily totals and
reconciliation of calls whose outcome the worker never saw.

A row is opened as soon as fal accepts a request (it may bill from then on) and
settled when the result is fetched. A row left pending — job timeout, restart,
network failure — is settled later by reconcile_once() from fal's queue status.
"""

import asyncio
import logging
import math
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionMaker
from app.models import ProviderUsage, utcnow

log = logging.getLogger("aivoice.costs")

FAL = "fal"
MAX_COST_PERIOD_DAYS = 92
RECONCILE_INTERVAL_SEC = 600
# longest job (dubbing) may legitimately poll for an hour
RECONCILE_AFTER = timedelta(minutes=70)
RECONCILE_GIVE_UP_AFTER = timedelta(hours=24)

_QUANTUM = Decimal("0.00000001")


@dataclass(frozen=True)
class Price:
    usd: Decimal
    per: int
    unit: str  # characters | minutes
    round_up: bool = False  # billed per started unit


# The only place provider prices live. Source: the model's page on fal.ai.
#   https://fal.ai/models/fal-ai/minimax/speech-02-turbo   "$0.06 per 1,000 characters"
#   https://fal.ai/models/fal-ai/elevenlabs/voice-changer  "$0.3 per minute"
#   https://fal.ai/models/fal-ai/elevenlabs/dubbing        "$0.6 per minute ... closest minute after rounding upwards"
# openrouter/router is billed per token of the routed LLM: its cost is taken from
# `usage.cost` of each response, not from this table.
FAL_PRICES: dict[str, Price] = {
    "fal-ai/minimax/speech-02-turbo": Price(Decimal("0.06"), 1000, "characters"),
    "fal-ai/elevenlabs/voice-changer": Price(Decimal("0.3"), 1, "minutes"),
    "fal-ai/elevenlabs/dubbing": Price(Decimal("0.6"), 1, "minutes", round_up=True),
}
USAGE_COSTED_MODELS = frozenset({"openrouter/router"})


def unit_for(model: str) -> str | None:
    if model in USAGE_COSTED_MODELS:
        return "tokens"
    price = FAL_PRICES.get(model)
    return price.unit if price else None


def units_for(model: str, *, characters: int = 0, seconds: float = 0) -> float | None:
    price = FAL_PRICES.get(model)
    if price is None:
        return None
    return float(characters) if price.unit == "characters" else seconds / 60


def cost_usd(model: str, units: float | None) -> Decimal | None:
    """USD cost of a successful call; None when the model has no known price."""
    price = FAL_PRICES.get(model)
    if price is None or units is None or units < 0:
        return None
    billed = Decimal(math.ceil(units)) if price.round_up else Decimal(repr(units))
    return (billed * price.usd / price.per).quantize(_QUANTUM)


def _result_cost(model: str, units: float | None, result: dict | None) -> tuple[Decimal | None, int | None]:
    """(cost, tokens) of a completed call from its result body."""
    if model not in USAGE_COSTED_MODELS:
        return cost_usd(model, units), None
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        # an error body without usage: only successful outputs are billed
        failed = isinstance(result, dict) and bool(result.get("error"))
        return (Decimal(0) if failed else None), None
    cost, tokens = usage.get("cost"), usage.get("total_tokens")
    return (
        Decimal(repr(cost)).quantize(_QUANTUM)
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None,
        tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else None,
    )


# ---------- attribution ----------

@dataclass(frozen=True)
class Scope:
    operation: str
    user_id: str | None = None
    render_job_id: str | None = None


usage_scope: ContextVar[Scope | None] = ContextVar("usage_scope", default=None)


# ---------- recording ----------

async def open_call(
    *, model: str, units: float | None, request_id: str | None,
    status_url: str | None, response_url: str | None,
) -> str | None:
    """Persist an accepted call. Accounting never breaks the call itself."""
    scope = usage_scope.get() or Scope("unknown")
    try:
        async with SessionMaker() as db:
            row = ProviderUsage(
                provider=FAL, model=model, operation=scope.operation,
                user_id=scope.user_id, render_job_id=scope.render_job_id,
                request_id=request_id, status_url=status_url, response_url=response_url,
                unit=unit_for(model), units=units, status="pending",
            )
            db.add(row)
            await db.commit()
            return row.id
    except Exception:
        log.exception("provider usage: failed to record call to %s", model)
        return None


async def _settle(usage_id: str | None, **values) -> None:
    if usage_id is None:
        return
    try:
        async with SessionMaker() as db:
            await db.execute(
                update(ProviderUsage)
                .where(ProviderUsage.id == usage_id, ProviderUsage.status == "pending")
                .values(settled_at=utcnow(), **values)
            )
            await db.commit()
    except Exception:
        log.exception("provider usage: failed to settle %s", usage_id)


def _reported(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


async def settle_ok(
    usage_id: str | None, model: str, units: float | None, result: dict | None,
    reported_units: str | None = None,
) -> None:
    cost, tokens = _result_cost(model, units, result)
    await _settle(
        usage_id, status="succeeded", cost_usd=cost, tokens=tokens,
        reported_units=_reported(reported_units),
    )


async def settle_failed(usage_id: str | None) -> None:
    """fal: "You pay only for successful outputs ... never charged for server
    errors" (https://fal.ai/docs/documentation/model-apis/pricing)."""
    await _settle(usage_id, status="failed", cost_usd=Decimal(0))


# ---------- reconciliation ----------

async def reconcile_once(api_key: str | None, now: datetime | None = None) -> int:
    """Settle calls left pending. Returns the number of rows settled."""
    now = now or utcnow()
    async with SessionMaker() as db:
        rows = list(
            (
                await db.execute(
                    select(ProviderUsage).where(
                        ProviderUsage.status == "pending",
                        ProviderUsage.created_at < now - RECONCILE_AFTER,
                    )
                )
            ).scalars()
        )
    settled = 0
    for row in rows:
        expired = row.created_at < now - RECONCILE_GIVE_UP_AFTER
        outcome = None
        if api_key and row.status_url and row.response_url:
            outcome = await _fetch_outcome(api_key, row.status_url, row.response_url)
        if outcome is None:
            if expired:
                # outcome can no longer be learned: stays unmeasured, never 0
                await _settle(row.id, status="unknown", cost_usd=None)
                settled += 1
            continue
        ok, result, reported = outcome
        if ok:
            await settle_ok(row.id, row.model, row.units, result, reported)
        else:
            await settle_failed(row.id)
        settled += 1
    return settled


async def _fetch_outcome(
    api_key: str, status_url: str, response_url: str
) -> tuple[bool, dict | None, str | None] | None:
    """(succeeded, result, billable-units header), or None while unknown."""
    headers = {"Authorization": f"Key {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            status = await client.get(status_url, headers=headers)
            if status.status_code >= 400:
                return None
            state = status.json().get("status")
            if state in ("FAILED", "CANCELLED", "ERROR"):
                return False, None, None
            if state != "COMPLETED":
                return None
            result = await client.get(response_url, headers=headers)
            if result.status_code >= 400:
                return False, None, None
            body = result.json()
            return True, body if isinstance(body, dict) else None, result.headers.get("x-fal-billable-units")
    except (httpx.HTTPError, ValueError):
        return None


async def reconcile_loop() -> None:
    from app.services import credentials

    while True:
        await asyncio.sleep(RECONCILE_INTERVAL_SEC)
        try:
            async with SessionMaker() as db:
                api_key = await credentials.resolve(db, credentials.FAL_API_KEY)
            settled = await reconcile_once(api_key or None)
            if settled:
                log.info("provider usage: reconciled %s calls", settled)
        except Exception:
            log.exception("provider usage reconciliation failed")


# ---------- reading ----------

class CostPeriodError(ValueError):
    pass


def parse_cost_period(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    if date_from is None or date_to is None:
        raise CostPeriodError("date_from and date_to are required")
    try:
        if len(date_from) != 10 or len(date_to) != 10:
            raise ValueError
        start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    except ValueError as exc:
        raise CostPeriodError("date_from and date_to must be YYYY-MM-DD") from exc
    if start > end:
        raise CostPeriodError("date_from must not be after date_to")
    if (end - start).days + 1 > MAX_COST_PERIOD_DAYS:
        raise CostPeriodError(f"period must not exceed {MAX_COST_PERIOD_DAYS} days")
    return start, end


def _all_or_null(column):
    """SUM over the group, NULL as soon as one row is unmeasured."""
    return case((func.count() == func.count(column), func.sum(column)))


async def daily(db: AsyncSession, date_from: date, date_to: date, limit: int, offset: int) -> dict:
    """One row per UTC day and provider. A call still awaiting its outcome has
    no row yet; it is dated by its submission once settled."""
    day = func.date(ProviderUsage.created_at).label("day")
    grouped = (
        select(
            day,
            ProviderUsage.provider.label("provider"),
            _all_or_null(ProviderUsage.cost_usd).label("spend_usd"),
            func.count().label("requests"),
            _all_or_null(ProviderUsage.tokens).label("tokens"),
        )
        .where(
            ProviderUsage.status != "pending",
            ProviderUsage.created_at >= datetime.combine(date_from, time.min),
            ProviderUsage.created_at < datetime.combine(date_to + timedelta(days=1), time.min),
        )
        .group_by(day, ProviderUsage.provider)
    )
    total = (await db.execute(select(func.count()).select_from(grouped.subquery()))).scalar_one()
    rows = (
        await db.execute(grouped.order_by(day, ProviderUsage.provider).limit(limit).offset(offset))
    ).all()
    return {
        "total": int(total),
        "items": [
            {
                "date": str(row.day)[:10],
                "provider": row.provider,
                "spend_usd": None if row.spend_usd is None else float(row.spend_usd),
                "requests": int(row.requests),
                "tokens": None if row.tokens is None else float(row.tokens),
            }
            for row in rows
        ],
    }
