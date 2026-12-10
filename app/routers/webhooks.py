"""Incoming webhooks from external services.

POST /webhooks/adapty (alias: POST /billing/adapty/webhook) — purchase/renewal/
cancel/expiration events from Adapty.

Auth: Adapty does NOT HMAC-sign payloads. It sends a static custom header that
the operator configures in the Adapty dashboard. We use a standard bearer token:

    Authorization: Bearer <ADAPTY_WEBHOOK_SECRET>   (or the value set from the CRM)

compared in constant time. Missing/invalid token -> 401; secret not configured
-> 500 (fail-closed).

Adapty retries any non-2xx forever and, when the webhook is first saved, sends a
verification ping (empty / non-JSON body). So after successful auth EVERY routine
"bad" payload is acknowledged with 200 {"status":"ignored","reason":...} — never
400 — otherwise Adapty won't save the webhook. 5xx only on real internal failure.

The user is resolved by customer_user_id, which equals the user_id the client
registered with (POST /auth/register) and passes to Adapty via Adapty.identify().
"""

import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.deps import DB
from app.models import ProcessedTransaction, User
from app.schemas import AdaptyWebhookResponse
from app.services import credentials, credits

log = logging.getLogger("aivoice.webhooks")

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])
billing_router = APIRouter(prefix="/billing", tags=["Webhooks"])

# event_type (lowercased) -> action. Both Adapty naming variants supported.
EVENT_ACTION = {
    # purchase-like: activate plan / grant credits
    "subscription_initial_purchase": "purchase",
    "subscription_started": "purchase",
    "subscription_renewed": "purchase",
    "non_subscription_purchase": "purchase",
    "trial_converted": "purchase",
    # auto-renew turned off: keep access until renew_at, then lazy-expire
    "subscription_cancelled": "cancel",
    "subscription_canceled": "cancel",
    # final end / refund: downgrade to free now
    "subscription_expired": "expire",
    "subscription_refunded": "expire",
}


@dataclass
class AdaptyEvent:
    event_id: str | None = None
    event_type: str | None = None
    customer_user_id: str | None = None
    vendor_product_id: str | None = None
    expires_at: datetime | None = None
    price_usd: float | None = None  # None = not reported
    store: str | None = None
    environment: str | None = None


def _first(*vals):
    for v in vals:
        if v not in (None, ""):
            return v
    return None


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _parse_dt(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _as_price(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_label(value, max_len: int) -> str | None:
    return value[:max_len] if isinstance(value, str) and value else None


def parse_adapty_event(payload: dict) -> AdaptyEvent:
    """Defensive parse — fields are scattered across Adapty SDK versions; never raises."""
    profile = _as_dict(payload.get("profile"))
    props = _as_dict(payload.get("event_properties"))
    event_type = (payload.get("event_type") or "").strip().lower() or None
    return AdaptyEvent(
        event_id=_first(payload.get("event_id"), payload.get("id"), props.get("profile_event_id")),
        event_type=event_type,
        customer_user_id=_first(
            payload.get("customer_user_id"),
            profile.get("customer_user_id"),
            payload.get("user_id"),
        ),
        vendor_product_id=_first(
            props.get("vendor_product_id"),
            props.get("product_id"),
            payload.get("vendor_product_id"),
            payload.get("product_id"),
        ),
        expires_at=_parse_dt(_first(
            props.get("expires_at"), props.get("subscription_expires_at"), profile.get("expires_at")
        )),
        price_usd=_as_price(props.get("price_usd")),
        store=_as_label(props.get("store"), 32),
        environment=_as_label(props.get("environment"), 16),
    )


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


@billing_router.post("/adapty/webhook", response_model=AdaptyWebhookResponse)
@router.post("/adapty", response_model=AdaptyWebhookResponse)
async def adapty_webhook(request: Request, db: DB):
    secret = await credentials.resolve(db, credentials.ADAPTY_WEBHOOK_SECRET)
    if not secret:
        log.error("adapty webhook: ADAPTY_WEBHOOK_SECRET is not configured")
        return _err(500, "WEBHOOK_NOT_CONFIGURED", "ADAPTY_WEBHOOK_SECRET is not set")

    authz = request.headers.get("authorization")
    if not authz or not hmac.compare_digest(authz, f"Bearer {secret}"):
        return _err(401, "UNAUTHORIZED", "Invalid or missing webhook token")

    # --- from here on every routine bad input is acknowledged with 200 ignored ---
    raw = await request.body()
    if not raw or not raw.strip():
        return AdaptyWebhookResponse(status="ignored", reason="empty_body")
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return AdaptyWebhookResponse(status="ignored", reason="invalid_json")
    if not isinstance(payload, dict):
        return AdaptyWebhookResponse(status="ignored", reason="not_an_object")

    evt = parse_adapty_event(payload)
    if not evt.event_id:
        return AdaptyWebhookResponse(status="ignored", reason="missing_event_id")
    if not evt.customer_user_id:
        return AdaptyWebhookResponse(status="ignored", reason="missing_customer_user_id")

    action = EVENT_ACTION.get(evt.event_type)
    if action is None:
        return AdaptyWebhookResponse(status="ignored", event_type=evt.event_type)

    user = await db.get(User, evt.customer_user_id)
    if user is None:
        log.warning("adapty webhook: unknown customer_user_id %s", evt.customer_user_id)
        return AdaptyWebhookResponse(status="user_not_found")

    # idempotency: Adapty retries events, double-applying is not allowed
    dedup_key = evt.event_id[:64]
    if await db.get(ProcessedTransaction, dedup_key) is not None:
        return AdaptyWebhookResponse(status="duplicate")

    if action == "purchase":
        if not evt.vendor_product_id:
            return AdaptyWebhookResponse(status="ignored", reason="missing_product")
        applied = await credits.apply_product(
            db, user.id, evt.vendor_product_id, expires_at=evt.expires_at
        )
        if not applied:
            log.warning("adapty webhook: unknown product %s", evt.vendor_product_id)
            return AdaptyWebhookResponse(status="ignored", reason="unknown_product")
        product_marker = evt.vendor_product_id
    elif action == "cancel":
        # auto-renew off — keep paid access until renew_at (lazy-expire handles it)
        sub = await credits.get_subscription(db, user.id)
        if sub.plan != "free":
            sub.status = "grace_period"
        product_marker = evt.event_type
    else:  # expire
        sub = await credits.get_subscription(db, user.id)
        sub.status = "expired"
        sub.plan = "free"
        product_marker = evt.event_type

    db.add(
        ProcessedTransaction(
            transaction_id=dedup_key, user_id=user.id, product_id=product_marker,
            kind=action, event_type=evt.event_type,
            price_usd=evt.price_usd if action == "purchase" else None,
            store=evt.store, environment=evt.environment,
        )
    )
    await db.commit()
    return AdaptyWebhookResponse(status="applied", action=action)
