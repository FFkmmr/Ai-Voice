"""Incoming webhooks from external services.

POST /webhooks/adapty — purchase/renewal events from Adapty. The user is
resolved by customer_user_id, which equals the user_id the client registered
with (POST /auth/register). Returns 200 for any correctly signed request,
including unknown event types / products — required for Adapty's retry logic.
"""

import logging

from fastapi import APIRouter, Header

from app.config import settings
from app.deps import DB
from app.errors import ApiError
from app.models import ProcessedTransaction, User
from app.schemas import AdaptyWebhookRequest, AdaptyWebhookResponse
from app.services import credits

log = logging.getLogger("aivoice.webhooks")

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])

# events that carry an entitlement-affecting purchase
PURCHASE_EVENTS = {
    "subscription_initial_purchase",
    "subscription_renewed",
    "non_subscription_purchase",
    "trial_converted",
}
EXPIRATION_EVENTS = {"subscription_expired", "subscription_refunded"}


@router.post("/adapty", response_model=AdaptyWebhookResponse)
async def adapty_webhook(
    body: AdaptyWebhookRequest,
    db: DB,
    adapty_signature: str | None = Header(default=None, alias="Adapty-Signature"),
):
    if settings.adapty_webhook_secret is not None and adapty_signature != settings.adapty_webhook_secret:
        raise ApiError(401, "INVALID_SIGNATURE", "Невалидная подпись webhook")

    user = await db.get(User, body.customer_user_id)
    if user is None:
        log.warning("adapty webhook: unknown customer_user_id %s", body.customer_user_id)
        return AdaptyWebhookResponse(status="user_not_found")

    if body.event_type in EXPIRATION_EVENTS:
        sub = await credits.get_subscription(db, user.id)
        sub.status = "expired"
        sub.plan = "free"
        await db.commit()
        return AdaptyWebhookResponse(status="ok")

    if body.event_type not in PURCHASE_EVENTS or not body.vendor_product_id:
        return AdaptyWebhookResponse(status="ignored")

    # idempotency: Adapty retries events, double-granting is not allowed
    dedup_key = body.event_id or f"adapty:{body.event_type}:{body.customer_user_id}:{body.vendor_product_id}:{body.expires_at}"
    dedup_key = dedup_key[:64]
    if await db.get(ProcessedTransaction, dedup_key) is not None:
        return AdaptyWebhookResponse(status="ok")

    applied = await credits.apply_product(
        db, user.id, body.vendor_product_id,
        expires_at=body.expires_at.replace(tzinfo=None) if body.expires_at else None,
    )
    if not applied:
        log.warning("adapty webhook: unknown product %s", body.vendor_product_id)
        return AdaptyWebhookResponse(status="ignored")

    db.add(
        ProcessedTransaction(
            transaction_id=dedup_key, user_id=user.id, product_id=body.vendor_product_id
        )
    )
    await db.commit()
    return AdaptyWebhookResponse(status="ok")
