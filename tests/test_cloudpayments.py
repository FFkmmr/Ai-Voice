"""CloudPayments card payments through the BroadApps aggregator (Chat Bot contract).

The aggregator is a fake behind httpx.MockTransport; the backend runs for real.

Run with: pytest tests/test_cloudpayments.py -v
"""

import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.contract.crm_schemas import backend_economics as economics
from tests.contract.crm_schemas import backend_user as users

P = "/v1/admin"
CP = "/v1/billing/cloudpayments"
H = {"X-Admin-Key": "test-admin-key"}
API = "https://pay.test/api/v1"
APP_ID = "app-env-1"
TOKEN = "token-env-1"
BACKEND = {"backend_id": str(uuid.UUID(int=0)), "backend_code": "", "backend_name": ""}
WEEK = "week_6.99_nottrial"
PACK = "tokens_500"


@pytest.fixture(scope="module")
def client():
    from cryptography.fernet import Fernet

    tmp = tempfile.mkdtemp(prefix="aivoice_cp_test_")
    env = {
        "DATABASE_URL": os.environ.get("CRM_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp}/test.db"),
        "STORAGE_DIR": f"{tmp}/storage",
        "BASE_URL": "http://testserver",
        "ADMIN_API_KEY": "test-admin-key",
        "CREDENTIALS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "MOCK_PROVIDER_DELAY_SEC": "0",
        "FAL_API_KEY": "",
        "CLOUDPAYMENTS_API_BASE": API + "/",
        "CLOUDPAYMENTS_APP_ID": APP_ID,
        "CLOUDPAYMENTS_API_TOKEN": TOKEN,
        "CLOUDPAYMENTS_PRODUCT_TOKENS": json.dumps({PACK: 500}),
        "CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT": "100",
    }
    saved = {name: os.environ.get(name) for name in env}
    os.environ.update(env)
    from app.main import app

    with TestClient(app) as c:
        yield c
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


class FakeAggregator:
    def __init__(self):
        self.payments: dict[str, list[dict]] = {}
        self.subscriptions: dict[str, list[dict]] = {}
        self.link_id = "link-1"
        self.down = False
        self.calls: list[httpx.Request] = []
        self.canceled: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path.removeprefix("/api/v1")
        parts = path.strip("/").split("/")
        if path == "/payments/link" and request.method == "POST":
            return httpx.Response(200, json={
                "payment_id": self.link_id, "payment_url": f"https://pay.test/p/{self.link_id}",
                "status": "pending", "expires_at": "2099-01-01T00:00:00Z",
            })
        if parts[0] == "users" and parts[2] == "payments":
            items = self.payments.get(parts[1])
            return httpx.Response(404) if items is None else httpx.Response(200, json={"data": items})
        if parts[0] == "users" and parts[2] == "subscriptions":
            return httpx.Response(200, json={"data": self.subscriptions.get(parts[1], [])})
        if parts[0] == "subscriptions" and parts[2] == "cancel":
            self.canceled.append(parts[1])
            return httpx.Response(200, json={"status": "canceled", "canceled_at": "2026-12-17T00:00:00Z",
                                             "already_canceled": False})
        return httpx.Response(404)

    def form(self, request: httpx.Request) -> dict[str, str]:
        body = request.content.decode()
        fields = {}
        for name in ("app_id", "product_id", "user_id", "customer_email"):
            marker = f'name="{name}"\r\n\r\n'
            start = body.index(marker) + len(marker)
            fields[name] = body[start:body.index("\r\n", start)]
        return fields


@pytest.fixture
def agg(client, monkeypatch):
    fake = FakeAggregator()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake.handler), **kw))
    from app.routers.cloudpayments import webhook_limiter

    webhook_limiter.hits.clear()
    return fake


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def register(client) -> dict:
    uid = str(uuid.uuid4())
    r = client.post("/v1/auth/register", json={"user_id": uid})
    assert r.status_code == 200, r.text
    return {"id": uid, "headers": {"Authorization": f"Bearer {r.json()['access_token']}"}}


def balance(client, user: dict) -> int:
    return client.get("/v1/me/credits", headers=user["headers"]).json()["balance"]


def iso(delta: timedelta = timedelta()) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


def payment(code: str, payment_type: str, *, payment_id: str | None = None, status="succeeded",
            amount="299.00", currency="RUB", paid_at: str | None = None) -> dict:
    return {
        "payment_id": payment_id or str(uuid.uuid4()),
        "status": status,
        "paid_at": paid_at or iso(),
        "amount": amount,
        "currency": currency,
        "product": {"code": code, "payment_type": payment_type, "price_amount": 999, "price_currency": "RUB"},
    }


def callback(account_id: str | None, status="Completed", operation="Payment", data=None) -> dict:
    body = {"TransactionId": 123, "Amount": 299, "Currency": "RUB", "Status": status, "OperationType": operation}
    if account_id is not None:
        body["AccountId"] = account_id
    if data is not None:
        body["Data"] = data
    return body


def webhook(client, body) -> httpx.Response:
    return client.post(f"{CP}/webhook", content=json.dumps(body), headers={"Content-Type": "application/json"})


def crm_user(client, user_id: str) -> dict:
    r = client.get(f"{P}/users/{user_id}", headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def set_setting(client, value: str):
    r = client.patch(f"{P}/settings/cloudpayments.app_id", json={"value": value}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def set_credential(client, value: str | None):
    r = client.patch(f"{P}/credentials/cloudpayments.api_token", json={"value": value}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def aware(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# checkout
# ---------------------------------------------------------------------------

class TestCheckout:
    def test_ok(self, client, agg):
        user = register(client)
        r = client.post(f"{CP}/checkout", json={"productId": WEEK, "customerEmail": "a@b.c"}, headers=user["headers"])
        assert r.status_code == 200, r.text
        assert r.json() == {"paymentId": "link-1", "paymentUrl": "https://pay.test/p/link-1",
                            "status": "pending", "expiresAt": "2099-01-01T00:00:00Z"}
        request = agg.calls[-1]
        assert str(request.url) == f"{API}/payments/link"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["content-type"].startswith("multipart/form-data")
        assert agg.form(request) == {"app_id": APP_ID, "product_id": WEEK, "user_id": user["id"],
                                     "customer_email": "a@b.c"}

    def test_catalog_and_mapped_products_are_sold(self, client, agg):
        user = register(client)
        for product in ("com.aivoice.credits.600", "com.aivoice.pro.monthly", PACK):
            agg.link_id = f"link-{uuid.uuid4()}"
            r = client.post(f"{CP}/checkout", json={"productId": product}, headers=user["headers"])
            assert r.status_code == 200, (product, r.text)

    def test_unknown_product(self, client, agg):
        user = register(client)
        r = client.post(f"{CP}/checkout", json={"productId": "garbage"}, headers=user["headers"])
        assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_product"
        assert agg.calls == []

    def test_archived_catalog_product_is_not_sold(self, client, agg):
        user = register(client)
        client.patch(f"{P}/products/com.aivoice.credits.3000", json={"archived": True}, headers=H)
        try:
            r = client.post(f"{CP}/checkout", json={"productId": "com.aivoice.credits.3000"}, headers=user["headers"])
            assert r.status_code == 422
        finally:
            client.patch(f"{P}/products/com.aivoice.credits.3000", json={"archived": False}, headers=H)

    def test_requires_auth(self, client, agg):
        assert client.post(f"{CP}/checkout", json={"productId": WEEK}).status_code == 401

    def test_not_configured(self, client, agg):
        user = register(client)
        set_setting(client, "")
        try:
            for method, path in (("post", "/checkout"), ("get", "/payments/x"), ("post", "/cancel")):
                kwargs = {"json": {"productId": WEEK}} if path == "/checkout" else {}
                r = getattr(client, method)(CP + path, headers=user["headers"], **kwargs)
                assert r.status_code == 503, path
                assert r.json()["error"]["code"] == "cloudpayments_checkout_not_configured"
        finally:
            set_setting(client, APP_ID)
        assert agg.calls == []

    def test_upstream_down(self, client, agg):
        user = register(client)
        agg.down = True
        r = client.post(f"{CP}/checkout", json={"productId": WEEK}, headers=user["headers"])
        assert r.status_code == 502 and r.json()["error"]["code"] == "cloudpayments_upstream_unavailable"


# ---------------------------------------------------------------------------
# webhook
# ---------------------------------------------------------------------------

class TestWebhook:
    def test_applied_and_duplicate(self, client, agg):
        user = register(client)
        start = balance(client, user)
        item = payment(PACK, "one_time")
        agg.payments[user["id"]] = [item]
        r = webhook(client, callback(user["id"]))
        assert r.status_code == 200 and r.json() == {"code": 0}
        assert balance(client, user) == start + 500
        verify = agg.calls[-1]
        assert str(verify.url) == f"{API}/users/{user['id']}/payments"
        assert verify.headers["authorization"] == f"Bearer {TOKEN}"

        r = webhook(client, callback(user["id"]))
        assert r.status_code == 200 and r.json() == {"code": 0}
        assert balance(client, user) == start + 500

        history = client.get("/v1/billing/history", headers=user["headers"]).json()["entries"]
        assert [e for e in history if e["source"] == f"cp-txn:{item['payment_id']}"][0]["amount"] == 500

    def test_data_user_id_fallback(self, client, agg):
        user = register(client)
        start = balance(client, user)
        agg.payments[user["id"]] = [payment(PACK, "one_time")]
        r = webhook(client, callback(None, data=json.dumps({"user_id": user["id"].upper()})))
        assert r.status_code == 200
        assert balance(client, user) == start + 500

    @pytest.mark.parametrize("body", [
        callback(str(uuid.uuid4()), status="Declined"),
        callback(str(uuid.uuid4()), operation="Refund"),
        callback("not-a-uuid"),
        {"Status": "Completed"},
        [1, 2],
    ])
    def test_ignored_without_provider_call(self, client, agg, body):
        user = register(client)
        agg.payments[user["id"]] = [payment(PACK, "one_time")]
        if isinstance(body, dict) and body.get("AccountId") and body["AccountId"] != "not-a-uuid":
            body = {**body, "AccountId": user["id"]}
        start = balance(client, user)
        r = webhook(client, body)
        assert r.status_code == 200 and r.json() == {"code": 0}
        assert agg.calls == [] and balance(client, user) == start

    def test_invalid_json_is_acknowledged(self, client, agg):
        r = client.post(f"{CP}/webhook", content=b"{not json", headers={"Content-Type": "application/json"})
        assert r.status_code == 200 and r.json() == {"code": 0}

    def test_unknown_user(self, client, agg):
        r = webhook(client, callback(str(uuid.uuid4())))
        assert r.status_code == 200 and r.json() == {"code": 0}
        assert agg.calls == []

    def test_provider_down_is_500(self, client, agg):
        user = register(client)
        agg.down = True
        r = webhook(client, callback(user["id"]))
        assert r.status_code == 500
        assert r.json()["error"]["code"] == "cloudpayments_verification_unavailable"

    def test_not_configured_is_500(self, client, agg):
        user = register(client)
        set_credential(client, "")
        try:
            r = webhook(client, callback(user["id"]))
            assert r.status_code == 500 and r.json()["error"]["code"] == "cloudpayments_webhook_misconfigured"
        finally:
            set_credential(client, None)
        assert agg.calls == []

    def test_stale_unpaid_and_incomplete_payments_are_not_credited(self, client, agg):
        user = register(client)
        start = balance(client, user)
        incomplete = payment(PACK, "one_time")
        incomplete["product"].pop("payment_type")
        agg.payments[user["id"]] = [
            payment(PACK, "one_time", paid_at=iso(-timedelta(hours=73))),
            payment(PACK, "one_time", status="pending"),
            payment("unknown_pack", "one_time"),
            incomplete,
        ]
        r = webhook(client, callback(user["id"]))
        assert r.status_code == 200 and r.json() == {"code": 0}
        assert balance(client, user) == start

    def test_rate_limited_per_ip(self, client, agg, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "cloudpayments_webhook_rate_limit_per_ip", 2)
        body = callback(str(uuid.uuid4()))
        assert webhook(client, body).status_code == 200
        assert webhook(client, body).status_code == 200
        r = webhook(client, body)
        assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"


# ---------------------------------------------------------------------------
# subscriptions
# ---------------------------------------------------------------------------

class TestSubscription:
    def test_grant_and_expiry(self, client, agg):
        user = register(client)
        start = balance(client, user)
        agg.payments[user["id"]] = [payment(WEEK, "subscription")]
        assert webhook(client, callback(user["id"])).status_code == 200
        assert balance(client, user) == start + 100  # CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT
        detail = crm_user(client, user["id"])
        sub = detail["subscription"]
        assert sub["active"] is True and sub["plan_id"] == WEEK
        expected = datetime.now(timezone.utc) + timedelta(days=7)
        assert abs(aware(sub["expires_at"]) - expected) < timedelta(minutes=5)
        assert sub["last_payment_method"] == "cloudpayments"
        me = client.get("/v1/me", headers=user["headers"])
        assert me.status_code == 200

    def test_catalog_subscription_uses_catalog_plan_and_credits(self, client, agg):
        user = register(client)
        start = balance(client, user)
        # the aggregator once reported a subscription as one_time: the catalog decides
        agg.payments[user["id"]] = [payment("com.aivoice.pro.monthly", "one_time")]
        assert webhook(client, callback(user["id"])).status_code == 200
        assert balance(client, user) == start + 7200
        sub = crm_user(client, user["id"])["subscription"]
        assert sub["plan_id"] == "com.aivoice.pro.monthly"
        assert abs(aware(sub["expires_at"]) - (datetime.now(timezone.utc) + timedelta(days=30))) < timedelta(minutes=5)

    def test_longer_active_subscription_is_not_shortened(self, client, agg):
        user = register(client)
        grant = {"product_id": "com.aivoice.pro.monthly", "expires_in_days": 365, "grant_id": str(uuid.uuid4())}
        assert client.post(f"{P}/users/{user['id']}/subscription", json=grant, headers=H).status_code == 200
        before = crm_user(client, user["id"])["subscription"]["expires_at"]
        agg.payments[user["id"]] = [payment("month_plus_sub", "subscription")]
        assert webhook(client, callback(user["id"])).status_code == 200
        sub = crm_user(client, user["id"])["subscription"]
        assert sub["active"] is True and sub["expires_at"] == before
        assert sub["plan_id"] == "com.aivoice.pro.monthly"  # pro is not downgraded to plus

    def test_renewal_extends_from_now(self, client, agg):
        user = register(client)
        agg.payments[user["id"]] = [payment(WEEK, "subscription")]
        webhook(client, callback(user["id"]))
        agg.payments[user["id"]].append(payment("year_sub", "subscription"))
        webhook(client, callback(user["id"]))
        sub = crm_user(client, user["id"])["subscription"]
        assert abs(aware(sub["expires_at"]) - (datetime.now(timezone.utc) + timedelta(days=365))) < timedelta(minutes=5)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

class TestStatus:
    def test_link_pending_then_bound_and_credited(self, client, agg):
        user = register(client)
        agg.link_id = f"link-{uuid.uuid4()}"
        r = client.post(f"{CP}/checkout", json={"productId": PACK}, headers=user["headers"])
        link = r.json()["paymentId"]

        r = client.get(f"{CP}/payments/{link}", headers=user["headers"])
        assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["productId"] == PACK

        start = balance(client, user)
        agg.payments[user["id"]] = [payment(PACK, "one_time", paid_at=iso(timedelta(seconds=5)))]
        r = client.get(f"{CP}/payments/{link}", headers=user["headers"])
        assert r.status_code == 200, r.text
        assert r.json() == {"paymentId": link, "status": "credited", "productId": PACK, "kind": "tokens",
                            "creditsGranted": 500}
        assert balance(client, user) == start + 500

        # the webhook arriving later does not credit twice; the journal answers without the provider
        assert webhook(client, callback(user["id"])).status_code == 200
        assert balance(client, user) == start + 500
        calls = len(agg.calls)
        assert client.get(f"{CP}/payments/{link}", headers=user["headers"]).json()["status"] == "credited"
        assert len(agg.calls) == calls

    def test_by_provider_payment_id_after_webhook(self, client, agg):
        user = register(client)
        item = payment(WEEK, "subscription")
        agg.payments[user["id"]] = [item]
        webhook(client, callback(user["id"]))
        r = client.get(f"{CP}/payments/{item['payment_id']}", headers=user["headers"])
        assert r.json() == {"paymentId": item["payment_id"], "status": "credited", "productId": WEEK,
                            "kind": "subscription", "creditsGranted": 100}

    def test_failed_and_not_found(self, client, agg):
        user, other = register(client), register(client)
        failed = payment(PACK, "one_time", status="failed")
        agg.payments[user["id"]] = [failed]
        assert client.get(f"{CP}/payments/{failed['payment_id']}", headers=user["headers"]).json()["status"] == "failed"
        assert client.get(f"{CP}/payments/nope", headers=user["headers"]).status_code == 404

        item = payment(PACK, "one_time")
        agg.payments[user["id"]].append(item)
        webhook(client, callback(user["id"]))
        r = client.get(f"{CP}/payments/{item['payment_id']}", headers=other["headers"])
        assert r.status_code == 404

    def test_provider_down(self, client, agg):
        user = register(client)
        agg.down = True
        assert client.get(f"{CP}/payments/x", headers=user["headers"]).status_code == 502


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------

class TestCancel:
    def test_cancel_active(self, client, agg):
        user = register(client)
        agg.payments[user["id"]] = [payment(WEEK, "subscription")]
        webhook(client, callback(user["id"]))
        agg.subscriptions[user["id"]] = [{"subscription_id": "s-old", "status": "canceled"},
                                         {"subscription_id": "s-1", "status": "active"}]
        r = client.post(f"{CP}/cancel", headers=user["headers"])
        assert r.status_code == 200, r.text
        assert r.json() == {"canceled": True, "status": "canceled", "canceledAt": "2026-12-17T00:00:00Z",
                            "alreadyCanceled": False, "willRenew": False}
        assert agg.canceled == ["s-1"]
        sub = crm_user(client, user["id"])["subscription"]
        assert sub["active"] is True  # access stays until the end of the paid period

    def test_nothing_to_cancel(self, client, agg):
        user = register(client)
        r = client.post(f"{CP}/cancel", headers=user["headers"])
        assert r.status_code == 200
        assert r.json()["canceled"] is False and r.json()["willRenew"] is False
        assert agg.canceled == []

    def test_app_store_plan_untouched(self, client, agg):
        user = register(client)
        grant = {"product_id": "com.aivoice.plus.monthly", "expires_in_days": 30, "grant_id": str(uuid.uuid4())}
        client.post(f"{P}/users/{user['id']}/subscription", json=grant, headers=H)
        agg.subscriptions[user["id"]] = [{"subscription_id": "s-2", "status": "active"}]
        r = client.post(f"{CP}/cancel", headers=user["headers"])
        assert r.json()["canceled"] is True and r.json()["willRenew"] is False

    def test_provider_down(self, client, agg):
        user = register(client)
        agg.down = True
        assert client.post(f"{CP}/cancel", headers=user["headers"]).status_code == 502


# ---------------------------------------------------------------------------
# CRM
# ---------------------------------------------------------------------------

class TestCrm:
    def test_credential_and_setting_overlay(self, client, agg):
        creds = {i["credential_id"]: i for i in client.get(f"{P}/credentials", headers=H).json()["items"]}
        item = creds["cloudpayments.api_token"]
        assert item["label"] == "API KEY CloudPayments" and item["group"] == "CloudPayments"
        assert item["source"] == "env" and item["configured"] is True and TOKEN not in json.dumps(creds)

        settings_items = {i["setting_id"]: i for i in client.get(f"{P}/settings", headers=H).json()["items"]}
        setting = settings_items["cloudpayments.app_id"]
        economics.BackendSetting.model_validate(setting)
        assert setting["label"] == "UUID CloudPayments" and setting["group"] == "CloudPayments"
        assert setting["value"] == APP_ID and setting["type"] == "string"
        assert setting["constraints"] == {"max_length": 128}

        user = register(client)
        set_credential(client, "token-crm-2")
        updated = set_setting(client, "app-crm-2")
        assert updated["previous_value"] == APP_ID and updated["changed"] is True
        try:
            client.post(f"{CP}/checkout", json={"productId": WEEK}, headers=user["headers"])
            request = agg.calls[-1]
            assert request.headers["authorization"] == "Bearer token-crm-2"
            assert agg.form(request)["app_id"] == "app-crm-2"
            agg.payments[user["id"]] = [payment(PACK, "one_time")]
            webhook(client, callback(user["id"]))
            assert agg.calls[-1].headers["authorization"] == "Bearer token-crm-2"
        finally:
            set_credential(client, None)
            set_setting(client, APP_ID)
        client.post(f"{CP}/checkout", json={"productId": WEEK}, headers=user["headers"])
        assert agg.calls[-1].headers["authorization"] == f"Bearer {TOKEN}"

    def test_setting_validation(self, client):
        for value in ("a b", "x" * 129, 5, None, True, "tab\tbed"):
            r = client.patch(f"{P}/settings/cloudpayments.app_id", json={"value": value}, headers=H)
            assert r.status_code == 400, value

    def test_payments_list_with_rub_amount(self, client, agg):
        user = register(client)
        agg.payments[user["id"]] = [payment(PACK, "one_time", amount="499.5", currency="rub")]
        webhook(client, callback(user["id"]))
        raw = client.get(f"{P}/users/{user['id']}/payments", headers=H).json()
        users.BackendUserPaymentsResponse.model_validate(raw)
        assert raw["total"] == 1
        item = raw["items"][0]
        assert item["title"] == PACK and item["amount"] == 499.5 and item["currency"] == "RUB"
        assert item["status"] == "success"

        listed = client.get(f"{P}/users", params={"search": user["id"]}, headers=H).json()["items"][0]
        assert listed["is_paid"] is True and listed["payments_count"] == 1
        detail = crm_user(client, user["id"])
        users.BackendUserDetailResponse.model_validate({**detail, **BACKEND})
        assert detail["subscription"]["last_payment_at"] is not None
        assert detail["subscription"]["last_payment_method"] == "cloudpayments"
        # USD revenue unchanged and still complete: the RUB payment is not a missing USD price
        assert detail["revenue"] is not None and detail["revenue"]["income_usd"] == 0

    def test_amount_falls_back_to_product_price(self, client, agg):
        user = register(client)
        item = payment(PACK, "one_time")
        item.pop("amount")
        item.pop("currency")
        agg.payments[user["id"]] = [item]
        webhook(client, callback(user["id"]))
        row = client.get(f"{P}/users/{user['id']}/payments", headers=H).json()["items"][0]
        assert row["amount"] == 999.0 and row["currency"] == "RUB"


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------

def test_helpers(client):
    from app.services import cloudpayments as cp

    now = datetime(2026, 1, 1)
    assert cp.subscription_expiry(now, "week_6.99_nottrial") == now + timedelta(days=7)
    assert cp.subscription_expiry(now, "YEAR_pro") == now + timedelta(days=365)
    assert cp.subscription_expiry(now, "vip") == now + timedelta(days=30)
    assert cp.looks_like_subscription("month_sub") and cp.looks_like_subscription("x_trial")
    assert not cp.looks_like_subscription("500_tokens_week") and not cp.looks_like_subscription("pack")
    assert cp.parse_callback_account(b"") == (None, "not_an_object")
    assert cp.parse_callback_account(b"{x") == (None, "invalid_json")
    uid = str(uuid.uuid4())
    raw = json.dumps({"Status": "completed", "OperationType": "payment", "AccountId": uid.upper()}).encode()
    assert cp.parse_callback_account(raw) == (uid, None)
