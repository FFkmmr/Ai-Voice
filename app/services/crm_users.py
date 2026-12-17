"""Users, wallet, payments and request history as the Broad CRM reads them."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import case, exists, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CreditLedger,
    CrmSubscriptionGrant,
    ProcessedTransaction,
    ProviderUsage,
    RenderJob,
    Subscription,
    User,
    utcnow,
)
from app.services import catalog, cloudpayments, credits
from app.services.crm_runtime import CrmBadRequest, CrmConflict, CrmNotFound, aware

PURCHASE = "purchase"
RENEWAL_EVENT = "subscription_renewed"
# job types that call the paid provider
PROVIDER_JOB_TYPES = frozenset(
    {"tts", "tts_preview", "block_render", "pronunciation_preview", "voice_change", "dubbing"}
)
PROMPT_PREVIEW_MAX = 200


def parse_bound(value: str | None, *, end: bool = False) -> datetime | None:
    """ISO date or datetime -> naive UTC; a date-only upper bound includes its day."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CrmBadRequest("Invalid date") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    if end and len(text) == 10:
        parsed += timedelta(days=1) - timedelta(microseconds=1)
    return parsed


def _sub_active(sub: Subscription | None, now: datetime) -> bool:
    return (
        sub is not None
        and sub.is_paid
        and (sub.renew_at is None or sub.renew_at >= now)
    )


def _plan_id(sub: Subscription | None, products: dict[str, catalog.Product], now: datetime) -> str | None:
    if not _sub_active(sub, now):
        return None
    if sub.product_id:
        return sub.product_id
    return next(
        (p.product_id for p in products.values()
         if p.purchase_kind == catalog.SUBSCRIPTION and p.plan == sub.plan),
        None,
    )


def _paid_exists():
    return exists().where(
        ProcessedTransaction.user_id == User.id, ProcessedTransaction.kind == PURCHASE
    )


def _user_filters(search: str | None, date_from: datetime | None, date_to: datetime | None,
                  is_paid: bool | None = None) -> list:
    filters = []
    if search and search.strip():
        pattern = f"%{search.strip().lower()}%"
        filters.append(or_(func.lower(User.id).like(pattern), func.lower(User.email).like(pattern)))
    if date_from is not None:
        filters.append(User.created_at >= date_from)
    if date_to is not None:
        filters.append(User.created_at <= date_to)
    if is_paid is not None:
        filters.append(_paid_exists() if is_paid else ~_paid_exists())
    return filters


async def _balances(db: AsyncSession, user_ids: list[str]) -> dict[str, int]:
    rows = await db.execute(
        select(CreditLedger.user_id, func.sum(CreditLedger.amount))
        .where(CreditLedger.user_id.in_(user_ids), CreditLedger.type != "hold")
        .group_by(CreditLedger.user_id)
    )
    return {user_id: int(total or 0) for user_id, total in rows}


async def list_users(
    db: AsyncSession, *, limit: int, offset: int, search: str | None,
    date_from: datetime | None, date_to: datetime | None, is_paid: bool | None,
) -> dict:
    filters = _user_filters(search, date_from, date_to, is_paid)
    total = (await db.execute(select(func.count(User.id)).where(*filters))).scalar_one()
    users = list(
        (
            await db.execute(
                select(User).where(*filters)
                .order_by(User.created_at.desc(), User.id).limit(limit).offset(offset)
            )
        ).scalars()
    )
    ids = [u.id for u in users]
    balances = await _balances(db, ids) if ids else {}
    payments = {
        user_id: (int(count), int(renewals or 0))
        for user_id, count, renewals in await db.execute(
            select(
                ProcessedTransaction.user_id,
                func.count(),
                func.sum(case((ProcessedTransaction.event_type == RENEWAL_EVENT, 1), else_=0)),
            )
            .where(ProcessedTransaction.user_id.in_(ids), ProcessedTransaction.kind == PURCHASE)
            .group_by(ProcessedTransaction.user_id)
        )
    } if ids else {}
    subs = {
        s.user_id: s
        for s in (await db.execute(select(Subscription).where(Subscription.user_id.in_(ids)))).scalars()
    } if ids else {}
    products = await catalog.load(db)
    now = utcnow()
    items = []
    for user in users:
        sub = subs.get(user.id)
        count, renewals = payments.get(user.id, (0, 0))
        active = _sub_active(sub, now)
        items.append({
            "id": user.id,
            "external_id": user.email,
            "is_paid": count > 0,
            "payments_count": count,
            "renewals_count": renewals,
            "tokens": balances.get(user.id, 0),
            "subscription_active": active,
            "subscription_expires_at": aware(sub.renew_at) if active else None,
            "plan_id": _plan_id(sub, products, now),
            "registered_at": aware(user.created_at),
        })
    return {"total": int(total), "items": items}


async def stats(db: AsyncSession, date_from: datetime | None, date_to: datetime | None) -> dict:
    filters = _user_filters(None, date_from, date_to)
    users_total = (await db.execute(select(func.count(User.id)).where(*filters))).scalar_one()
    paid_users = (
        await db.execute(select(func.count(User.id)).where(*filters, _paid_exists()))
    ).scalar_one()
    payments_sum = (
        await db.execute(
            select(func.sum(ProcessedTransaction.price_usd))
            .join(User, User.id == ProcessedTransaction.user_id)
            .where(*filters, ProcessedTransaction.kind == PURCHASE)
        )
    ).scalar_one()
    return {
        "users_total": int(users_total),
        "paid_users": int(paid_users),
        "payments_sum_usd": float(payments_sum or 0),
    }


async def _require_user(db: AsyncSession, user_id: str, lock: bool = False) -> User:
    stmt = select(User).where(User.id == user_id)
    user = (await db.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if user is None:
        raise CrmNotFound("User not found")
    return user


def _card_payment():
    """CloudPayments payments: RUB, no USD price; outside USD revenue and its completeness."""
    return ProcessedTransaction.event_type.in_(cloudpayments.PAYMENT_EVENTS)


async def _revenue(db: AsyncSession, user_id: str) -> dict | None:
    """None as soon as a part of the sum is unknown: a partial total is not a total."""
    purchases, card, priced, income = (
        await db.execute(
            select(func.count(), func.sum(case((_card_payment(), 1), else_=0)),
                   func.count(ProcessedTransaction.price_usd), func.sum(ProcessedTransaction.price_usd))
            .where(ProcessedTransaction.user_id == user_id, ProcessedTransaction.kind == PURCHASE)
        )
    ).one()
    purchases -= int(card or 0)
    untracked = (
        await db.execute(
            select(func.count(RenderJob.id)).where(
                RenderJob.user_id == user_id,
                RenderJob.cost_tracked.is_(False),
                RenderJob.job_type.in_(PROVIDER_JOB_TYPES),
            )
        )
    ).scalar_one()
    by_provider = (
        await db.execute(
            select(ProviderUsage.provider, func.count(), func.count(ProviderUsage.cost_usd),
                   func.sum(ProviderUsage.cost_usd))
            .where(ProviderUsage.user_id == user_id)
            .group_by(ProviderUsage.provider)
        )
    ).all()
    if purchases != priced or untracked or any(calls != costed for _, calls, costed, _ in by_provider):
        return None
    providers = {provider: float(total or 0) for provider, _, _, total in by_provider}
    return {
        "income_usd": float(income or 0),
        "api_cost_usd": sum(providers.values()),
        "providers": providers,
    }


async def get_user(db: AsyncSession, user_id: str) -> dict:
    user = await _require_user(db, user_id)
    sub = (
        await db.execute(select(Subscription).where(Subscription.user_id == user.id))
    ).scalar_one_or_none()
    credited, spent = (
        await db.execute(
            select(
                func.sum(case((CreditLedger.type.in_(("grant", "purchase")), CreditLedger.amount), else_=0)),
                func.sum(case((CreditLedger.type.in_(("debit", "refund", "expire")), CreditLedger.amount), else_=0)),
            ).where(CreditLedger.user_id == user.id)
        )
    ).one()
    credited, spent = int(credited or 0), -int(spent or 0)
    last = (
        await db.execute(
            select(ProcessedTransaction.created_at, ProcessedTransaction.event_type)
            .where(ProcessedTransaction.user_id == user.id, ProcessedTransaction.kind == PURCHASE)
            .order_by(ProcessedTransaction.created_at.desc(), ProcessedTransaction.transaction_id.desc())
            .limit(1)
        )
    ).first()
    last_payment = last[0] if last else None
    last_method = (
        None if last is None
        else "cloudpayments" if last[1] in cloudpayments.PAYMENT_EVENTS
        else "adapty"
    )
    products = await catalog.load(db)
    now = utcnow()
    active = _sub_active(sub, now)
    plan_id = _plan_id(sub, products, now)
    product = products.get(plan_id) if plan_id else None
    return {
        "id": user.id,
        "external_id": user.email,
        "registered_at": aware(user.created_at),
        "balance": {"tokens": credited - spent, "credited_total": credited, "spent_total": spent},
        "subscription": {
            "plan_id": plan_id,
            "plan_name": product.name if product else (sub.plan.capitalize() if active else None),
            "price": None,
            "active": active,
            "expires_at": aware(sub.renew_at) if active else None,
            "last_payment_at": aware(last_payment),
            "last_payment_method": last_method,
        },
        "revenue": await _revenue(db, user.id),
        "media_stats": None,
    }


async def list_payments(db: AsyncSession, user_id: str, limit: int, offset: int) -> dict:
    await _require_user(db, user_id)
    where = (ProcessedTransaction.user_id == user_id, ProcessedTransaction.kind == PURCHASE)
    total = (await db.execute(select(func.count()).select_from(ProcessedTransaction).where(*where))).scalar_one()
    rows = (
        await db.execute(
            select(ProcessedTransaction).where(*where)
            .order_by(ProcessedTransaction.created_at.desc(), ProcessedTransaction.transaction_id)
            .limit(limit).offset(offset)
        )
    ).scalars()
    products = await catalog.load(db)
    return {"total": int(total), "items": [_payment_item(row, products) for row in rows]}


def _payment_item(row: ProcessedTransaction, products: dict[str, catalog.Product]) -> dict:
    title = products[row.product_id].name if row.product_id in products else row.product_id
    if row.event_type in cloudpayments.PAYMENT_EVENTS:
        # card payment: the amount actually charged, in its own currency (RUB)
        known = row.price_local is not None and row.currency is not None
        return {
            "title": title,
            "description": f"CloudPayments · {row.product_id}",
            "amount": float(row.price_local) if known else None,
            "currency": row.currency if known else None,
            "status": "success",
            "occurred_at": aware(row.created_at),
        }
    return {
        "title": title,
        "description": " · ".join(filter(None, (row.event_type, row.store, row.environment))) or None,
        "amount": None if row.price_usd is None else float(row.price_usd),
        "currency": None if row.price_usd is None else "USD",
        "status": "success",
        "occurred_at": aware(row.created_at),
    }


def _job_cost(job: RenderJob, usage: tuple[int, int, float | None] | None) -> float | None:
    if usage is not None:
        calls, costed, total = usage
        return float(total or 0) if calls == costed else None
    if job.job_type not in PROVIDER_JOB_TYPES:
        return 0.0
    if not job.cost_tracked or job.is_active:
        return None
    return 0.0  # the job never reached the paid provider


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    return max(0.0, (end - start).total_seconds()) if start and end else None


def _job_request(job: RenderJob, usage) -> dict:
    failed = job.status == "failed"
    text = job.params_json.get("text") if isinstance(job.params_json, dict) else None
    cost = _job_cost(job, usage)
    return {
        "endpoint": job.job_type,
        "prompt_preview": text[:PROMPT_PREVIEW_MAX] if isinstance(text, str) else None,
        "status_code": 500 if failed else (200 if job.status == "completed" else 202),
        "status": "error" if failed else "ok",
        "duration_sec": _seconds(job.started_at, job.completed_at),
        "sent_at": aware(job.created_at),
        "tokens_spent": job.credits_charged if job.status == "completed" else job.credits_held,
        "provider_cost_usd": cost,
        "provider_cost_estimated": None if cost is None else False,
        "refunded": failed and job.credits_held > 0,
    }


def _call_request(call: ProviderUsage) -> dict:
    cost = None if call.cost_usd is None else float(call.cost_usd)
    return {
        "endpoint": call.operation,
        "prompt_preview": None,
        "status_code": {"succeeded": 200, "pending": 202}.get(call.status, 502),
        "status": "ok" if call.status in ("succeeded", "pending") else "error",
        "duration_sec": _seconds(call.created_at, call.settled_at),
        "sent_at": aware(call.created_at),
        "tokens_spent": 0,
        "provider_cost_usd": cost,
        "provider_cost_estimated": None if cost is None else False,
        "refunded": False,
    }


async def list_requests(db: AsyncSession, user_id: str, limit: int, offset: int) -> dict:
    """Generation jobs plus direct provider calls that have no job (translation)."""
    await _require_user(db, user_id)
    entries = union_all(
        select(literal("job").label("kind"), RenderJob.id.label("id"), RenderJob.created_at.label("at"))
        .where(RenderJob.user_id == user_id),
        select(literal("call"), ProviderUsage.id, ProviderUsage.created_at)
        .where(ProviderUsage.user_id == user_id, ProviderUsage.render_job_id.is_(None)),
    ).subquery()
    total = (await db.execute(select(func.count()).select_from(entries))).scalar_one()
    page = (
        await db.execute(
            select(entries).order_by(entries.c.at.desc(), entries.c.id).limit(limit).offset(offset)
        )
    ).all()
    job_ids = [row.id for row in page if row.kind == "job"]
    call_ids = [row.id for row in page if row.kind == "call"]
    jobs = {
        j.id: j for j in (await db.execute(select(RenderJob).where(RenderJob.id.in_(job_ids)))).scalars()
    } if job_ids else {}
    calls = {
        c.id: c for c in (await db.execute(select(ProviderUsage).where(ProviderUsage.id.in_(call_ids)))).scalars()
    } if call_ids else {}
    usage = {
        job_id: (int(n), int(costed), total_cost)
        for job_id, n, costed, total_cost in await db.execute(
            select(ProviderUsage.render_job_id, func.count(), func.count(ProviderUsage.cost_usd),
                   func.sum(ProviderUsage.cost_usd))
            .where(ProviderUsage.render_job_id.in_(job_ids))
            .group_by(ProviderUsage.render_job_id)
        )
    } if job_ids else {}
    items = []
    for row in page:
        if row.kind == "job" and row.id in jobs:
            items.append(_job_request(jobs[row.id], usage.get(row.id)))
        elif row.kind == "call" and row.id in calls:
            items.append(_call_request(calls[row.id]))
    return {"total": int(total), "items": items}


async def adjust_tokens(db: AsyncSession, user_id: str, amount: int) -> dict:
    if amount == 0:
        raise CrmBadRequest("amount must not be 0")
    user = await _require_user(db, user_id, lock=True)
    balance, held = await credits.get_balance(db, user.id)
    if amount < 0 and balance - held + amount < 0:
        raise CrmBadRequest(
            f"Insufficient credits: {balance - held} available ({held} reserved by running jobs)"
        )
    await credits.grant(
        db, user.id, amount, "crm_adjustment", "CRM adjustment",
        entry_type="grant" if amount > 0 else "debit",
    )
    await db.commit()
    return {"id": user.id, "tokens": balance + amount}


async def grant_subscription(
    db: AsyncSession, user_id: str, *, product_id: str, expires_in_days: int, grant_id: str
) -> dict:
    user = await _require_user(db, user_id, lock=True)
    balance, _ = await credits.get_balance(db, user.id)
    previous = await db.get(CrmSubscriptionGrant, grant_id)
    if previous is not None:
        if previous.user_id != user.id or previous.product_id != product_id:
            raise CrmConflict("grant_id was already used for another grant")
        sub = await credits.get_subscription(db, user.id)
        active = _sub_active(sub, utcnow())
        return {
            "id": user.id, "tokens": balance, "subscription_active": active,
            "subscription_expires_at": aware(sub.renew_at) if active else None, "applied": False,
        }
    product = await catalog.get(db, product_id)
    if product is None:
        raise CrmBadRequest("Unknown product")
    if product.purchase_kind != catalog.SUBSCRIPTION:
        raise CrmBadRequest("Product is not a subscription")
    expires_at = utcnow() + timedelta(days=expires_in_days)
    sub = await credits.get_subscription(db, user.id)
    sub.plan = product.plan or "plus"
    sub.status = "active"
    sub.product_id = product.product_id
    sub.renew_at = expires_at
    db.add(CrmSubscriptionGrant(
        grant_id=grant_id, user_id=user.id, product_id=product_id, expires_at=expires_at,
    ))
    await db.commit()
    return {
        "id": user.id, "tokens": balance, "subscription_active": True,
        "subscription_expires_at": aware(expires_at), "applied": True,
    }
