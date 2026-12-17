"""Card payments (RU) through the BroadApps payment aggregator (CloudPayments), as in Chat Bot.

The aggregator owns the catalog with RUB prices, the hosted pay page, recurring billing and
54-FZ receipts. The backend never calls CloudPayments itself and checks no signature:

- checkout asks the aggregator for a payment link for the user (``user_id`` = our ``User.id``);
- the public webhook is only a TRIGGER: money is confirmed by OUR request
  ``GET {api_base}/users/{user_id}/payments`` with OUR token, so a forged callback credits nothing;
- every verified payment is credited once: the journal is ``processed_transactions`` with
  ``transaction_id = cp-txn:{payment_id}`` (the same idempotency journal as Adapty), and the
  ledger rows carry ``source = cp-txn:{payment_id}``. The payment's amount and currency go to
  ``price_local`` / ``currency``; ``price_usd`` stays empty, so USD revenue is unchanged.

App id and token are managed from the CRM (setting ``cloudpayments.app_id``, credential
``cloudpayments.api_token``) over ``CLOUDPAYMENTS_APP_ID`` / ``CLOUDPAYMENTS_API_TOKEN`` and are
read from the database on every call. An empty value switches the channel off.
"""

import decimal
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.errors import ApiError
from app.models import CloudPaymentsCheckout, CreditLedger, ProcessedTransaction, Subscription, User
from app.services import catalog, credentials, credits, crm_runtime

log = logging.getLogger("aivoice.cloudpayments")

LEDGER_PREFIX = "cp-txn:"
STORE = "cloudpayments"
PURCHASE = "purchase"
# event_type of the journal row; both count as payments in the CRM
EVENT_TOKENS = "cloudpayments_one_time"
EVENT_SUBSCRIPTION = "cloudpayments_subscription"
PAYMENT_EVENTS = frozenset({EVENT_TOKENS, EVENT_SUBSCRIPTION})
KIND_TOKENS = "tokens"
KIND_SUBSCRIPTION = "subscription"
_KIND_BY_EVENT = {EVENT_TOKENS: KIND_TOKENS, EVENT_SUBSCRIPTION: KIND_SUBSCRIPTION}
_EVENT_BY_KIND = {KIND_TOKENS: EVENT_TOKENS, KIND_SUBSCRIPTION: EVENT_SUBSCRIPTION}
FAILED_STATUSES = frozenset({"canceled", "cancelled", "failed"})
_TIMEOUT = httpx.Timeout(15.0)
_INTERVAL_DAYS = {"week": 7, "month": 30, "year": 365, "day": 1}
DEFAULT_SUBSCRIPTION_DAYS = 30
# our clock and the aggregator's differ; a payment "slightly before" the link is the same one
_CLOCK_SKEW = timedelta(seconds=120)
_AMOUNT_LIMIT = decimal.Decimal("9999999999.99")
# processed_transactions.transaction_id is String(64), minus the "cp-txn:" prefix
JOURNAL_ID_MAX_LENGTH = 64 - len(LEDGER_PREFIX)
PAYMENT_ID_MAX_LENGTH = 128
_PLAN_RANK = {"plus": 1, "pro": 2}

PaymentStatus = Literal["pending", "credited", "paid_not_credited", "failed", "expired"]


def not_configured() -> ApiError:
    return ApiError(503, "cloudpayments_checkout_not_configured", "cloudpayments checkout not configured")


def upstream_unavailable() -> ApiError:
    return ApiError(502, "cloudpayments_upstream_unavailable", "payment provider unavailable")


def payment_not_found() -> ApiError:
    return ApiError(404, "payment_not_found", "payment not found")


class WebhookNotConfigured(Exception):
    """No API token: the webhook answers 500 so the aggregator retries."""


class VerificationUnavailable(Exception):
    """The aggregator did not answer; the webhook answers 500 so it retries the callback."""


def utcnow() -> datetime:
    """Naive UTC, as every timestamp in this database."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(value: datetime) -> datetime:
    return value if value.tzinfo is None else value.astimezone(timezone.utc).replace(tzinfo=None)


# --- configuration ---


@dataclass(frozen=True)
class CloudPaymentsConfig:
    """Effective values of one request; an empty ``app_id``/``api_token`` switches the channel off."""

    api_base: str
    app_id: str
    api_token: str

    def checkout_configured(self) -> bool:
        """Checkout, status and cancel need both the app id and the token."""
        return bool(self.app_id and self.api_token)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_token}", "Accept": "application/json"}


async def effective_config(db: AsyncSession) -> CloudPaymentsConfig:
    """CRM overlay (else .env), read from the database now."""
    app_id = await crm_runtime.setting_value(db, crm_runtime.CLOUDPAYMENTS_APP_ID)
    try:
        token = await credentials.resolve(db, credentials.CLOUDPAYMENTS_API_TOKEN)
    except credentials.CredentialUnavailable:
        log.error("cloudpayments_api_token_unreadable")
        token = ""
    return CloudPaymentsConfig(
        api_base=settings.cloudpayments_api_base.strip().rstrip("/"),
        app_id=str(app_id or "").strip(),
        api_token=(token or "").strip(),
    )


# --- aggregator API ---


async def send(
    method: str, url: str, *, headers: dict[str, str], form: dict[str, str] | None = None
) -> tuple[int, Any]:
    """One aggregator call: status and JSON body (``None`` if not JSON).

    ``form`` goes as ``multipart/form-data``. A network failure raises ``httpx.HTTPError``.
    Neither our token nor the response body is logged.
    """
    files = {name: (None, value) for name, value in form.items()} if form is not None else None
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False, follow_redirects=False) as client:
        response = await client.request(method, url, headers=headers, files=files)
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body


@dataclass(frozen=True)
class PaymentLink:
    payment_id: str
    payment_url: str
    status: str
    expires_at: str | None


async def create_payment_link(
    config: CloudPaymentsConfig, *, user_id: str, product_id: str, customer_email: str
) -> PaymentLink:
    """``POST /payments/link`` for our user id; ``customer_email`` is sent but never logged."""
    form = {"app_id": config.app_id, "product_id": product_id, "user_id": user_id, "customer_email": customer_email}
    try:
        status, body = await send("POST", f"{config.api_base}/payments/link", headers=config.headers(), form=form)
    except httpx.HTTPError as exc:
        log.warning("cloudpayments_checkout_outcome result=error reason=%s", type(exc).__name__)
        raise upstream_unavailable() from exc
    url = body.get("payment_url") if isinstance(body, dict) else None
    if not 200 <= status < 300 or not isinstance(url, str) or not url or not isinstance(body, dict):
        log.warning("cloudpayments_checkout_outcome result=error reason=status_%s", status)
        raise upstream_unavailable()
    expires_at = body.get("expires_at")
    link = PaymentLink(
        payment_id=str(body.get("payment_id") or ""),
        payment_url=url,
        status=str(body.get("status") or "pending"),
        expires_at=expires_at if isinstance(expires_at, str) else None,
    )
    log.info(
        "cloudpayments_checkout_outcome result=applied user_id=%s product_id=%s payment_id=%s",
        user_id, product_id, link.payment_id,
    )
    return link


@dataclass(frozen=True)
class CancelResult:
    """Aggregator answer; ``found=False`` means the user has no active subscription there."""

    found: bool
    status: str | None = None
    canceled_at: str | None = None
    already_canceled: bool | None = None


async def cancel_subscription(config: CloudPaymentsConfig, *, user_id: str) -> CancelResult:
    """``GET /users/{id}/subscriptions``, then ``POST /subscriptions/{id}/cancel`` for the active one."""
    try:
        status, listing = await send("GET", f"{config.api_base}/users/{user_id}/subscriptions", headers=config.headers())
        if status == 404:
            log.info("cloudpayments_cancel_outcome result=no_active_subscription user_id=%s", user_id)
            return CancelResult(found=False)
        if not 200 <= status < 300:
            raise upstream_unavailable()
        items = listing.get("data") if isinstance(listing, dict) else None
        subscription_id = next(
            (
                item["subscription_id"]
                for item in (items if isinstance(items, list) else [])
                if isinstance(item, dict)
                and item.get("status") == "active"
                and isinstance(item.get("subscription_id"), str)
                and item["subscription_id"]
            ),
            None,
        )
        if subscription_id is None:
            log.info("cloudpayments_cancel_outcome result=no_active_subscription user_id=%s", user_id)
            return CancelResult(found=False)
        status, body = await send(
            "POST", f"{config.api_base}/subscriptions/{subscription_id}/cancel", headers=config.headers()
        )
        if not 200 <= status < 300:
            raise upstream_unavailable()
    except httpx.HTTPError as exc:
        log.warning("cloudpayments_cancel_outcome result=error reason=%s user_id=%s", type(exc).__name__, user_id)
        raise upstream_unavailable() from exc
    data = body if isinstance(body, dict) else {}
    log.info("cloudpayments_cancel_outcome result=canceled user_id=%s", user_id)
    return CancelResult(
        found=True,
        status=data["status"] if isinstance(data.get("status"), str) else None,
        canceled_at=data["canceled_at"] if isinstance(data.get("canceled_at"), str) else None,
        already_canceled=data["already_canceled"] if isinstance(data.get("already_canceled"), bool) else None,
    )


async def list_payments(config: CloudPaymentsConfig, account_id: str) -> list[dict[str, Any]]:
    """``GET /users/{id}/payments``; ``404`` means no payments. ``account_id`` must be a UUID."""
    try:
        status, body = await send("GET", f"{config.api_base}/users/{account_id}/payments", headers=config.headers())
    except httpx.HTTPError as exc:
        log.warning("cloudpayments_verify_outcome verify=api_error reason=%s", type(exc).__name__)
        raise VerificationUnavailable from exc
    if status == 404:
        return []
    data = body.get("data") if isinstance(body, dict) else None
    if not 200 <= status < 300 or not isinstance(data, list):
        log.warning("cloudpayments_verify_outcome verify=api_error reason=status_%s", status)
        raise VerificationUnavailable
    return [item for item in data if isinstance(item, dict)]


# --- callback and verified payments ---


def canonical_uuid(value: str) -> str | None:
    """SSRF guard: only a canonical UUID goes into an outgoing path (and user ids are UUIDs)."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def parse_callback_account(raw: bytes) -> tuple[str | None, str | None]:
    """``(account_id, ignore_reason)`` of a callback; exactly one of them is set.

    The trigger is only ``Status=Completed`` and ``OperationType=Payment``. The user is
    ``AccountId``, else ``Data.user_id`` (``Data`` is usually a JSON string). Card fields are not read.
    """
    try:
        body = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        return None, "invalid_json"
    if not isinstance(body, dict):
        return None, "not_an_object"
    status = str(body.get("Status") or "").strip().lower()
    operation = str(body.get("OperationType") or "").strip().lower()
    if status != "completed" or operation != "payment":
        return None, "not_a_completed_payment"
    data: Any = body.get("Data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    candidates = (body.get("AccountId"), data.get("user_id") if isinstance(data, dict) else None)
    account_id = next(
        (
            str(item).strip()
            for item in candidates
            if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item).strip()
        ),
        None,
    )
    canonical = canonical_uuid(account_id) if account_id is not None else None
    if canonical is None:
        return None, "invalid_account_id"
    return canonical, None


def parse_instant(value: Any) -> datetime | None:
    """ISO instant -> naive UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return to_naive_utc(parsed)


def _product(item: dict[str, Any]) -> dict[str, Any]:
    product = item.get("product")
    return product if isinstance(product, dict) else {}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def payment_amount(item: dict[str, Any]) -> decimal.Decimal | None:
    """Amount charged to the payer: the payment's own ``amount``, else ``product.price_amount``."""
    for raw in (item.get("amount"), _product(item).get("price_amount")):
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            continue
        try:
            value = decimal.Decimal(str(raw).strip())
        except decimal.InvalidOperation:
            continue
        if value.is_finite() and 0 <= value <= _AMOUNT_LIMIT:
            return value.quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)
    return None


def payment_currency(item: dict[str, Any]) -> str | None:
    """ISO 4217 code: the payment's own ``currency``, else ``product.price_currency``."""
    for raw in (item.get("currency"), _product(item).get("price_currency")):
        code = raw.strip().upper() if isinstance(raw, str) else ""
        if len(code) == 3 and code.isalpha():
            return code
    return None


@dataclass(frozen=True)
class VerifiedPayment:
    """A payment the aggregator confirmed; ``payment_id`` is the dedup key."""

    payment_id: str
    product_code: str
    payment_type: str
    paid_at: datetime
    amount: decimal.Decimal | None
    currency: str | None


def rejection(item: dict[str, Any], now: datetime) -> str | None:
    """Why a paid payment cannot be credited: no ``paid_at``, too old, or incomplete."""
    paid_at = parse_instant(item.get("paid_at"))
    if paid_at is None:
        return "paid_at_missing"
    if paid_at < now - timedelta(hours=settings.cloudpayments_payment_freshness_hours):
        return "outside_window"
    product = _product(item)
    payment_id = _text(item.get("payment_id"))
    code = _text(product.get("code"))
    if not (payment_id and code and _text(product.get("payment_type"))):
        return "incomplete_payment"
    if len(payment_id) > JOURNAL_ID_MAX_LENGTH or len(code) > 128:
        return "incomplete_payment"
    return None


def creditable_payments(items: list[dict[str, Any]], now: datetime) -> list[VerifiedPayment]:
    """Paid, fresh (72 h by default) and complete payments, without repeats."""
    paid = settings.cloudpayments_paid_status_set()
    result: dict[str, VerifiedPayment] = {}
    for item in items:
        if str(item.get("status") or "").strip().lower() not in paid:
            continue
        reason = rejection(item, now)
        if reason is not None:
            if reason == "incomplete_payment":
                log.warning("cloudpayments_payment_incomplete payment_id=%s", _text(item.get("payment_id")))
            continue
        payment_id = str(_text(item.get("payment_id")))
        product = _product(item)
        result.setdefault(
            payment_id,
            VerifiedPayment(
                payment_id=payment_id,
                product_code=str(_text(product.get("code"))),
                payment_type=str(_text(product.get("payment_type"))).lower(),
                paid_at=parse_instant(item.get("paid_at")) or now,
                amount=payment_amount(item),
                currency=payment_currency(item),
            ),
        )
    return list(result.values())


def subscription_expiry(now: datetime, product_code: str) -> datetime:
    """``now`` plus the interval in the code (day, week, month, year), else 30 days.

    Approximate on purpose: the aggregator charges every renewal and that payment extends access.
    """
    lowered = product_code.lower()
    unit = next((keyword for keyword in _INTERVAL_DAYS if keyword in lowered), None)
    return now + timedelta(days=_INTERVAL_DAYS[unit] if unit else DEFAULT_SUBSCRIPTION_DAYS)


def looks_like_subscription(product_code: str) -> bool:
    """Chat Bot rule for codes outside the catalog: an interval keyword or a trial suffix."""
    lowered = product_code.lower()
    if lowered.split("_", 1)[0].isdigit():
        return False
    return any(keyword in lowered for keyword in _INTERVAL_DAYS) or lowered.endswith(("_nottrial", "_trial"))


# --- crediting ---


@dataclass(frozen=True)
class CreditPlan:
    kind: str
    tokens: int
    plan: str | None = None  # plus | pro for subscriptions
    reclassified: bool = False


async def is_sellable(db: AsyncSession, product_code: str) -> bool:
    """Checkout allowlist, symmetric to the webhook: only codes whose payment can be credited."""
    product = await catalog.get(db, product_code)
    if product is not None:
        return not product.archived
    return (
        product_code.lower() in settings.cloudpayments_product_token_map()
        or looks_like_subscription(product_code)
    )


async def credit_plan(db: AsyncSession, product_code: str, payment_type: str) -> CreditPlan | None:
    """Grant of one verified payment, or ``None`` if it cannot be credited.

    Credits come only from server configuration: the catalog (CRM products over the config
    products) decides the kind and the credits; outside it ``CLOUDPAYMENTS_PRODUCT_TOKENS``, then
    for a subscription ``CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT``. The aggregator's amount never
    changes the grant.
    """
    kind = {"one_time": KIND_TOKENS, "subscription": KIND_SUBSCRIPTION}.get(payment_type)
    if kind is None:
        return None
    product = await catalog.get(db, product_code)
    if product is not None:
        if product.purchase_kind == catalog.SUBSCRIPTION:
            return CreditPlan(
                KIND_SUBSCRIPTION, product.tokens, product.plan or catalog._plan_for(product_code),
                reclassified=kind != KIND_SUBSCRIPTION,
            )
        return CreditPlan(KIND_TOKENS, product.tokens, reclassified=kind != KIND_TOKENS)
    mapped = settings.cloudpayments_product_token_map().get(product_code.lower())
    reclassified = False
    if kind == KIND_TOKENS:
        if mapped:
            return CreditPlan(KIND_TOKENS, mapped)
        # The aggregator was seen reporting a subscription as one_time: classify by the same
        # rule checkout used to issue the link instead of losing a paid payment.
        if not looks_like_subscription(product_code):
            return None
        reclassified = True
    tokens = mapped or settings.cloudpayments_subscription_tokens_grant
    return CreditPlan(KIND_SUBSCRIPTION, tokens, catalog._plan_for(product_code), reclassified)


def extend_subscription(sub: Subscription, now: datetime, product_code: str, plan: str, marker: str) -> None:
    """Paid plan until ``now + interval``. A longer active entitlement is never shortened (an
    open-ended one stays open-ended) and an active higher plan is not downgraded by it."""
    current = sub.renew_at
    active = sub.is_paid and (current is None or current > now)
    target = subscription_expiry(now, product_code)
    if active and (current is None or current >= target):
        # the existing entitlement already covers this period: keep its end (and its source,
        # unless this payment upgrades the plan)
        if _PLAN_RANK.get(plan, 0) > _PLAN_RANK.get(sub.plan, 0):
            sub.plan = plan
            sub.product_id = product_code
            sub.original_transaction_id = marker
    else:
        if active and _PLAN_RANK.get(sub.plan, 0) > _PLAN_RANK.get(plan, 0):
            plan = sub.plan  # a pro subscriber renewing with a plus code keeps pro until the new end
        sub.plan = plan
        sub.product_id = product_code
        sub.original_transaction_id = marker
        sub.renew_at = target
    sub.status = "active"


# --- service ---


@dataclass(frozen=True)
class PaymentStatusResult:
    payment_id: str
    status: PaymentStatus
    product_id: str | None = None
    kind: str | None = None
    credits_granted: int | None = None


class CloudPaymentsService:
    """Webhook, status poll and crediting; one instance per request."""

    def __init__(self, db: AsyncSession, config: CloudPaymentsConfig) -> None:
        self.db = db
        self.config = config

    async def handle_webhook(self, raw: bytes) -> str:
        """Process a callback and return the outcome for the log.

        ``WebhookNotConfigured`` without a token and ``VerificationUnavailable`` when the
        aggregator is down; a DB failure propagates. All three make the aggregator retry.
        """
        if not self.config.api_token:
            log.error("cloudpayments_webhook_outcome result=error reason=not_configured")
            raise WebhookNotConfigured
        account_id, reason = parse_callback_account(raw)
        if account_id is None:
            return self._outcome("ignored", reason)
        if await self.db.get(User, account_id) is None:
            # unknown user: no outgoing calls at all, the endpoint is public
            return self._outcome("ignored", "user_not_found")
        # close the reading transaction before a network call of up to 15 s
        await self.db.commit()
        payments = creditable_payments(await list_payments(self.config, account_id), utcnow())
        if not payments:
            return self._outcome("ignored", "no_creditable_payment", account_id)
        results = [await self.apply_payment(payment, account_id) for payment in payments]
        if "credited" in results:
            return self._outcome("applied", None, account_id)
        if "skipped" in results:
            # a paid payment that could be neither classified nor credited: an incident
            return self._outcome("ignored", "payment_skipped", account_id)
        return self._outcome("duplicate", None, account_id)

    async def apply_payment(self, payment: VerifiedPayment, user_id: str) -> str:
        """Credit one verified payment in its own transaction: ``credited``, ``duplicate`` or ``skipped``.

        The journal row ``cp-txn:{payment_id}``, the ledger rows and (for a subscription) the
        plan and its end are committed together.
        """
        key = f"{LEDGER_PREFIX}{payment.payment_id}"
        try:
            if await self.db.get(ProcessedTransaction, key) is not None:
                return "duplicate"
            plan = await credit_plan(self.db, payment.product_code, payment.payment_type)
            if plan is None or (plan.kind == KIND_TOKENS and plan.tokens <= 0):
                log.warning(
                    "cloudpayments_payment_skipped payment_id=%s product_id=%s payment_type=%s user_id=%s",
                    payment.payment_id, payment.product_code, payment.payment_type, user_id,
                )
                return "skipped"
            if plan.reclassified:
                log.warning(
                    "cloudpayments_payment_type_mismatch payment_id=%s product_id=%s credited_as=%s",
                    payment.payment_id, payment.product_code, plan.kind,
                )
            if plan.kind == KIND_SUBSCRIPTION:
                # lock the row, then read it the usual way (a lapsed plan is lazily expired first)
                await self.db.execute(
                    select(Subscription.id).where(Subscription.user_id == user_id).with_for_update()
                )
                sub = await credits.get_subscription(self.db, user_id)
                extend_subscription(sub, utcnow(), payment.product_code, plan.plan or "plus", key)
                if plan.tokens > 0:
                    await credits.grant(
                        self.db, user_id, plan.tokens, key,
                        f"CloudPayments {sub.plan.capitalize()} credits",
                    )
            else:
                await credits.grant(
                    self.db, user_id, plan.tokens, key, f"Credit pack +{plan.tokens}", entry_type="purchase",
                )
            # not a USD store purchase: price_usd stays empty, USD revenue unchanged; RUB in price_local
            self.db.add(
                ProcessedTransaction(
                    transaction_id=key,
                    user_id=user_id,
                    product_id=payment.product_code[:128],
                    kind=PURCHASE,
                    event_type=_EVENT_BY_KIND[plan.kind],
                    price_usd=None,
                    store=STORE,
                    environment=None,
                    price_local=payment.amount,
                    currency=payment.currency,
                )
            )
            await self.db.commit()
        except IntegrityError:
            # the same payment was credited concurrently: the journal key decides
            await self.db.rollback()
            return "duplicate"
        except Exception:
            await self.db.rollback()
            raise
        log.info(
            "cloudpayments_payment_credited payment_id=%s product_id=%s kind=%s tokens=%s amount=%s %s user_id=%s",
            payment.payment_id, payment.product_code, plan.kind, plan.tokens, payment.amount, payment.currency,
            user_id,
        )
        return "credited"

    # --- status poll ---

    async def remember_checkout(self, *, link: PaymentLink, user_id: str, product_id: str) -> None:
        """Remember the issued link, so the status poll can bind it to a payment."""
        if (
            not link.payment_id
            or len(link.payment_id) > PAYMENT_ID_MAX_LENGTH
            or await self.db.get(CloudPaymentsCheckout, link.payment_id) is not None
        ):
            return
        self.db.add(
            CloudPaymentsCheckout(
                payment_id=link.payment_id,
                user_id=user_id,
                product_id=product_id[:128],
                expires_at=parse_instant(link.expires_at),
            )
        )
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()

    async def check_payment(self, *, user_id: str, payment_id: str) -> PaymentStatusResult:
        """Status of one payment of the user: the journal first, then the aggregator.

        A paid but not credited payment is credited now. Someone else's payment is
        indistinguishable from a missing one (404).
        """
        journal = await self._journal(user_id, payment_id)
        if journal is not None:
            return await self._credited(payment_id, journal)
        checkout = await self.db.get(CloudPaymentsCheckout, payment_id)
        if checkout is not None and checkout.user_id != user_id:
            raise payment_not_found()
        link = None if checkout is None else (checkout.product_id, checkout.created_at, checkout.expires_at)
        provider_id = checkout.provider_payment_id if checkout is not None and checkout.provider_payment_id else None
        if provider_id is not None:
            journal = await self._journal(user_id, provider_id)
            if journal is not None:
                return await self._credited(payment_id, journal)
        await self.db.commit()

        try:
            items = await list_payments(self.config, user_id)
        except VerificationUnavailable as exc:
            raise upstream_unavailable() from exc
        wanted = provider_id or payment_id
        item = next((entry for entry in items if str(entry.get("payment_id") or "").strip() == wanted), None)
        if item is None and link is not None and provider_id is None:
            item = await self._bind(payment_id, link[0], link[1], items)
            if item is not None:
                wanted = str(item["payment_id"]).strip()
        if item is None:
            if link is None:
                raise payment_not_found()
            # our link without a payment (the aggregator lists paid payments only)
            expired = link[2] is not None and utcnow() > link[2]
            return PaymentStatusResult(payment_id, "expired" if expired else "pending", link[0])

        product_id = _text(_product(item).get("code")) or (link[0] if link else None)
        status = str(item.get("status") or "").strip().lower()
        if status in FAILED_STATUSES:
            return PaymentStatusResult(payment_id, "failed", product_id)
        if status == "expired":
            return PaymentStatusResult(payment_id, "expired", product_id)
        if status not in settings.cloudpayments_paid_status_set():
            return PaymentStatusResult(payment_id, "pending", product_id)
        now = utcnow()
        payments = creditable_payments([item], now)
        if not payments:
            # the aggregator may set the status before paid_at: the next poll credits it
            pending = rejection(item, now) == "paid_at_missing"
            return PaymentStatusResult(payment_id, "pending" if pending else "paid_not_credited", product_id)
        if await self.apply_payment(payments[0], user_id) == "skipped":
            return PaymentStatusResult(payment_id, "paid_not_credited", product_id)
        # credited now or by the webhook a moment earlier: the journal decides the owner
        journal = await self._journal(user_id, wanted)
        if journal is None:
            raise payment_not_found()
        return await self._credited(payment_id, journal)

    async def _bind(
        self, link_id: str, product_id: str, created_at: datetime, items: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Bind the link to the earliest paid payment of its product made after it was issued."""
        candidates = sorted(
            (
                (paid_at, item)
                for item in items
                if (paid_at := parse_instant(item.get("paid_at"))) is not None
                and paid_at >= created_at - _CLOCK_SKEW
                and _text(_product(item).get("code")) == product_id
                and _text(item.get("payment_id"))
                and len(str(_text(item.get("payment_id")))) <= PAYMENT_ID_MAX_LENGTH
            ),
            key=lambda pair: pair[0],
        )
        for _, item in candidates:
            provider_id = str(_text(item.get("payment_id")))
            try:
                await self.db.execute(
                    update(CloudPaymentsCheckout)
                    .where(
                        CloudPaymentsCheckout.payment_id == link_id,
                        CloudPaymentsCheckout.provider_payment_id.is_(None),
                    )
                    .values(provider_payment_id=provider_id)
                )
                await self.db.commit()
            except IntegrityError:
                # this payment is already bound to another link
                await self.db.rollback()
                continue
            bound = await self.db.scalar(
                select(CloudPaymentsCheckout.provider_payment_id).where(CloudPaymentsCheckout.payment_id == link_id)
            )
            return item if bound == provider_id else None
        return None

    async def _journal(self, user_id: str, payment_id: str) -> ProcessedTransaction | None:
        if len(payment_id) > JOURNAL_ID_MAX_LENGTH:
            return None
        row = await self.db.get(ProcessedTransaction, f"{LEDGER_PREFIX}{payment_id}")
        if row is None or row.event_type not in PAYMENT_EVENTS:
            return None
        if row.user_id != user_id:
            raise payment_not_found()
        return row

    async def _credited(self, payment_id: str, row: ProcessedTransaction) -> PaymentStatusResult:
        granted = await self.db.scalar(
            select(func.coalesce(func.sum(CreditLedger.amount), 0)).where(
                CreditLedger.user_id == row.user_id, CreditLedger.source == row.transaction_id
            )
        )
        return PaymentStatusResult(
            payment_id, "credited", row.product_id, _KIND_BY_EVENT.get(row.event_type), int(granted or 0)
        )

    @staticmethod
    def _outcome(result: str, reason: str | None, user_id: str | None = None) -> str:
        """One record per callback; card data, ``Data`` and the token never reach the log."""
        level = logging.WARNING if reason in {"user_not_found", "no_creditable_payment", "payment_skipped"} else logging.INFO
        log.log(level, "cloudpayments_webhook_outcome result=%s reason=%s user_id=%s", result, reason, user_id)
        return result
