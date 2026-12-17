"""Broad CRM Admin API: every CRM-facing response validated against a verbatim
snapshot of the CRM schemas (tests/contract/crm_schemas, CRM commit 5d0cf97b),
auth, and behaviour of the writes (products, tariffs, settings, credentials)
and of provider cost accounting against a fake fal.ai.

Run with: pytest tests/test_crm_admin.py -v
Set CRM_TEST_DATABASE_URL to run against PostgreSQL instead of a temp SQLite file.
"""

import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.contract.crm_schemas import backend_costs as costs
from tests.contract.crm_schemas import backend_economics as economics
from tests.contract.crm_schemas import backend_user as users
from tests.contract.crm_schemas import credentials as crm_credentials

P = "/v1/admin"
H = {"X-Admin-Key": "test-admin-key", "X-Admin-Actor": f"crm:{uuid.UUID(int=1)}"}
ADAPTY = {"Authorization": "Bearer test-webhook-secret"}

CRM_FEATURES = {
    "products.read", "products.write_tokens", "products.write_archived", "products.write_default",
    "products.create", "products.delete", "pricing.read", "pricing.write_tokens",
    "settings.write", "requests.costs", "credentials.read", "credentials.write",
}
# what the CRM adds itself when it wraps a backend row
BACKEND = {"backend_id": str(uuid.UUID(int=0)), "backend_code": "", "backend_name": ""}

SPEECH = "fal-ai/minimax/speech-02-turbo"
VOICE_CHANGER = "fal-ai/elevenlabs/voice-changer"
DUBBING = "fal-ai/elevenlabs/dubbing"
ROUTER = "openrouter/router"
ROUTER_USAGE = {"prompt_tokens": 40, "completion_tokens": 227, "total_tokens": 267, "cost": 0.0005795}


@pytest.fixture(scope="module")
def client():
    from cryptography.fernet import Fernet

    tmp = tempfile.mkdtemp(prefix="aivoice_crm_test_")
    os.environ["DATABASE_URL"] = os.environ.get(
        "CRM_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp}/test.db"
    )
    os.environ["STORAGE_DIR"] = f"{tmp}/storage"
    os.environ["BASE_URL"] = "http://testserver"
    os.environ["ADMIN_API_KEY"] = "test-admin-key"
    os.environ["ADAPTY_WEBHOOK_SECRET"] = "test-webhook-secret"
    os.environ["CREDENTIALS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    os.environ["FAL_POLL_INTERVAL_SEC"] = "0.01"
    os.environ["MOCK_PROVIDER_DELAY_SEC"] = "0"
    # env wins over a developer's .env: no real provider key, the documented models
    os.environ["FAL_API_KEY"] = ""
    os.environ["FAL_SPEECH_MODEL"] = SPEECH
    os.environ["FAL_VC_MODEL"] = VOICE_CHANGER
    os.environ["FAL_DUBBING_MODEL"] = DUBBING
    os.environ["FAL_TEXT_MODEL"] = ROUTER
    from app.main import app

    with TestClient(app) as c:
        yield c
    for name in ("CREDENTIALS_ENCRYPTION_KEY", "FAL_POLL_INTERVAL_SEC", "MOCK_PROVIDER_DELAY_SEC"):
        os.environ.pop(name, None)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def check(schema, raw: dict, *, extra=frozenset(), absent=frozenset()):
    """model_validate plus the exact field difference in both directions."""
    fields = {field.alias or name for name, field in schema.model_fields.items()}
    assert set(raw) - fields == set(extra), f"{schema.__name__}: fields the CRM does not know"
    assert fields - set(raw) <= set(absent), f"{schema.__name__}: CRM fields not sent"
    return schema.model_validate(raw)


def get(client, path: str, **params) -> dict:
    r = client.get(P + path, params=params, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def register(client) -> dict:
    uid = str(uuid.uuid4())
    r = client.post("/v1/auth/register", json={"user_id": uid})
    assert r.status_code == 200, r.text
    return {"id": uid, "headers": {"Authorization": f"Bearer {r.json()['access_token']}"}}


def purchase(client, user_id: str, product: str, event_type="subscription_started", price=9.99,
             path="/v1/webhooks/adapty") -> dict:
    props = {
        "profile_event_id": str(uuid.uuid4()),
        "vendor_product_id": product,
        "subscription_expires_at": "2099-01-01T00:00:00Z",
        "store": "app_store",
        "environment": "Production",
    }
    if price is not None:
        props["price_usd"] = price
    r = client.post(path, headers=ADAPTY, json={
        "event_type": event_type, "customer_user_id": user_id, "event_properties": props,
    })
    assert r.status_code == 200, r.text
    return r.json()


def balance(client, user: dict) -> int:
    return client.get("/v1/me/credits", headers=user["headers"]).json()["balance"]


def wait_job(client, headers, job_id, timeout=30) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish")


def voice_id(client, user: dict) -> str:
    voices = client.get("/v1/voices", params={"feature": "tts"}, headers=user["headers"]).json()["voices"]
    return next(v["id"] for v in voices if not v["is_premium"])


def tts(client, user: dict, text: str) -> dict:
    r = client.post(
        "/v1/tts/generate", headers=user["headers"],
        json={"text": text, "voice_id": voice_id(client, user)},
    )
    assert r.status_code == 202, r.text
    return r.json()


def upload_wav(client, user: dict, endpoint: str, seconds: float = 2.0) -> str:
    from app.services import audio

    data = audio.generate_tone_wav(seconds)
    up = client.post(
        endpoint, headers=user["headers"],
        json={"filename": "t.wav", "mime_type": "audio/wav", "size_bytes": len(data)},
    ).json()
    assert client.put(up["upload_url"], content=data).status_code == 204
    return up["asset_id"]


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def fal_today(client) -> dict:
    day = today()
    items = get(client, "/costs/daily", date_from=day, date_to=day)["items"]
    return next((i for i in items if i["provider"] == "fal"), {"spend_usd": 0.0, "requests": 0})


class FakeFal:
    """fal.ai queue + storage + CDN behind an httpx transport."""

    def __init__(self):
        self.models: dict[str, str] = {}  # request_id -> model
        self.fail: set[str] = set()  # models whose result is an error
        self.keys: list[str] = []

    def submit(self, model: str) -> dict:
        rid = uuid.uuid4().hex
        self.models[rid] = model
        return {
            "request_id": rid,
            "status_url": f"https://queue.fal.run/requests/{rid}/status",
            "response_url": f"https://queue.fal.run/requests/{rid}",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        from app.services import audio

        host, path = request.url.host, request.url.path
        if host == "rest.fal.ai":
            return httpx.Response(200, json={
                "upload_url": "https://upload.test/src", "file_url": "https://cdn.test/src.wav",
            })
        if host == "upload.test":
            return httpx.Response(200)
        if host == "cdn.test":
            return httpx.Response(
                200, content=audio.generate_tone_wav(2.0), headers={"content-type": "audio/wav"}
            )
        assert host == "queue.fal.run", host
        self.keys.append(request.headers.get("authorization", ""))
        if not path.startswith("/requests/"):
            return httpx.Response(200, json=self.submit(path.lstrip("/")))
        rid = path.split("/")[2]
        model = self.models.get(rid)
        if model is None:
            return httpx.Response(404, json={"status": "NOT_FOUND"})
        if path.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if model in self.fail:
            return httpx.Response(500, json={"detail": "boom"})
        if model == ROUTER:
            output = json.dumps({"detected_source_language": "en", "translated_text": "Hola"})
            return httpx.Response(200, json={"output": output, "usage": ROUTER_USAGE})
        body = {"audio": {"url": "https://cdn.test/out.wav"}}
        if model == SPEECH:
            body["duration_ms"] = 2000
        return httpx.Response(200, json=body, headers={"x-fal-billable-units": "1"})


@pytest.fixture
def fal(client, monkeypatch):
    """Real FalProvider against a fake fal; the key is set through the CRM."""
    fake = FakeFal()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(fake.handler), **kw),
    )
    key = f"fal-{uuid.uuid4().hex}"
    r = client.patch(f"{P}/credentials/fal.api_key", json={"value": key}, headers=H)
    assert r.status_code == 200, r.text
    fake.key = key
    yield fake
    client.patch(f"{P}/credentials/fal.api_key", json={"value": None}, headers=H)


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------

READ_PATHS = [
    "/users", "/users/x", "/users/x/payments", "/users/x/requests", "/stats", "/products",
    "/capabilities", "/pricing", "/settings", "/costs/daily", "/credentials",
]


class TestAuth:
    @pytest.mark.parametrize("path", READ_PATHS)
    def test_no_key_is_401(self, client, path):
        r = client.get(P + path)
        assert r.status_code == 401
        assert set(r.json()) == {"detail"}

    def test_wrong_key_is_401(self, client):
        assert client.get(P + "/products", headers={"X-Admin-Key": "wrong"}).status_code == 401
        assert client.get(P + "/products", headers={"X-Admin-Key": ""}).status_code == 401

    def test_writes_need_the_key(self, client):
        assert client.post(P + "/users/x/tokens", json={"amount": 1}).status_code == 401
        assert client.post(P + "/products", json={}).status_code == 401
        assert client.patch(P + "/pricing/tts", json={"tokens": 1}).status_code == 401
        assert client.patch(P + "/credentials/fal.api_key", json={"value": "x"}).status_code == 401

    def test_both_headers_are_accepted(self, client):
        assert client.get(P + "/products", headers={"X-Admin-Key": "test-admin-key"}).status_code == 200
        assert client.get(P + "/products", headers={"X-Admin-Api-Key": "test-admin-key"}).status_code == 200

    def test_empty_secret_fails_closed(self, client, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "admin_api_key", "")
        for headers in ({"X-Admin-Key": ""}, {"X-Admin-Key": "test-admin-key"}, {}):
            assert client.get(P + "/products", headers=headers).status_code == 401
        r = client.post(P + "/users/credits", json={"user_id": "x", "amount": 1},
                        headers={"X-Admin-Api-Key": ""})
        assert r.status_code == 401

    def test_legacy_endpoints_keep_working_with_either_header(self, client):
        user = register(client)
        for header in ("X-Admin-Api-Key", "X-Admin-Key"):
            r = client.post(
                P + "/users/credits", json={"user_id": user["id"], "amount": 5},
                headers={header: "test-admin-key"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["user_id"] == user["id"]
        r = client.post(
            P + "/users/subscription", json={"user_id": user["id"], "plan": "pro"},
            headers={"X-Admin-Key": "test-admin-key"},
        )
        assert r.status_code == 200 and r.json()["subscription"]["plan"] == "pro"
        # the legacy error envelope is unchanged
        r = client.post(P + "/users/credits", json={"user_id": user["id"], "amount": 5})
        assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"


# ---------------------------------------------------------------------------
# users v1
# ---------------------------------------------------------------------------

class TestUsers:
    def test_list_detail_payments_requests_stats(self, client):
        user = register(client)
        purchase(client, user["id"], "com.aivoice.plus.monthly", "subscription_started", 9.99)
        purchase(client, user["id"], "com.aivoice.plus.monthly", "subscription_renewed", 9.99)
        job = tts(client, user, "Contract test phrase.")
        assert wait_job(client, user["headers"], job["job"]["id"])["status"] == "completed"

        page = get(client, "/users", search=user["id"])
        assert page["total"] == 1
        item = page["items"][0]
        parsed = check(users.BackendUserItem, {**BACKEND, **item})
        assert parsed.id == user["id"] and parsed.is_paid
        assert parsed.payments_count == 2 and parsed.renewals_count == 1
        assert parsed.subscription_active and parsed.plan_id == "com.aivoice.plus.monthly"
        assert parsed.tokens == balance(client, user)
        assert parsed.registered_at.tzinfo is not None

        detail = get(client, f"/users/{user['id']}")
        card = check(users.BackendUserDetailResponse, {**BACKEND, **detail})
        assert card.balance.tokens == balance(client, user)
        assert card.balance.credited_total - card.balance.spent_total == card.balance.tokens
        assert card.subscription.active and card.subscription.plan_id == "com.aivoice.plus.monthly"
        assert card.subscription.last_payment_method == "adapty"
        assert card.revenue is not None and card.revenue.income_usd == pytest.approx(19.98)
        assert card.revenue.api_cost_usd == 0  # mock provider: no paid call
        assert card.media_stats is None

        payments = get(client, f"/users/{user['id']}/payments")
        parsed = check(users.BackendUserPaymentsResponse, payments)
        assert parsed.total == 2
        for payment in payments["items"]:
            check(users.BackendUserPayment, payment)
        assert parsed.items[0].amount == pytest.approx(9.99) and parsed.items[0].currency == "USD"

        requests = get(client, f"/users/{user['id']}/requests")
        assert check(users.BackendUserRequestsResponse, requests).total == 1
        row = check(users.BackendUserRequest, requests["items"][0])
        assert row.endpoint == "tts" and row.status == "ok" and row.status_code == 200
        assert row.prompt_preview == "Contract test phrase."
        assert row.tokens_spent == job["credits_held"] or row.tokens_spent >= 1
        assert row.provider_cost_usd == 0 and row.refunded is False

        stats = get(client, "/stats")
        check(users.BackendUsersStats, stats, absent={"cr_percent"})
        assert stats["users_total"] >= 1 and stats["paid_users"] >= 1
        assert stats["payments_sum_usd"] >= 19.98

    def test_order_pagination_and_filters(self, client):
        first, second = register(client), register(client)
        purchase(client, second["id"], "com.aivoice.credits.600", "non_subscription_purchase", 4.99)
        page = get(client, "/users", limit=100)
        ids = [i["id"] for i in page["items"]]
        assert ids.index(second["id"]) < ids.index(first["id"])  # registered_at DESC
        stamps = [i["registered_at"] for i in page["items"]]
        assert stamps == sorted(stamps, reverse=True)
        assert len(get(client, "/users", limit=1, offset=1)["items"]) == 1
        assert client.get(P + "/users", params={"limit": 101}, headers=H).status_code == 422

        paid = {i["id"] for i in get(client, "/users", is_paid="true", limit=100)["items"]}
        unpaid = {i["id"] for i in get(client, "/users", is_paid="false", limit=100)["items"]}
        assert second["id"] in paid and first["id"] in unpaid and not paid & unpaid

        day = today()
        assert get(client, "/users", date_from=day, date_to=day)["total"] == page["total"]
        assert get(client, "/users", date_from="2099-01-01")["total"] == 0
        assert get(client, "/stats", date_to="2000-01-01") == {
            "users_total": 0, "paid_users": 0, "payments_sum_usd": 0,
        }
        assert client.get(P + "/users", params={"date_from": "nope"}, headers=H).status_code == 400

    def test_unknown_user_is_404(self, client):
        for path in ("/users/nobody", "/users/nobody/payments", "/users/nobody/requests"):
            r = client.get(P + path, headers=H)
            assert r.status_code == 404 and set(r.json()) == {"detail"}
        assert client.post(P + "/users/nobody/tokens", json={"amount": 1}, headers=H).status_code == 404

    def test_payment_without_price_stays_unknown(self, client):
        user = register(client)
        purchase(client, user["id"], "com.aivoice.credits.600", "non_subscription_purchase", None)
        payment = get(client, f"/users/{user['id']}/payments")["items"][0]
        assert payment["amount"] is None and payment["currency"] is None
        assert get(client, f"/users/{user['id']}")["revenue"] is None

    def test_tokens_credit_debit_and_floor(self, client):
        user = register(client)
        start = balance(client, user)
        body = users.AddBackendUserTokensRequest(amount=40).model_dump()
        r = client.post(f"{P}/users/{user['id']}/tokens", json=body, headers=H)
        assert r.status_code == 200, r.text
        assert check(users.BackendUserTokensResponse, r.json()).tokens == start + 40
        # not idempotent: the same call credits again
        r = client.post(f"{P}/users/{user['id']}/tokens", json=body, headers=H)
        assert r.json()["tokens"] == start + 80 == balance(client, user)

        r = client.post(f"{P}/users/{user['id']}/tokens", json={"amount": -30}, headers=H)
        assert r.json()["tokens"] == start + 50 == balance(client, user)
        r = client.post(f"{P}/users/{user['id']}/tokens", json={"amount": -(start + 51)}, headers=H)
        assert r.status_code == 400 and "detail" in r.json()
        assert client.post(f"{P}/users/{user['id']}/tokens", json={"amount": 0}, headers=H).status_code == 400
        assert balance(client, user) == start + 50

    def test_subscription_grant_is_idempotent(self, client):
        user = register(client)
        start = balance(client, user)
        products = get(client, "/products")["items"]
        assert products
        for product in products:
            users.BackendProduct.model_validate(product)
        body = users.GrantBackendUserSubscriptionRequest(
            product_id="com.aivoice.pro.monthly", expires_in_days=30, grant_id=str(uuid.uuid4()),
        ).model_dump()
        r = client.post(f"{P}/users/{user['id']}/subscription", json=body, headers=H)
        assert r.status_code == 200, r.text
        first = check(users.BackendUserGrantResponse, r.json())
        assert first.applied and first.subscription_active and first.tokens == start
        expires = first.subscription_expires_at
        assert timedelta(days=29) < expires - datetime.now(timezone.utc) < timedelta(days=31)
        sub = client.get("/v1/me/subscription", headers=user["headers"]).json()
        assert sub["plan"] == "pro" and sub["premium_voices"] is True

        r = client.post(f"{P}/users/{user['id']}/subscription", json=body, headers=H)
        again = check(users.BackendUserGrantResponse, r.json())
        assert again.applied is False and again.subscription_expires_at == expires
        assert get(client, f"/users/{user['id']}")["subscription"]["plan_id"] == "com.aivoice.pro.monthly"

        other = register(client)
        r = client.post(f"{P}/users/{other['id']}/subscription", json=body, headers=H)
        assert r.status_code == 409
        for product_id in ("com.aivoice.credits.600", "no.such.product"):
            r = client.post(
                f"{P}/users/{user['id']}/subscription", headers=H,
                json={"product_id": product_id, "expires_in_days": 30, "grant_id": str(uuid.uuid4())},
            )
            assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# economics
# ---------------------------------------------------------------------------

class TestEconomics:
    def test_capabilities(self, client, monkeypatch):
        raw = get(client, "/capabilities")
        parsed = check(economics.BackendEconomicsCapabilities, raw)
        assert set(parsed.features) <= CRM_FEATURES
        assert len(parsed.features) == len(set(parsed.features))
        assert {"credentials.read", "credentials.write", "requests.costs"} <= set(parsed.features)
        assert "products.write_default" not in parsed.features  # no such concept here
        check(economics.BackendEconomicsLimits, raw["limits"],
              absent={"product_avatar_tokens_max", "promo_credits_max"})

        from app.config import settings

        monkeypatch.setattr(settings, "credentials_encryption_key", None)
        features = get(client, "/capabilities")["features"]
        assert "credentials.read" in features and "credentials.write" not in features

    def test_products_catalog(self, client):
        grantable = get(client, "/products")
        assert set(grantable) == {"items"}
        assert {i["product_id"] for i in grantable["items"]} >= {
            "com.aivoice.plus.monthly", "com.aivoice.pro.monthly",
        }
        assert all(i["grantable"] for i in grantable["items"])
        everything = get(client, "/products", scope="all")["items"]
        for item in everything:
            check(economics.BackendEconomicsProduct, item, absent={"is_default"})
        by_id = {i["product_id"]: i for i in everything}
        assert by_id["com.aivoice.credits.600"]["tokens"] == 600
        assert by_id["com.aivoice.credits.600"]["grantable"] is False
        assert by_id["com.aivoice.plus.monthly"]["purchase_kind"] == "subscription"
        assert client.get(P + "/products", params={"scope": "x"}, headers=H).status_code == 422

    def test_created_product_grants_its_tokens_when_purchased(self, client):
        product_id = f"com.aivoice.credits.test{uuid.uuid4().hex[:6]}"
        request = economics.CreateBackendProductRequest(
            product_id=product_id, name="Test pack", purchase_kind="one_time", tokens=250,
        )
        user = register(client)
        start = balance(client, user)
        assert purchase(client, user["id"], product_id, "non_subscription_purchase")["reason"] == "unknown_product"

        body = request.model_dump(mode="json", exclude_none=True)
        created = client.post(P + "/products", json=body, headers=H)
        assert created.status_code == 201, created.text
        check(economics.BackendProductCreateResponse, created.json(), absent={"is_default"})
        assert client.post(P + "/products", json=body, headers=H).status_code == 409

        assert purchase(client, user["id"], product_id, "non_subscription_purchase")["status"] == "applied"
        assert balance(client, user) == start + 250

        patch = economics.UpdateBackendProductRequest(
            tokens=300, if_updated_at=created.json()["updated_at"],
        ).model_dump(mode="json", exclude_none=True)
        updated = client.patch(f"{P}/products/{product_id}", json=patch, headers=H)
        assert updated.status_code == 200, updated.text
        parsed = check(economics.BackendProductUpdateResponse, updated.json(), absent={"is_default"})
        assert parsed.previous_tokens == 250 and parsed.tokens == 300 and parsed.changed
        # the version moved: the same if_updated_at is now stale
        assert client.patch(f"{P}/products/{product_id}", json=patch, headers=H).status_code == 409
        same = client.patch(f"{P}/products/{product_id}", json={"tokens": 300}, headers=H).json()
        assert same["changed"] is False

        purchase(client, user["id"], product_id, "non_subscription_purchase")
        assert balance(client, user) == start + 550

        archived = client.patch(f"{P}/products/{product_id}", json={"archived": True}, headers=H).json()
        assert archived["archived"] is True and archived["tokens"] == 300
        listed = {i["product_id"]: i for i in get(client, "/products", scope="all")["items"]}
        assert listed[product_id]["archived"] is True

        assert client.delete(f"{P}/products/{product_id}", headers=H).status_code == 204
        assert product_id not in {i["product_id"] for i in get(client, "/products", scope="all")["items"]}
        assert client.delete(f"{P}/products/{product_id}", headers=H).status_code == 404
        assert purchase(client, user["id"], product_id, "non_subscription_purchase")["reason"] == "unknown_product"

    def test_config_product_tokens_are_what_a_purchase_grants(self, client):
        product_id = "com.aivoice.credits.3000"
        user = register(client)
        start = balance(client, user)
        r = client.patch(f"{P}/products/{product_id}", json={"tokens": 3100}, headers=H)
        assert r.status_code == 200 and r.json()["previous_tokens"] == 3000
        try:
            purchase(client, user["id"], product_id, "non_subscription_purchase")
            assert balance(client, user) == start + 3100
        finally:
            client.patch(f"{P}/products/{product_id}", json={"tokens": 3000}, headers=H)
        r = client.delete(f"{P}/products/{product_id}", headers=H)
        assert r.status_code == 400 and "detail" in r.json()

    def test_created_subscription_product(self, client):
        product_id = f"com.aivoice.pro.yearly{uuid.uuid4().hex[:6]}"
        body = {"product_id": product_id, "name": "Pro yearly", "purchase_kind": "subscription", "tokens": 9000}
        assert client.post(P + "/products", json=body, headers=H).status_code == 201
        user = register(client)
        start = balance(client, user)
        purchase(client, user["id"], product_id, "subscription_started", 59.99)
        assert balance(client, user) == start + 9000
        assert client.get("/v1/me/subscription", headers=user["headers"]).json()["plan"] == "pro"
        credits = client.get("/v1/me/credits", headers=user["headers"]).json()
        assert credits["monthly_grant"] == 9000
        assert product_id in {i["product_id"] for i in get(client, "/products")["items"]}
        assert get(client, "/users", search=user["id"])["items"][0]["plan_id"] == product_id
        client.delete(f"{P}/products/{product_id}", headers=H)

    def test_product_writes_reject_what_the_service_lacks(self, client):
        base = {"product_id": "x.y", "name": "X", "purchase_kind": "one_time", "tokens": 1}
        for extra in ({"avatar_tokens": 5}, {"is_default": True}):
            assert client.post(P + "/products", json={**base, **extra}, headers=H).status_code == 400
            r = client.patch(f"{P}/products/com.aivoice.credits.600", json={"tokens": 1, **extra}, headers=H)
            assert r.status_code == 400
        assert client.patch(f"{P}/products/no.such", json={"tokens": 1}, headers=H).status_code == 400
        assert client.patch(f"{P}/products/com.aivoice.credits.600", json={}, headers=H).status_code == 400
        r = client.patch(f"{P}/products/com.aivoice.credits.600", json={"tokens": 10**9}, headers=H)
        assert r.status_code == 400
        assert client.post(P + "/products", json={**base, "product_id": "a b"}, headers=H).status_code == 422

    def test_tariff_change_is_the_rate_charged(self, client):
        raw = get(client, "/pricing")
        assert set(raw) == {"items"}
        tariffs = {t["tariff_id"]: check(economics.BackendEconomicsTariff, t) for t in raw["items"]}
        assert set(tariffs) == {"tts", "voice_change", "dubbing"}
        assert tariffs["tts"].tokens == 1 and tariffs["dubbing"].tokens == 2
        assert tariffs["dubbing"].model == DUBBING and tariffs["dubbing"].unit == "second"

        user = register(client)
        text = "x" * 45  # 3 estimated seconds
        before = tts(client, user, text)
        assert before["credits_held"] == 3
        wait_job(client, user["headers"], before["job"]["id"])

        body = economics.UpdateBackendTariffRequest(tokens=2.5).model_dump(mode="json", exclude_none=True)
        r = client.patch(f"{P}/pricing/tts", json=body, headers=H)
        assert r.status_code == 200, r.text
        parsed = check(economics.BackendTariffUpdateResponse, r.json())
        assert parsed.previous_tokens == 1 and parsed.tokens == 2.5 and parsed.changed
        try:
            start = balance(client, user)
            after = tts(client, user, text)
            assert after["credits_held"] == 8  # ceil(3 * 2.5)
            done = wait_job(client, user["headers"], after["job"]["id"])
            assert done["status"] == "completed"
            assert start - balance(client, user) == 8
            stale = {"tokens": 3, "if_updated_at": "2020-01-01T00:00:00Z"}
            assert client.patch(f"{P}/pricing/tts", json=stale, headers=H).status_code == 409
            fresh = {"tokens": 0, "if_updated_at": r.json()["updated_at"]}
            assert client.patch(f"{P}/pricing/tts", json=fresh, headers=H).status_code == 200
            assert tts(client, user, text)["credits_held"] == 0
        finally:
            client.patch(f"{P}/pricing/tts", json={"tokens": 1}, headers=H)
        assert tts(client, user, text)["credits_held"] == 3

        assert client.patch(f"{P}/pricing/nope", json={"tokens": 1}, headers=H).status_code == 400
        assert client.patch(f"{P}/pricing/tts", json={"tokens": 1.001}, headers=H).status_code == 400
        assert client.patch(f"{P}/pricing/tts", json={"tokens": 5000}, headers=H).status_code == 400
        assert client.patch(f"{P}/pricing/tts", json={"tokens": -1}, headers=H).status_code == 422

    def test_dubbing_tariff(self, client):
        user = register(client)
        client.post(f"{P}/users/{user['id']}/tokens", json={"amount": 100}, headers=H)

        def start_dubbing() -> int:
            asset = upload_wav(client, user, "/v1/dubbing/upload")
            r = client.post("/v1/dubbing/start", headers=user["headers"],
                            json={"asset_id": asset, "target_language": "es"})
            assert r.status_code == 202, r.text
            wait_job(client, user["headers"], r.json()["job"]["id"])
            return r.json()["credits_held"]

        assert start_dubbing() == 4  # 2 s * 2
        client.patch(f"{P}/pricing/dubbing", json={"tokens": 3}, headers=H)
        try:
            assert start_dubbing() == 6
        finally:
            client.patch(f"{P}/pricing/dubbing", json={"tokens": 2}, headers=H)

    def test_settings_are_honoured(self, client):
        raw = get(client, "/settings")
        assert set(raw) == {"items"}
        items = {i["setting_id"]: check(economics.BackendSetting, i, absent={"options"}) for i in raw["items"]}
        assert items["signup_grant"].value == "60" and items["signup_grant"].type == "string"
        assert items["rl_translate.free"].value == "20" and items["rl_translate.paid"].value == "500"

        body = economics.UpdateBackendSettingRequest(value="77").model_dump(mode="json", exclude_none=True)
        r = client.patch(f"{P}/settings/signup_grant", json=body, headers=H)
        assert r.status_code == 200, r.text
        parsed = check(economics.BackendSettingUpdateResponse, r.json(), absent={"options"})
        assert parsed.previous_value == "60" and parsed.value == "77" and parsed.changed
        try:
            assert balance(client, register(client)) == 77
            assert client.patch(f"{P}/settings/signup_grant", json={"value": "77"}, headers=H).json()["changed"] is False
            stale = {"value": "1", "if_updated_at": "2020-01-01T00:00:00Z"}
            assert client.patch(f"{P}/settings/signup_grant", json=stale, headers=H).status_code == 409
        finally:
            client.patch(f"{P}/settings/signup_grant", json={"value": "60"}, headers=H)
        assert balance(client, register(client)) == 60

        user = register(client)
        preview = {"text": "twelve chars", "voice_id": voice_id(client, user)}
        assert client.post("/v1/tts/preview", json=preview, headers=user["headers"]).status_code == 202
        client.patch(f"{P}/settings/preview_text_max", json={"value": "5"}, headers=H)
        try:
            r = client.post("/v1/tts/preview", json=preview, headers=user["headers"])
            assert r.status_code == 400 and r.json()["error"]["details"]["max"] == 5
        finally:
            client.patch(f"{P}/settings/preview_text_max", json={"value": "300"}, headers=H)

        client.patch(f"{P}/settings/rl_translate.free", json={"value": "1"}, headers=H)
        try:
            translate = {"text": "hi", "target_language": "es"}
            assert client.post("/v1/translate/text", json=translate, headers=user["headers"]).status_code == 200
            assert client.post("/v1/translate/text", json=translate, headers=user["headers"]).status_code == 429
            assert get(client, "/settings")["items"] != raw["items"]
        finally:
            client.patch(f"{P}/settings/rl_translate.free", json={"value": "20"}, headers=H)

        for value in ("abc", "-1", "999999999", True, None, 1.5):
            r = client.patch(f"{P}/settings/signup_grant", json={"value": value}, headers=H)
            assert r.status_code == 400, value
        assert client.patch(f"{P}/settings/secret_key", json={"value": "1"}, headers=H).status_code == 400


# ---------------------------------------------------------------------------
# costs
# ---------------------------------------------------------------------------

class TestCosts:
    def test_period_validation(self, client):
        for params in (
            {}, {"date_from": "2026-01-01"}, {"date_to": "2026-01-01"},
            {"date_from": "2026-01-02", "date_to": "2026-01-01"},
            {"date_from": "2026-01-01", "date_to": "2026-04-03"},  # 93 days
            {"date_from": "2026-1-1", "date_to": "2026-01-02"},
            {"date_from": "2026-01-01T00:00:00", "date_to": "2026-01-02"},
        ):
            r = client.get(P + "/costs/daily", params=params, headers=H)
            assert r.status_code == 400 and set(r.json()) == {"detail"}, params
        ok = get(client, "/costs/daily", date_from="2026-01-01", date_to="2026-04-02")  # 92 days
        assert ok == {"total": 0, "items": []}

    def test_mock_provider_costs_nothing(self, client):
        before = fal_today(client)
        user = register(client)
        wait_job(client, user["headers"], tts(client, user, "No paid call here.")["job"]["id"])
        assert fal_today(client) == before

    def test_every_fal_call_is_costed(self, client, fal):
        user = register(client)
        client.post(f"{P}/users/{user['id']}/tokens", json={"amount": 100}, headers=H)
        before = fal_today(client)

        text = "Costing test phrase, forty-one characters"
        job = tts(client, user, text)
        assert wait_job(client, user["headers"], job["job"]["id"])["status"] == "completed"
        expected = len(text) * 0.06 / 1000

        asset = upload_wav(client, user, "/v1/voice-changer/upload")
        voices = client.get("/v1/voices", params={"feature": "voice_changer"}, headers=user["headers"]).json()
        vc_voice = next(v["id"] for v in voices["voices"] if not v["is_premium"])
        r = client.post("/v1/voice-changer/convert", headers=user["headers"],
                        json={"asset_id": asset, "voice_id": vc_voice})
        assert r.status_code == 202, r.text
        assert wait_job(client, user["headers"], r.json()["job"]["id"])["status"] == "completed"
        expected += 2.0 / 60 * 0.3

        asset = upload_wav(client, user, "/v1/dubbing/upload")
        r = client.post("/v1/dubbing/start", headers=user["headers"],
                        json={"asset_id": asset, "target_language": "es"})
        assert wait_job(client, user["headers"], r.json()["job"]["id"])["status"] == "completed"
        expected += 0.6  # 2 s is billed as one started minute

        r = client.post("/v1/translate/text", headers=user["headers"],
                        json={"text": "Hello", "target_language": "es"})
        assert r.status_code == 200 and r.json()["translated_text"] == "Hola"
        expected += ROUTER_USAGE["cost"]

        day = today()
        page = get(client, "/costs/daily", date_from=day, date_to=day)
        parsed = check(costs.BackendDailyCostsPage, page)
        for item in page["items"]:
            check(costs.BackendDailyCostItem, item)
        row = next(i for i in parsed.items if i.provider == "fal")
        assert row.cost_date.isoformat() == day
        assert row.requests == before["requests"] + 4
        assert row.spend_usd == pytest.approx(before["spend_usd"] + expected, abs=1e-7)
        assert row.tokens is None  # audio calls have no token count
        assert set(fal.keys) == {f"Key {fal.key}"}  # the CRM-set key is the one used

        history = get(client, f"/users/{user['id']}/requests")
        rows = {r["endpoint"]: check(users.BackendUserRequest, r) for r in history["items"]}
        assert set(rows) == {"tts", "voice_change", "dubbing", "translate"}
        assert rows["tts"].provider_cost_usd == pytest.approx(len(text) * 0.06 / 1000)
        assert rows["voice_change"].provider_cost_usd == pytest.approx(0.01)
        assert rows["dubbing"].provider_cost_usd == pytest.approx(0.6)
        assert rows["translate"].provider_cost_usd == pytest.approx(ROUTER_USAGE["cost"])
        assert all(r.provider_cost_estimated is False for r in rows.values())
        assert rows["dubbing"].tokens_spent == 4 and rows["translate"].tokens_spent == 0

        revenue = get(client, f"/users/{user['id']}")["revenue"]
        check(users.BackendUserRevenue, revenue)
        assert revenue["providers"] == {"fal": pytest.approx(expected, abs=1e-7)}
        assert revenue["api_cost_usd"] == pytest.approx(expected, abs=1e-7)

    def test_failed_call_is_recorded_as_free_and_refunded(self, client, fal):
        fal.fail.add(SPEECH)
        user = register(client)
        before = fal_today(client)
        job = tts(client, user, "This one fails upstream.")
        assert wait_job(client, user["headers"], job["job"]["id"])["status"] == "failed"
        after = fal_today(client)
        assert after["requests"] == before["requests"] + 1
        assert after["spend_usd"] == pytest.approx(before["spend_usd"])
        row = check(users.BackendUserRequest, get(client, f"/users/{user['id']}/requests")["items"][0])
        assert row.status == "error" and row.refunded is True
        assert row.tokens_spent == job["credits_held"] and row.provider_cost_usd == 0

    def test_unpriced_model_is_unmeasured_not_zero(self, client, fal, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "fal_speech_model", "fal-ai/some/new-model")
        user = register(client)
        job = tts(client, user, "Priced by nobody.")
        assert wait_job(client, user["headers"], job["job"]["id"])["status"] == "completed"
        row = get(client, f"/users/{user['id']}/requests")["items"][0]
        assert row["provider_cost_usd"] is None and row["provider_cost_estimated"] is None
        assert get(client, f"/users/{user['id']}")["revenue"] is None
        today_row = fal_today(client)
        assert today_row["spend_usd"] is None and today_row["requests"] >= 1
        # keep the shared day measurable for the tests that follow
        self._drop_unpriced(client)

    @staticmethod
    def _drop_unpriced(client):
        from sqlalchemy import delete

        from app.db import SessionMaker
        from app.models import ProviderUsage

        async def run():
            async with SessionMaker() as db:
                await db.execute(delete(ProviderUsage).where(ProviderUsage.model == "fal-ai/some/new-model"))
                await db.commit()

        client.portal.call(run)

    def test_untracked_history_is_unmeasured(self, client):
        """A job created before usage was recorded has an unknown cost, not 0."""
        from sqlalchemy import update

        from app.db import SessionMaker
        from app.models import RenderJob

        user = register(client)
        job_id = tts(client, user, "Legacy job.")["job"]["id"]
        wait_job(client, user["headers"], job_id)

        async def run():
            async with SessionMaker() as db:
                await db.execute(update(RenderJob).where(RenderJob.id == job_id).values(cost_tracked=False))
                await db.commit()

        client.portal.call(run)
        assert get(client, f"/users/{user['id']}/requests")["items"][0]["provider_cost_usd"] is None
        assert get(client, f"/users/{user['id']}")["revenue"] is None

    def test_reconciliation_costs_calls_the_worker_never_finished(self, client, fal):
        from app.db import SessionMaker
        from app.models import ProviderUsage
        from app.services import provider_costs

        now = datetime(2026, 3, 10, 12, 0, 0)
        fal.fail.add(VOICE_CHANGER)

        def row(model, units, created, known=True):
            urls = fal.submit(model) if known else {
                "request_id": "gone", "status_url": "https://queue.fal.run/requests/gone/status",
                "response_url": "https://queue.fal.run/requests/gone",
            }
            return ProviderUsage(
                provider="fal", model=model, operation="dubbing", unit="minutes", units=units,
                status="pending", created_at=created, **urls,
            )

        async def seed():
            async with SessionMaker() as db:
                db.add_all([
                    row(DUBBING, 1.5, datetime(2026, 3, 10, 9)),         # finished: 2 started minutes
                    row(VOICE_CHANGER, 1.0, datetime(2026, 3, 10, 9)),   # failed upstream: free
                    row(DUBBING, 1.0, datetime(2026, 3, 10, 11, 30)),    # may still be running
                    row(DUBBING, 1.0, datetime(2026, 3, 8, 9), False),   # outcome lost for good
                    row(DUBBING, 1.0, datetime(2026, 3, 10, 8), False),  # unknown yet, keep trying
                ])
                await db.commit()

        client.portal.call(seed)
        assert get(client, "/costs/daily", date_from="2026-03-08", date_to="2026-03-10")["items"] == []

        assert client.portal.call(provider_costs.reconcile_once, fal.key, now) == 3
        page = get(client, "/costs/daily", date_from="2026-03-08", date_to="2026-03-10")
        check(costs.BackendDailyCostsPage, page)
        assert page == {"total": 2, "items": [
            {"date": "2026-03-08", "provider": "fal", "spend_usd": None, "requests": 1, "tokens": None},
            {"date": "2026-03-10", "provider": "fal", "spend_usd": 1.2, "requests": 2, "tokens": None},
        ]}
        assert get(client, "/costs/daily", date_from="2026-03-08", date_to="2026-03-10", limit=1, offset=1) == {
            "total": 2, "items": page["items"][1:],
        }
        # without a key nothing can be learned, and nothing is guessed
        assert client.portal.call(provider_costs.reconcile_once, None, now) == 0

    def test_price_table(self):
        from decimal import Decimal

        from app.services import provider_costs as pc

        assert pc.cost_usd(SPEECH, 1000) == Decimal("0.06")
        assert pc.cost_usd(SPEECH, 1) == Decimal("0.00006")
        assert pc.cost_usd(VOICE_CHANGER, 1) == Decimal("0.3")
        assert pc.cost_usd(VOICE_CHANGER, 0.5) == Decimal("0.15")
        assert pc.cost_usd(DUBBING, 1) == pc.cost_usd(DUBBING, 0.01) == Decimal("0.6")
        assert pc.cost_usd(DUBBING, 1.01) == Decimal("1.2")
        assert pc.cost_usd("fal-ai/unknown", 10) is None and pc.cost_usd(SPEECH, None) is None
        assert pc.units_for(DUBBING, seconds=90) == 1.5 and pc.units_for(SPEECH, characters=7) == 7
        assert set(pc.FAL_PRICES) == {SPEECH, VOICE_CHANGER, DUBBING}


# ---------------------------------------------------------------------------
# credentials
# ---------------------------------------------------------------------------

class TestCredentials:
    TRANSIT = {"credential_id", "label", "group", "description", "configured", "source",
               "fingerprint", "updated_at"}

    @staticmethod
    def crm_item(item: dict) -> economics.BackendCredentialItem:
        """BackendCredentialsService._item of the CRM for a credential without a binding."""
        return economics.BackendCredentialItem(
            credential_id=str(item["credential_id"]),
            label=crm_credentials._opt_str(item.get("label")) or item["credential_id"],
            group=crm_credentials._opt_str(item.get("group")),
            description=crm_credentials._opt_str(item.get("description")),
            configured=item.get("configured") is True,
            source=crm_credentials._opt_str(item.get("source")) or "unset",
            fingerprint=crm_credentials._opt_str(item.get("fingerprint")),
            updated_at=crm_credentials._parse_time(item.get("updated_at")),
            binding=None, drift=False, supported=True,
        )

    def test_list(self, client):
        raw = get(client, "/credentials")
        assert set(raw) == {"items"}
        items = {i["credential_id"]: i for i in crm_credentials.credential_items(raw)}
        assert set(items) == {"fal.api_key", "adapty.webhook_secret", "cloudpayments.api_token"}
        for item in items.values():
            assert set(item) == self.TRANSIT | {"constraints"}
            self.crm_item(item)
        assert items["fal.api_key"]["source"] == "unset" and items["fal.api_key"]["configured"] is False
        adapty = items["adapty.webhook_secret"]
        assert adapty["source"] == "env" and adapty["configured"] is True
        assert adapty["fingerprint"] == crm_credentials.value_fingerprint("test-webhook-secret")
        assert "test-webhook-secret" not in json.dumps(raw)

    def test_write_disable_reset(self, client):
        credential_id = crm_credentials.ADAPTY_WEBHOOK_SECRET
        value = crm_credentials.generate_credential_value(credential_id)
        user = register(client)
        try:
            written = client.patch(f"{P}/credentials/{credential_id}", json={"value": value}, headers=H)
            assert written.status_code == 200, written.text
            assert value not in written.text
            assert crm_credentials.verify_window(written.json()) == 0
            after = crm_credentials.find_item(get(client, "/credentials"), credential_id)
            assert crm_credentials.instance_matches(after, value)
            assert self.crm_item(after).updated_at is not None

            # the running webhook honours the new secret and rejects the old one
            body = {"event_type": "subscription_started", "customer_user_id": user["id"],
                    "event_properties": {"profile_event_id": str(uuid.uuid4()),
                                         "vendor_product_id": "com.aivoice.plus.monthly"}}
            assert client.post("/v1/webhooks/adapty", json=body, headers=ADAPTY).status_code == 401
            r = client.post("/v1/webhooks/adapty", json=body, headers={"Authorization": f"Bearer {value}"})
            assert r.status_code == 200 and r.json()["status"] == "applied"

            client.patch(f"{P}/credentials/{credential_id}", json={"value": ""}, headers=H)
            after = crm_credentials.find_item(get(client, "/credentials"), credential_id)
            assert crm_credentials.instance_matches(after, "")
        finally:
            reset = client.patch(f"{P}/credentials/{credential_id}", json={"value": None}, headers=H)
        assert reset.status_code == 200
        after = crm_credentials.find_item(get(client, "/credentials"), credential_id)
        assert after["source"] == "env"
        assert client.post("/v1/webhooks/adapty", json={}, headers=ADAPTY).status_code == 200

    def test_rejections(self, client, monkeypatch):
        assert client.patch(f"{P}/credentials/openai.api_key", json={"value": "x"}, headers=H).status_code == 400
        assert client.patch(f"{P}/credentials/fal.api_key", json={"value": "a b"}, headers=H).status_code == 400
        assert client.patch(f"{P}/credentials/fal.api_key", json={}, headers=H).status_code == 422

        from app.config import settings

        monkeypatch.setattr(settings, "credentials_encryption_key", None)
        r = client.patch(f"{P}/credentials/fal.api_key", json={"value": "secret-value"}, headers=H)
        assert r.status_code == 503 and "secret-value" not in r.text
        assert crm_credentials.find_item(get(client, "/credentials"), "fal.api_key")["source"] == "unset"


# ---------------------------------------------------------------------------
# Adapty
# ---------------------------------------------------------------------------

class TestAdapty:
    def test_contract_webhook_path(self, client):
        user = register(client)
        start = balance(client, user)
        result = purchase(client, user["id"], "com.aivoice.credits.600", "non_subscription_purchase",
                          4.99, path="/v1/billing/adapty/webhook")
        assert result["status"] == "applied"
        assert balance(client, user) == start + 600
        assert client.post("/v1/billing/adapty/webhook", json={}).status_code == 401
        r = client.post("/v1/billing/adapty/webhook", json={}, headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401

    def test_real_payload_shape_is_deduplicated(self, client):
        """Adapty sends the event id as event_properties.profile_event_id."""
        user = register(client)
        start = balance(client, user)
        body = {
            "event_type": "non_subscription_purchase", "customer_user_id": user["id"],
            "event_properties": {"profile_event_id": str(uuid.uuid4()), "price_usd": 4.99,
                                 "vendor_product_id": "com.aivoice.credits.600"},
        }
        assert client.post("/v1/webhooks/adapty", json=body, headers=ADAPTY).json()["status"] == "applied"
        assert client.post("/v1/webhooks/adapty", json=body, headers=ADAPTY).json()["status"] == "duplicate"
        assert balance(client, user) == start + 600
        assert get(client, f"/users/{user['id']}/payments")["total"] == 1
