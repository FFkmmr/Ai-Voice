"""Card payments (RU) through the BroadApps aggregator: ``/v1/billing/cloudpayments`` (Chat Bot contract).

| endpoint | caller | trust anchor |
|---|---|---|
| ``POST /webhook`` | anyone, it is public | our own verification request to the aggregator |
| ``POST /checkout`` | the app | Bearer access token (as every user endpoint) |
| ``GET /payments/{paymentId}`` | the app | Bearer access token |
| ``POST /cancel`` | the app | Bearer access token |

The webhook body is read raw: a schema would answer 422 to a malformed callback and the
aggregator would retry it forever.
"""

import time
from collections import deque
from typing import Literal

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.deps import DB, CurrentUser, client_ip
from app.errors import ApiError, error_body
from app.services import credits
from app.services.cloudpayments import (
    LEDGER_PREFIX,
    PAYMENT_ID_MAX_LENGTH,
    CloudPaymentsService,
    VerificationUnavailable,
    WebhookNotConfigured,
    cancel_subscription,
    create_payment_link,
    effective_config,
    is_sellable,
    not_configured,
)

router = APIRouter(prefix="/billing/cloudpayments", tags=["Billing (CloudPayments)"])

_RATE_WINDOW_SECONDS = 60.0
_RATE_MAX_TRACKED_IPS = 10_000


class WebhookRateLimiter:
    """Per-IP sliding window inside the process; bounds our outgoing verification calls."""

    def __init__(self) -> None:
        self.hits: dict[str, deque[float]] = {}

    def allow(self, ip: str, limit: int) -> bool:
        now = time.monotonic()
        if len(self.hits) > _RATE_MAX_TRACKED_IPS:
            self.hits.clear()
        window = self.hits.setdefault(ip, deque())
        while window and now - window[0] >= _RATE_WINDOW_SECONDS:
            window.popleft()
        if len(window) >= limit:
            return False
        window.append(now)
        return True


webhook_limiter = WebhookRateLimiter()


class WebhookAck(BaseModel):
    code: int = Field(default=0, description="`0` — the event was accepted (payment processed or skipped).")


class CheckoutRequest(BaseModel):
    """Payment link request. The user comes from the access token, not from the body."""

    productId: str = Field(min_length=1, max_length=128, examples=["week_6.99_nottrial"])
    # not EmailStr, as in Chat Bot: the value belongs to the aggregator's pay form
    customerEmail: str | None = Field(default=None, max_length=320, examples=["user@example.com"])


class CheckoutResponse(BaseModel):
    paymentId: str
    paymentUrl: str
    status: str
    expiresAt: str | None = None


class PaymentStatusResponse(BaseModel):
    paymentId: str
    status: Literal["pending", "credited", "paid_not_credited", "failed", "expired"]
    productId: str | None = None
    kind: Literal["tokens", "subscription"] | None = None
    creditsGranted: int | None = None


class CancelResponse(BaseModel):
    canceled: bool = Field(description="`false` — the payment service has no active subscription of the user.")
    status: str | None = None
    canceledAt: str | None = None
    alreadyCanceled: bool | None = None
    willRenew: bool = Field(description="Auto-renewal of the RU subscription after the call.")


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=error_body(code, message))


@router.post(
    "/webhook",
    response_model=WebhookAck,
    summary="Payment aggregator webhook (RU)",
    description=(
        "Public callback of the BroadApps (CloudPayments) aggregator — only a trigger: credits are "
        "granted after the server confirms the payment itself with its own key. "
        '`200 {"code": 0}` — the event was processed; `429` — too many calls from one IP; `500` — '
        "card payments not configured, aggregator unavailable or DB failure (the aggregator retries)."
    ),
)
async def cloudpayments_webhook(request: Request, db: DB):
    if not webhook_limiter.allow(client_ip(request), settings.cloudpayments_webhook_rate_limit_per_ip):
        return _error(429, "rate_limited", "rate limit exceeded")
    try:
        service = CloudPaymentsService(db, await effective_config(db))
        await service.handle_webhook(await request.body())
    except WebhookNotConfigured:
        return _error(500, "cloudpayments_webhook_misconfigured", "cloudpayments api token not configured")
    except VerificationUnavailable:
        return _error(500, "cloudpayments_verification_unavailable", "payment verification unavailable")
    except SQLAlchemyError:
        await db.rollback()
        return _error(500, "internal_error", "payment was not recorded")
    return JSONResponse({"code": 0})


@router.post(
    "/checkout",
    response_model=CheckoutResponse,
    summary="Create a card payment link (RU)",
    description=(
        "Creates a payment link for a product in the BroadApps aggregator for the current user. "
        "`422 unknown_product` — the product is not sold; `502` — aggregator unavailable; "
        "`503 cloudpayments_checkout_not_configured` — card payments are not configured."
    ),
)
async def cloudpayments_checkout(body: CheckoutRequest, user: CurrentUser, db: DB):
    config = await effective_config(db)
    if not config.checkout_configured():
        raise not_configured()
    product_id = body.productId.strip()
    if not product_id or not await is_sellable(db, product_id):
        raise ApiError(422, "unknown_product", "unknown_product")
    user_id = user.id
    await db.commit()
    link = await create_payment_link(
        config, user_id=user_id, product_id=product_id, customer_email=(body.customerEmail or "").strip()
    )
    await CloudPaymentsService(db, config).remember_checkout(link=link, user_id=user_id, product_id=product_id)
    return CheckoutResponse(
        paymentId=link.payment_id, paymentUrl=link.payment_url, status=link.status, expiresAt=link.expires_at
    )


@router.get(
    "/payments/{paymentId}",
    response_model=PaymentStatusResponse,
    summary="Card payment status (RU)",
    description=(
        "Status of a payment by `paymentId` from the checkout response; only the user's own payment "
        "is visible. Poll after the pay page closes while `status` = `pending`. A paid but not yet "
        "credited payment is credited by this call. `404` — payment not found, `502` — aggregator "
        "unavailable, `503` — card payments not configured."
    ),
)
async def cloudpayments_payment_status(
    user: CurrentUser,
    db: DB,
    paymentId: str = Path(description="`paymentId` from the checkout response."),
):
    payment_id = paymentId.strip()
    config = await effective_config(db)
    if not config.checkout_configured():
        raise not_configured()
    if not payment_id or len(payment_id) > PAYMENT_ID_MAX_LENGTH:
        raise ApiError(422, "validation_error", "invalid paymentId")
    result = await CloudPaymentsService(db, config).check_payment(user_id=user.id, payment_id=payment_id)
    return PaymentStatusResponse(
        paymentId=result.payment_id,
        status=result.status,
        productId=result.product_id,
        kind=result.kind if result.kind in ("tokens", "subscription") else None,
        creditsGranted=result.credits_granted,
    )


@router.post(
    "/cancel",
    response_model=CancelResponse,
    summary="Cancel the RU subscription",
    description=(
        "Turns off auto-renewal of the active subscription at the BroadApps aggregator; the paid plan "
        "stays until the end of the paid period. An App Store subscription is not touched. No active "
        "subscription at the aggregator — `canceled=false`. `502` — aggregator unavailable; "
        "`503` — card payments not configured."
    ),
)
async def cloudpayments_cancel(user: CurrentUser, db: DB):
    config = await effective_config(db)
    if not config.checkout_configured():
        raise not_configured()
    user_id = user.id
    await db.commit()
    result = await cancel_subscription(config, user_id=user_id)
    # As Chat Bot (ADR-111/127): the local flag changes only when the aggregator canceled an active
    # RU subscription, and only on a plan that CloudPayments set; an App Store plan is untouched.
    # "Auto-renew off, access until the end" is the grace_period status, as for an Adapty cancel.
    sub = await credits.get_subscription(db, user_id)
    card_plan = sub.plan != "free" and (sub.original_transaction_id or "").startswith(LEDGER_PREFIX)
    if result.found and card_plan and sub.status == "active":
        sub.status = "grace_period"
    await db.commit()
    return CancelResponse(
        canceled=result.found,
        status=result.status,
        canceledAt=result.canceled_at,
        alreadyCanceled=result.already_canceled,
        willRenew=card_plan and sub.status == "active",
    )
