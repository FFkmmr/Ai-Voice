"""End-to-end smoke test over ASGI: auth -> credits -> TTS -> editor ->
variants -> project render -> voice changer -> dubbing -> translate ->
pronunciation -> billing. Runs against SQLite + local storage + MockProvider."""

import os
import tempfile
import time

# isolate test env BEFORE importing the app (settings load at import)
_tmp = tempfile.mkdtemp(prefix="aivoice_smoke_test_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/test.db"
os.environ["STORAGE_DIR"] = f"{_tmp}/storage"
os.environ["BASE_URL"] = "http://testserver"
os.environ["FAL_API_KEY"] = ""  # force MockProvider even if .env has a real key
os.environ["ADMIN_API_KEY"] = "test-admin-key"  # do not depend on .env value
os.environ["ADAPTY_WEBHOOK_SECRET"] = "test-webhook-secret"

ADAPTY_HEADERS = {"Authorization": "Bearer test-webhook-secret"}

import pytest
from fastapi.testclient import TestClient
from app.services import audio  # no app.config dependency — safe to import early


@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def auth(client):
    r = client.post(
        "/v1/auth/email/signup",
        json={"email": "demo@example.com", "password": "password123"},
    )
    assert r.status_code == 200, r.text
    tokens = r.json()
    assert tokens["is_new_user"] is True
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def wait_job(client, headers, job_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/v1/jobs/{job_id}", headers=headers)
        assert r.status_code == 200, r.text
        job = r.json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} did not finish in {timeout}s")


def pick_voice(client, headers, feature="tts", premium=False, language=None):
    r = client.get("/v1/voices", params={"feature": feature}, headers=headers)
    assert r.status_code == 200, r.text
    voices = r.json()["voices"]
    for v in voices:
        if v["is_premium"] == premium and (language is None or v["language"] == language):
            return v
    raise AssertionError("no suitable voice in seed")


def test_credits_after_signup(client, auth):
    r = client.get("/v1/me/credits", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["balance"] == 60
    assert body["available"] == 60


def test_premium_voice_blocked_on_free(client, auth):
    premium = pick_voice(client, auth, premium=True)
    r = client.post(
        "/v1/tts/generate",
        json={"text": "Hello", "voice_id": premium["id"]},
        headers=auth,
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "PREMIUM_VOICE_REQUIRED"


def test_insufficient_credits(client, auth):
    voice = pick_voice(client, auth)
    r = client.post(
        "/v1/tts/generate",
        json={"text": "x" * 1800, "voice_id": voice["id"]},  # ~120 credits > 60
        headers=auth,
    )
    assert r.status_code == 402, r.text
    err = r.json()["error"]
    assert err["code"] == "INSUFFICIENT_CREDITS"
    assert err["details"]["required"] > err["details"]["balance"]


def test_billing_purchase_idempotent(client, auth):
    """Upgrade via Adapty webhook. Sending the same event_id twice must not double-grant."""
    import uuid as _uuid
    # get user_id from /me
    me = client.get("/v1/me", headers=auth).json()
    user_id = me["id"]
    event_id = f"smoke-{_uuid.uuid4().hex}"

    event = {
        "event_type": "subscription_initial_purchase",
        "event_id": event_id,
        "customer_user_id": user_id,
        "vendor_product_id": "com.aivoice.plus.monthly",
        "expires_at": "2027-01-01T00:00:00Z",
    }
    r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "applied"

    sub = client.get("/v1/me/subscription", headers=auth).json()
    assert sub["plan"] == "plus"
    balance_1 = client.get("/v1/me/credits", headers=auth).json()["balance"]
    assert balance_1 == 60 + 1800

    # retry of the same event_id must not double-grant
    r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
    assert r.json()["status"] == "duplicate"
    balance_2 = client.get("/v1/me/credits", headers=auth).json()["balance"]
    assert balance_2 == balance_1


def test_tts_flow_and_editor(client, auth):
    voice = pick_voice(client, auth)

    # quick create
    r = client.post(
        "/v1/tts/generate",
        json={"text": "Welcome to the show.", "voice_id": voice["id"], "title": "Demo"},
        headers=auth,
    )
    assert r.status_code == 202, r.text
    accepted = r.json()
    project_id, block_id = accepted["project_id"], accepted["block_id"]
    assert accepted["credits_held"] >= 1

    job = wait_job(client, auth, accepted["job"]["id"])
    assert job["status"] == "completed", job
    assert job["credits_charged"] >= 1
    url = job["output_asset"]["download_url"]

    # signed download works and is a playable wav
    r = client.get(url)
    assert r.status_code == 200
    assert r.content[:4] == b"RIFF"

    # project detail: block ready, not stale
    r = client.get(f"/v1/projects/{project_id}", headers=auth)
    project = r.json()
    assert project["status"] == "ready"
    block = project["blocks"][0]
    assert block["active_variant_id"] is not None
    assert block["is_stale"] is False

    # edit -> stale -> rerender -> fresh
    r = client.patch(f"/v1/blocks/{block_id}", json={"text": "New text here."}, headers=auth)
    assert r.json()["is_stale"] is True
    r = client.post(f"/v1/blocks/{block_id}/rerender", headers=auth)
    assert r.status_code == 202, r.text
    job = wait_job(client, auth, r.json()["job"]["id"])
    assert job["status"] == "completed"
    r = client.get(f"/v1/projects/{project_id}", headers=auth)
    assert r.json()["blocks"][0]["is_stale"] is False

    # A/B variant without auto-activation, then select
    r = client.post(f"/v1/blocks/{block_id}/variants", json={"speed": 1.5}, headers=auth)
    assert r.status_code == 202, r.text
    variant_job = wait_job(client, auth, r.json()["job"]["id"])
    new_variant_id = variant_job["variant_id"]
    r = client.get(f"/v1/projects/{project_id}", headers=auth)
    assert r.json()["blocks"][0]["active_variant_id"] != new_variant_id
    r = client.post(
        f"/v1/blocks/{block_id}/select-variant",
        json={"variant_id": new_variant_id},
        headers=auth,
    )
    assert r.json()["active_variant_id"] == new_variant_id

    # second block + project render (free) + export
    r = client.post(
        f"/v1/projects/{project_id}/blocks",
        json={"text": "Second block.", "pauses": {"before_ms": 300, "after_ms": 0, "inline": []}},
        headers=auth,
    )
    assert r.status_code == 201, r.text
    block2_id = r.json()["id"]
    # render must refuse while block 2 has no variant
    r = client.post(f"/v1/projects/{project_id}/render", headers=auth)
    assert r.status_code == 409
    assert block2_id in r.json()["error"]["details"]["blocks_without_variant"]

    r = client.post(f"/v1/blocks/{block2_id}/rerender", headers=auth)
    wait_job(client, auth, r.json()["job"]["id"])
    r = client.post(f"/v1/projects/{project_id}/render", headers=auth)
    assert r.status_code == 202, r.text
    render_job = wait_job(client, auth, r.json()["job"]["id"])
    assert render_job["status"] == "completed"
    assert render_job["credits_charged"] == 0  # stitching is free

    # wav export of a wav asset -> direct 200 link
    asset_id = render_job["output_asset"]["id"]
    r = client.post("/v1/assets/export", json={"asset_id": asset_id, "format": "wav"}, headers=auth)
    assert r.status_code == 200, r.text
    assert "download_url" in r.json()


def _upload(client, auth, endpoint, data, mime):
    r = client.post(
        endpoint,
        json={"filename": "input.wav", "mime_type": mime, "size_bytes": len(data)},
        headers=auth,
    )
    assert r.status_code == 201, r.text
    up = r.json()
    r = client.put(up["upload_url"], content=data)
    assert r.status_code == 204, r.text
    return up["asset_id"]


def test_voice_changer_flow(client, auth):
    voice = pick_voice(client, auth, feature="voice_changer")
    data = audio.generate_tone_wav(2.0)
    asset_id = _upload(client, auth, "/v1/voice-changer/upload", data, "audio/wav")

    r = client.post(
        "/v1/voice-changer/convert",
        json={"asset_id": asset_id, "voice_id": voice["id"], "title": "VC demo"},
        headers=auth,
    )
    assert r.status_code == 202, r.text
    job = wait_job(client, auth, r.json()["job"]["id"])
    assert job["status"] == "completed"
    assert job["output_asset"]["duration"] == pytest.approx(2.0, abs=0.1)


def test_dubbing_flow(client, auth):
    data = audio.generate_tone_wav(3.0)
    asset_id = _upload(client, auth, "/v1/dubbing/upload", data, "audio/wav")
    r = client.post(
        "/v1/dubbing/start",
        json={"asset_id": asset_id, "target_language": "es"},
        headers=auth,
    )
    assert r.status_code == 202, r.text
    held = r.json()["credits_held"]
    assert held == 6  # duration 3s x2
    job = wait_job(client, auth, r.json()["job"]["id"])
    assert job["status"] == "completed"


def test_convert_before_upload_fails(client, auth):
    voice = pick_voice(client, auth, feature="voice_changer")
    r = client.post(
        "/v1/voice-changer/upload",
        json={"filename": "a.mp3", "mime_type": "audio/mpeg", "size_bytes": 100},
        headers=auth,
    )
    asset_id = r.json()["asset_id"]
    r = client.post(
        "/v1/voice-changer/convert",
        json={"asset_id": asset_id, "voice_id": voice["id"]},
        headers=auth,
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UPLOAD_NOT_COMPLETED"


def test_translate(client, auth):
    r = client.post(
        "/v1/translate/text",
        json={"text": "Welcome to the show.", "target_language": "es"},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["translated_text"] == "Bienvenidos al programa."
    assert "X-RateLimit-Remaining" in r.headers

    r = client.post(
        "/v1/translate/text",
        json={"text": "hi", "target_language": "xx"},
        headers=auth,
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "LANGUAGE_NOT_SUPPORTED"


def test_pronunciation_rules(client, auth):
    rule = {"term": "GitHub", "pronunciation": "Гитхаб", "rule_type": "brand", "locale": "ru"}
    r = client.post("/v1/pronunciation-rules", json=rule, headers=auth)
    assert r.status_code == 201, r.text
    rule_id = r.json()["id"]

    r = client.post("/v1/pronunciation-rules", json=rule, headers=auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RULE_ALREADY_EXISTS"

    r = client.get("/v1/pronunciation-rules", headers=auth)
    assert any(x["id"] == rule_id for x in r.json()["rules"])

    ru_voice = pick_voice(client, auth, language="ru")
    r = client.post(
        "/v1/pronunciation-rules/preview",
        json={**rule, "voice_id": ru_voice["id"], "sample_text": "Код лежит на GitHub."},
        headers=auth,
    )
    assert r.status_code == 202, r.text
    job = wait_job(client, auth, r.json()["job"]["id"])
    assert job["status"] == "completed"

    r = client.delete(f"/v1/pronunciation-rules/{rule_id}", headers=auth)
    assert r.status_code == 204


def test_refresh_rotation(client):
    r = client.post(
        "/v1/auth/email/signup",
        json={"email": "rotate@example.com", "password": "password123"},
    )
    refresh = r.json()["refresh_token"]
    r = client.post("/v1/auth/refresh", json={"refresh_token": refresh})
    assert r.status_code == 200
    new_refresh = r.json()["refresh_token"]
    # reuse of the rotated token -> 401 and family revoked
    r = client.post("/v1/auth/refresh", json={"refresh_token": refresh})
    assert r.status_code == 401
    r = client.post("/v1/auth/refresh", json={"refresh_token": new_refresh})
    assert r.status_code == 401


def test_register_by_user_id(client):
    user_id = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
    r = client.post("/v1/auth/register", json={"user_id": user_id})
    assert r.status_code == 200, r.text
    assert r.json()["is_new_user"] is True
    token = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.get("/v1/me", headers=token)
    assert r.json()["id"] == user_id
    assert r.json()["email"] is None
    assert r.json()["auth_provider"] == "device"

    # idempotent re-register -> fresh tokens, same account with signup grant intact
    r = client.post("/v1/auth/register", json={"user_id": user_id})
    assert r.status_code == 200
    assert r.json()["is_new_user"] is False
    token2 = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = client.get("/v1/me/credits", headers=token2)
    assert r.json()["balance"] == 60

    r = client.post("/v1/auth/register", json={"user_id": "not-a-uuid"})
    assert r.status_code == 400


def test_adapty_webhook(client):
    user_id = "8d0f7780-8536-51ef-a55c-f18fd2fa1bf8"
    r = client.post("/v1/auth/register", json={"user_id": user_id})
    token = {"Authorization": f"Bearer {r.json()['access_token']}"}

    event = {
        "event_type": "subscription_initial_purchase",
        "event_id": "evt-1",
        "customer_user_id": user_id,
        "vendor_product_id": "com.aivoice.pro.monthly",
        "expires_at": "2026-07-10T12:00:00Z",
    }
    r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "applied"

    r = client.get("/v1/me/subscription", headers=token)
    assert r.json()["plan"] == "pro"
    r = client.get("/v1/me/credits", headers=token)
    assert r.json()["balance"] == 60 + 7200

    # retry of the same event must not double-grant
    r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
    assert r.json()["status"] == "duplicate"
    r = client.get("/v1/me/credits", headers=token)
    assert r.json()["balance"] == 60 + 7200

    # consumable credit pack
    r = client.post(
        "/v1/webhooks/adapty",
        headers=ADAPTY_HEADERS,
        json={
            "event_type": "non_subscription_purchase",
            "event_id": "evt-2",
            "customer_user_id": user_id,
            "vendor_product_id": "com.aivoice.credits.600",
        },
    )
    assert r.json()["status"] == "applied"
    r = client.get("/v1/me/credits", headers=token)
    assert r.json()["balance"] == 60 + 7200 + 600

    # unknown user / unknown event are acknowledged, not retried
    r = client.post(
        "/v1/webhooks/adapty",
        headers=ADAPTY_HEADERS,
        json={"event_type": "subscription_renewed", "event_id": "evt-3",
              "customer_user_id": "missing", "vendor_product_id": "com.aivoice.plus.monthly"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "user_not_found"

    # expiration downgrades the plan
    r = client.post(
        "/v1/webhooks/adapty",
        headers=ADAPTY_HEADERS,
        json={"event_type": "subscription_expired", "event_id": "evt-4", "customer_user_id": user_id},
    )
    assert r.json()["status"] == "applied"
    r = client.get("/v1/me/subscription", headers=token)
    assert r.json()["plan"] == "free"


def test_admin_grant_credits(client):
    user_id = "9e1f8891-9647-62f0-b66d-029fe3fb2c09"
    r = client.post("/v1/auth/register", json={"user_id": user_id})
    token = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.post(
        "/v1/admin/users/credits",
        json={"user_id": user_id, "amount": 500, "reason": "Компенсация"},
    )
    assert r.status_code == 401  # no admin key

    admin_key = {"X-Admin-Api-Key": "test-admin-key"}
    r = client.post(
        "/v1/admin/users/credits",
        json={"user_id": user_id, "amount": 500, "reason": "Компенсация"},
        headers=admin_key,
    )
    assert r.status_code == 200, r.text
    assert r.json()["credits"]["balance"] == 60 + 500

    r = client.get("/v1/me/credits", headers=token)
    assert r.json()["balance"] == 560
    r = client.get("/v1/billing/history", headers=token)
    assert any(e["source"] == "admin_adjustment" for e in r.json()["entries"])

    r = client.post(
        "/v1/admin/users/credits",
        json={"user_id": "00000000-0000-0000-0000-000000000000", "amount": 10},
        headers=admin_key,
    )
    assert r.status_code == 404


def test_isolation_404_for_foreign_resources(client, auth):
    r = client.post(
        "/v1/auth/email/signup",
        json={"email": "other@example.com", "password": "password123"},
    )
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = client.get("/v1/projects", headers=auth)
    some_project = r.json()["projects"][0]["id"]
    r = client.get(f"/v1/projects/{some_project}", headers=other)
    assert r.status_code == 404
