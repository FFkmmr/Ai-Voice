"""Comprehensive API tests based on the OpenAPI spec.

Covers endpoints and edge-cases NOT already in test_smoke.py:
  - Auth: logout, email signin, invalid credentials, expired/invalid tokens
  - Me: GET /me, DELETE /me (account deletion), subscription, credits
  - Projects: CRUD, search/filter/pagination, duplicate, soft-delete isolation
  - Blocks: CRUD, reorder, text/char limits, block limit per project, delete
  - Voices: listing and filtering
  - TTS: preview, rate-limit headers, text limits
  - Voice Changer: unsupported format, file too large validation
  - Dubbing: upload + start, unsupported format
  - Translate: rate-limit headers, text too long
  - Pronunciation rules: CRUD, project-scoped rules, preview, global limit
  - Jobs: polling, project jobs list, cross-user isolation
  - Assets: GET, DELETE, ASSET_IN_USE guard, export same-format shortcut
  - Billing: Adapty webhook grants, history pagination
  - Admin: grant credits, wrong key, unknown user
  - Error shapes: every 4xx must return { error: { code, message } }

Run with: pytest tests/test_api.py -v
"""

import os
import tempfile
import uuid

# isolate test env BEFORE importing the app (settings load at import-time)
_tmp = tempfile.mkdtemp(prefix="aivoice_api_test_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/test.db"
os.environ["STORAGE_DIR"] = f"{_tmp}/storage"
os.environ["BASE_URL"] = "http://testserver"
os.environ["ADMIN_API_KEY"] = "test-admin-key"
os.environ["ADAPTY_WEBHOOK_SECRET"] = "test-webhook-secret"

ADAPTY_HEADERS = {"Authorization": "Bearer test-webhook-secret"}

import time

import pytest
from fastapi.testclient import TestClient

from app.services import audio  # no app.config dependency — safe to import early

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def _register(client, user_id: str | None = None) -> dict:
    """Register an anonymous device user and return auth headers + user_id."""
    uid = user_id or str(uuid.uuid4())
    r = client.post("/v1/auth/register", json={"user_id": uid})
    assert r.status_code == 200, r.text
    tokens = r.json()
    return {
        "user_id": uid,
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "headers": {"Authorization": f"Bearer {tokens['access_token']}"},
    }


def _signup(client, email: str | None = None) -> dict:
    """Create an email account and return auth helpers (including user_id for webhook calls)."""
    email = email or f"user_{uuid.uuid4().hex[:8]}@test.com"
    r = client.post(
        "/v1/auth/email/signup",
        json={"email": email, "password": "Passw0rd!"},
    )
    assert r.status_code == 200, r.text
    tokens = r.json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    # fetch user_id so _grant_plus can use it via Adapty webhook
    me = client.get("/v1/me", headers=headers).json()
    return {
        "email": email,
        "user_id": me["id"],
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "headers": headers,
    }


def _wait_job(client, headers, job_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/v1/jobs/{job_id}", headers=headers)
        assert r.status_code == 200, r.text
        job = r.json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} did not finish in {timeout}s")


def _pick_voice(client, headers, feature="tts", premium=False):
    r = client.get("/v1/voices", params={"feature": feature}, headers=headers)
    assert r.status_code == 200, r.text
    voices = r.json()["voices"]
    for v in voices:
        if v["is_premium"] == premium:
            return v
    pytest.skip(f"no {'premium' if premium else 'free'} {feature} voice in seed")


def _upload_wav(client, headers, endpoint, duration_sec=2.0):
    """Upload a WAV file via the two-step presigned flow and return asset_id."""
    data = audio.generate_tone_wav(duration_sec)
    r = client.post(
        endpoint,
        json={"filename": "test.wav", "mime_type": "audio/wav", "size_bytes": len(data)},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    up = r.json()
    r = client.put(up["upload_url"], content=data)
    assert r.status_code == 204, r.text
    return up["asset_id"]


ADMIN_HEADERS = {"X-Admin-Api-Key": "test-admin-key"}


def _grant_plus(client, info: dict, product: str = "com.aivoice.plus.monthly") -> None:
    """Upgrade a user to plus/pro via Adapty webhook (replaces Apple validate-ios-purchase)."""
    r = client.post(
        "/v1/webhooks/adapty",
        headers=ADAPTY_HEADERS,
        json={
            "event_type": "subscription_initial_purchase",
            "event_id": f"test-{uuid.uuid4().hex}",
            "customer_user_id": info["user_id"],
            "vendor_product_id": product,
            "expires_at": "2027-01-01T00:00:00Z",
        },
    )
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Auth вЂ” register
# ---------------------------------------------------------------------------

class TestAuthRegister:
    def test_register_new_user_returns_tokens(self, client):
        uid = str(uuid.uuid4())
        r = client.post("/v1/auth/register", json={"user_id": uid})
        assert r.status_code == 200
        body = r.json()
        assert body["is_new_user"] is True
        assert "access_token" in body
        assert "refresh_token" in body

    def test_register_idempotent_returns_same_account(self, client):
        uid = str(uuid.uuid4())
        r1 = client.post("/v1/auth/register", json={"user_id": uid})
        r2 = client.post("/v1/auth/register", json={"user_id": uid})
        assert r2.json()["is_new_user"] is False
        # both tokens should work
        for resp in (r1, r2):
            h = {"Authorization": f"Bearer {resp.json()['access_token']}"}
            assert client.get("/v1/me", headers=h).status_code == 200

    def test_register_invalid_uuid_returns_400(self, client):
        r = client.post("/v1/auth/register", json={"user_id": "not-a-uuid"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] is not None

    def test_register_signup_grant_60_credits(self, client):
        info = _register(client)
        r = client.get("/v1/me/credits", headers=info["headers"])
        assert r.json()["balance"] == 60


# ---------------------------------------------------------------------------
# Auth вЂ” email signup / signin
# ---------------------------------------------------------------------------

class TestAuthEmail:
    def test_email_signup_new_user(self, client):
        email = f"signup_{uuid.uuid4().hex[:6]}@test.com"
        r = client.post(
            "/v1/auth/email/signup",
            json={"email": email, "password": "Passw0rd!"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["is_new_user"] is True
        assert "access_token" in body

    def test_email_signup_duplicate_returns_409(self, client):
        email = f"dup_{uuid.uuid4().hex[:6]}@test.com"
        client.post("/v1/auth/email/signup", json={"email": email, "password": "Passw0rd!"})
        r = client.post("/v1/auth/email/signup", json={"email": email, "password": "Passw0rd!"})
        assert r.status_code == 409

    def test_email_signin_correct_credentials(self, client):
        info = _signup(client)
        r = client.post(
            "/v1/auth/email/signin",
            json={"email": info["email"], "password": "Passw0rd!"},
        )
        assert r.status_code == 200
        assert "access_token" in r.json()

    def test_email_signin_wrong_password_returns_401(self, client):
        info = _signup(client)
        r = client.post(
            "/v1/auth/email/signin",
            json={"email": info["email"], "password": "wrongpass"},
        )
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "INVALID_CREDENTIALS"

    def test_email_signin_unknown_email_returns_401(self, client):
        r = client.post(
            "/v1/auth/email/signin",
            json={"email": "nobody@nowhere.com", "password": "Passw0rd!"},
        )
        assert r.status_code == 401

    def test_email_signup_invalid_email_returns_422(self, client):
        r = client.post(
            "/v1/auth/email/signup",
            json={"email": "not-an-email", "password": "Passw0rd!"},
        )
        assert r.status_code in (400, 422)


# ---------------------------------------------------------------------------
# Auth вЂ” refresh & logout
# ---------------------------------------------------------------------------

class TestAuthRefreshLogout:
    def test_refresh_issues_new_tokens(self, client):
        info = _signup(client)
        r = client.post("/v1/auth/refresh", json={"refresh_token": info["refresh_token"]})
        assert r.status_code == 200
        body = r.json()
        assert "access_token" in body
        assert "refresh_token" in body
        assert body["refresh_token"] != info["refresh_token"]

    def test_refresh_replay_revokes_family(self, client):
        info = _signup(client)
        old_refresh = info["refresh_token"]
        r = client.post("/v1/auth/refresh", json={"refresh_token": old_refresh})
        assert r.status_code == 200
        # replaying the old token should revoke the whole family
        r2 = client.post("/v1/auth/refresh", json={"refresh_token": old_refresh})
        assert r2.status_code == 401

    def test_refresh_invalid_token_returns_401(self, client):
        r = client.post("/v1/auth/refresh", json={"refresh_token": "invalid-token"})
        assert r.status_code == 401

    def test_logout_invalidates_session(self, client):
        info = _signup(client)
        r = client.post(
            "/v1/auth/logout",
            json={"refresh_token": info["refresh_token"]},
            headers=info["headers"],
        )
        assert r.status_code == 204
        # refresh after logout should fail
        r2 = client.post("/v1/auth/refresh", json={"refresh_token": info["refresh_token"]})
        assert r2.status_code == 401

    def test_no_auth_returns_401(self, client):
        r = client.get("/v1/me")
        assert r.status_code == 401

    def test_invalid_bearer_token_returns_401(self, client):
        r = client.get("/v1/me", headers={"Authorization": "Bearer garbage.token.here"})
        assert r.status_code == 401


# ---------------------------------------------------------------------------
# Me вЂ” profile and deletion
# ---------------------------------------------------------------------------

class TestMe:
    def test_get_me_device_user(self, client):
        info = _register(client)
        r = client.get("/v1/me", headers=info["headers"])
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == info["user_id"]
        assert body["email"] is None
        assert body["auth_provider"] == "device"

    def test_get_me_email_user(self, client):
        info = _signup(client)
        r = client.get("/v1/me", headers=info["headers"])
        assert r.status_code == 200
        body = r.json()
        assert body["email"] == info["email"]
        assert body["auth_provider"] == "email"

    def test_get_subscription_free_plan(self, client):
        info = _register(client)
        r = client.get("/v1/me/subscription", headers=info["headers"])
        assert r.status_code == 200
        body = r.json()
        assert body["plan"] == "free"
        assert body["premium_voices"] is False

    def test_get_credits_structure(self, client):
        info = _register(client)
        r = client.get("/v1/me/credits", headers=info["headers"])
        assert r.status_code == 200
        body = r.json()
        assert body["balance"] == 60
        assert body["held"] == 0
        assert body["available"] == 60
        assert "monthly_grant" in body

    def test_delete_me_removes_account(self, client):
        info = _signup(client)
        r = client.delete("/v1/me", headers=info["headers"])
        assert r.status_code == 204
        # subsequent calls with same token should fail
        r2 = client.get("/v1/me", headers=info["headers"])
        assert r2.status_code == 401


# ---------------------------------------------------------------------------
# Voices
# ---------------------------------------------------------------------------

class TestVoices:
    def test_list_voices_returns_array(self, client):
        info = _register(client)
        r = client.get("/v1/voices", headers=info["headers"])
        assert r.status_code == 200
        body = r.json()
        assert "voices" in body
        assert len(body["voices"]) > 0

    def test_voices_have_required_fields(self, client):
        info = _register(client)
        r = client.get("/v1/voices", headers=info["headers"])
        for v in r.json()["voices"]:
            assert "id" in v
            assert "name" in v
            assert "language" in v
            assert "is_premium" in v

    def test_filter_voices_by_feature(self, client):
        info = _register(client)
        r = client.get("/v1/voices", params={"feature": "tts"}, headers=info["headers"])
        assert r.status_code == 200
        assert len(r.json()["voices"]) > 0

    def test_filter_voices_by_language(self, client):
        info = _register(client)
        r = client.get("/v1/voices", params={"language": "en"}, headers=info["headers"])
        assert r.status_code == 200
        for v in r.json()["voices"]:
            assert v["language"] == "en"

    def test_voices_unauthenticated_returns_401(self, client):
        r = client.get("/v1/voices")
        assert r.status_code == 401


# ---------------------------------------------------------------------------
# Projects вЂ” CRUD
# ---------------------------------------------------------------------------

class TestProjects:
    def test_create_tts_project(self, client):
        info = _register(client)
        r = client.post(
            "/v1/projects",
            json={"type": "tts", "title": "My TTS"},
            headers=info["headers"],
        )
        assert r.status_code == 201
        body = r.json()
        assert body["type"] == "tts"
        assert body["title"] == "My TTS"
        assert body["status"] == "draft"

    def test_create_project_without_title_defaults_untitled(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        assert r.status_code == 201
        assert r.json()["title"] == "Untitled"

    def test_list_projects_empty(self, client):
        info = _register(client)
        r = client.get("/v1/projects", headers=info["headers"])
        assert r.status_code == 200
        assert r.json()["projects"] == []

    def test_list_projects_returns_created(self, client):
        info = _register(client)
        client.post("/v1/projects", json={"type": "tts", "title": "A"}, headers=info["headers"])
        client.post("/v1/projects", json={"type": "tts", "title": "B"}, headers=info["headers"])
        r = client.get("/v1/projects", headers=info["headers"])
        assert len(r.json()["projects"]) == 2

    def test_list_projects_filter_by_type(self, client):
        info = _register(client)
        client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        client.post("/v1/projects", json={"type": "voice_changer"}, headers=info["headers"])
        r = client.get("/v1/projects", params={"type": "tts"}, headers=info["headers"])
        assert all(p["type"] == "tts" for p in r.json()["projects"])

    def test_list_projects_filter_by_favorite(self, client):
        info = _register(client)
        r1 = client.post("/v1/projects", json={"type": "tts", "title": "Fav"}, headers=info["headers"])
        proj_id = r1.json()["id"]
        client.patch(f"/v1/projects/{proj_id}", json={"is_favorite": True}, headers=info["headers"])
        r = client.get("/v1/projects", params={"favorite": "true"}, headers=info["headers"])
        assert any(p["id"] == proj_id for p in r.json()["projects"])

    def test_list_projects_search(self, client):
        info = _register(client)
        client.post("/v1/projects", json={"type": "tts", "title": "UniqueXYZ Project"}, headers=info["headers"])
        r = client.get("/v1/projects", params={"search": "UniqueXYZ"}, headers=info["headers"])
        assert len(r.json()["projects"]) >= 1
        assert all("UniqueXYZ" in p["title"] for p in r.json()["projects"])

    def test_list_projects_pagination_with_cursor(self, client):
        info = _register(client)
        for i in range(5):
            client.post("/v1/projects", json={"type": "tts", "title": f"P{i}"}, headers=info["headers"])
        r = client.get("/v1/projects", params={"limit": 3}, headers=info["headers"])
        body = r.json()
        assert len(body["projects"]) == 3
        assert "next_cursor" in body
        # follow cursor
        r2 = client.get("/v1/projects", params={"limit": 3, "cursor": body["next_cursor"]}, headers=info["headers"])
        assert r2.status_code == 200
        assert len(r2.json()["projects"]) == 2

    def test_get_project_by_id(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts", "title": "X"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.get(f"/v1/projects/{pid}", headers=info["headers"])
        assert r2.status_code == 200
        assert r2.json()["id"] == pid

    def test_get_foreign_project_returns_404(self, client):
        info_a = _register(client)
        info_b = _register(client)
        r = client.post("/v1/projects", json={"type": "tts"}, headers=info_a["headers"])
        pid = r.json()["id"]
        r2 = client.get(f"/v1/projects/{pid}", headers=info_b["headers"])
        assert r2.status_code == 404

    def test_get_nonexistent_project_returns_404(self, client):
        info = _register(client)
        r = client.get(f"/v1/projects/{uuid.uuid4()}", headers=info["headers"])
        assert r.status_code == 404

    def test_patch_project_title_and_favorite(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts", "title": "Old"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.patch(f"/v1/projects/{pid}", json={"title": "New", "is_favorite": True}, headers=info["headers"])
        assert r2.status_code == 200
        body = r2.json()
        assert body["title"] == "New"
        assert body["is_favorite"] is True

    def test_delete_project_returns_204(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.delete(f"/v1/projects/{pid}", headers=info["headers"])
        assert r2.status_code == 204
        # soft-deleted: should return 404
        r3 = client.get(f"/v1/projects/{pid}", headers=info["headers"])
        assert r3.status_code == 404

    def test_deleted_project_absent_from_list(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts", "title": "Del"}, headers=info["headers"])
        pid = r.json()["id"]
        client.delete(f"/v1/projects/{pid}", headers=info["headers"])
        r2 = client.get("/v1/projects", headers=info["headers"])
        assert all(p["id"] != pid for p in r2.json()["projects"])

    def test_duplicate_project(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts", "title": "Orig"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.post(f"/v1/projects/{pid}/duplicate", headers=info["headers"])
        assert r2.status_code == 201
        body = r2.json()
        assert body["id"] != pid
        assert "Orig" in body["title"]

    def test_project_jobs_list(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.get(f"/v1/projects/{pid}/jobs", headers=info["headers"])
        assert r2.status_code == 200
        assert "jobs" in r2.json()


# ---------------------------------------------------------------------------
# Blocks вЂ” CRUD
# ---------------------------------------------------------------------------

class TestBlocks:
    def _tts_project(self, client, headers):
        r = client.post("/v1/projects", json={"type": "tts"}, headers=headers)
        return r.json()["id"]

    def test_create_block_first_requires_voice(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Hello"},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "VALIDATION_ERROR"

    def test_create_block_with_voice(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Hello world", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 201
        body = r.json()
        assert body["text"] == "Hello world"
        assert body["order_index"] == 0

    def test_second_block_inherits_voice(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "First", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Second"},
            headers=info["headers"],
        )
        assert r.status_code == 201
        assert r.json()["voice_id"] == voice["id"]

    def test_create_block_text_too_long(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "x" * 2001, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "TEXT_TOO_LONG"

    def test_blocks_in_non_tts_project_returns_400(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "voice_changer"}, headers=info["headers"])
        pid = r.json()["id"]
        voice = _pick_voice(client, info["headers"])
        r2 = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Hello", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r2.status_code == 400

    def test_patch_block_text(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Original", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = r.json()["id"]
        r2 = client.patch(f"/v1/blocks/{bid}", json={"text": "Updated"}, headers=info["headers"])
        assert r2.status_code == 200
        assert r2.json()["text"] == "Updated"

    def test_patch_block_marks_stale(self, client):
        """After generating audio, patching text must mark is_stale=True."""
        info = _signup(client)
        # upgrade to plus so credits are enough
        _grant_plus(client, info)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Render me", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = r.json()["id"]
        r_render = client.post(f"/v1/blocks/{bid}/rerender", headers=info["headers"])
        _wait_job(client, info["headers"], r_render.json()["job"]["id"])
        # now patch text
        r2 = client.patch(f"/v1/blocks/{bid}", json={"text": "Changed"}, headers=info["headers"])
        assert r2.json()["is_stale"] is True

    def test_delete_block_returns_204(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "To delete", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = r.json()["id"]
        r2 = client.delete(f"/v1/blocks/{bid}", headers=info["headers"])
        assert r2.status_code == 204

    def test_delete_block_reindexes_siblings(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        bids = []
        for text in ["A", "B", "C"]:
            r = client.post(
                f"/v1/projects/{pid}/blocks",
                json={"text": text, "voice_id": voice["id"]},
                headers=info["headers"],
            )
            bids.append(r.json()["id"])
        # delete B (index 1)
        client.delete(f"/v1/blocks/{bids[1]}", headers=info["headers"])
        r = client.get(f"/v1/projects/{pid}", headers=info["headers"])
        indices = [b["order_index"] for b in r.json()["blocks"]]
        assert indices == [0, 1]

    def test_reorder_blocks(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        bids = []
        for text in ["One", "Two", "Three"]:
            r = client.post(
                f"/v1/projects/{pid}/blocks",
                json={"text": text, "voice_id": voice["id"]},
                headers=info["headers"],
            )
            bids.append(r.json()["id"])
        reversed_ids = list(reversed(bids))
        r2 = client.post(
            f"/v1/projects/{pid}/blocks/reorder",
            json={"block_ids": reversed_ids},
            headers=info["headers"],
        )
        assert r2.status_code == 200
        ordered = [b["id"] for b in sorted(r2.json()["blocks"], key=lambda x: x["order_index"])]
        assert ordered == reversed_ids

    def test_reorder_with_incomplete_block_ids_returns_400(self, client):
        info = _register(client)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Block", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = r.json()["id"]
        r2 = client.post(
            f"/v1/projects/{pid}/blocks/reorder",
            json={"block_ids": [str(uuid.uuid4())]},  # wrong id
            headers=info["headers"],
        )
        assert r2.status_code == 400

    def test_foreign_block_returns_404(self, client):
        info_a = _register(client)
        info_b = _register(client)
        pid = self._tts_project(client, info_a["headers"])
        voice = _pick_voice(client, info_a["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Secret", "voice_id": voice["id"]},
            headers=info_a["headers"],
        )
        bid = r.json()["id"]
        r2 = client.patch(f"/v1/blocks/{bid}", json={"text": "Hacked"}, headers=info_b["headers"])
        assert r2.status_code == 404

    def test_rerender_in_progress_returns_409(self, client):
        """Starting a second rerender while one is queued must return 409."""
        info = _signup(client)
        _grant_plus(client, info)
        pid = self._tts_project(client, info["headers"])
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Go!", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = r.json()["id"]
        r1 = client.post(f"/v1/blocks/{bid}/rerender", headers=info["headers"])
        assert r1.status_code == 202
        # immediately try again before first job completes
        r2 = client.post(f"/v1/blocks/{bid}/rerender", headers=info["headers"])
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "BLOCK_RENDER_IN_PROGRESS"
        # drain the job so it doesn't leak into other tests
        _wait_job(client, info["headers"], r1.json()["job"]["id"])


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------

class TestTTS:
    def test_tts_generate_returns_202(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Hello there.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 202
        body = r.json()
        assert "job" in body
        assert "project_id" in body
        assert "credits_held" in body
        _wait_job(client, info["headers"], body["job"]["id"])

    def test_tts_generate_text_too_long(self, client):
        info = _register(client)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/generate",
            json={"text": "x" * 2001, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "TEXT_TOO_LONG"

    def test_tts_generate_premium_voice_blocked_on_free(self, client):
        info = _register(client)
        premium = _pick_voice(client, info["headers"], premium=True)
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Hello", "voice_id": premium["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "PREMIUM_VOICE_REQUIRED"

    def test_tts_generate_insufficient_credits(self, client):
        info = _register(client)  # only 60 credits
        voice = _pick_voice(client, info["headers"])
        long_text = "x" * 1500  # ~100 credits needed
        r = client.post(
            "/v1/tts/generate",
            json={"text": long_text, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 402
        assert r.json()["error"]["code"] == "INSUFFICIENT_CREDITS"
        details = r.json()["error"]["details"]
        assert details["required"] > details["balance"]

    def test_tts_preview_free_operation(self, client):
        info = _register(client)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/preview",
            json={"text": "Short preview.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 202
        body = r.json()
        assert "job" in body
        # preview is free вЂ” no credits held
        assert body.get("credits_held", 0) == 0
        _wait_job(client, info["headers"], body["job"]["id"])

    def test_tts_preview_returns_ratelimit_headers(self, client):
        info = _register(client)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/preview",
            json={"text": "Test.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert "X-RateLimit-Remaining" in r.headers
        assert "X-RateLimit-Limit" in r.headers

    def test_tts_preview_text_too_long(self, client):
        info = _register(client)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/preview",
            json={"text": "x" * 301, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# Voice Changer
# ---------------------------------------------------------------------------

class TestVoiceChanger:
    def test_upload_and_convert(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        voice = _pick_voice(client, info["headers"], feature="voice_changer")
        asset_id = _upload_wav(client, info["headers"], "/v1/voice-changer/upload")
        r = client.post(
            "/v1/voice-changer/convert",
            json={"asset_id": asset_id, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r.status_code == 202
        job = _wait_job(client, info["headers"], r.json()["job"]["id"])
        assert job["status"] == "completed"
        assert job["output_asset"]["duration"] > 0

    def test_convert_awaiting_upload_returns_400(self, client):
        info = _register(client)
        voice = _pick_voice(client, info["headers"], feature="voice_changer")
        r = client.post(
            "/v1/voice-changer/upload",
            json={"filename": "a.wav", "mime_type": "audio/wav", "size_bytes": 100},
            headers=info["headers"],
        )
        asset_id = r.json()["asset_id"]
        # do NOT upload file, attempt convert immediately
        r2 = client.post(
            "/v1/voice-changer/convert",
            json={"asset_id": asset_id, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        assert r2.status_code == 400
        assert r2.json()["error"]["code"] == "UPLOAD_NOT_COMPLETED"

    def test_unsupported_mime_returns_400(self, client):
        info = _register(client)
        r = client.post(
            "/v1/voice-changer/upload",
            json={"filename": "video.mp4", "mime_type": "video/mp4", "size_bytes": 1024},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "UNSUPPORTED_FORMAT"

    def test_file_too_large_returns_400(self, client):
        info = _register(client)
        over_limit = 100 * 1024 * 1024 + 1  # 100 MB + 1 byte
        r = client.post(
            "/v1/voice-changer/upload",
            json={"filename": "big.wav", "mime_type": "audio/wav", "size_bytes": over_limit},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "FILE_TOO_LARGE"


# ---------------------------------------------------------------------------
# Dubbing
# ---------------------------------------------------------------------------

class TestDubbing:
    def test_upload_and_start(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        asset_id = _upload_wav(client, info["headers"], "/v1/dubbing/upload", duration_sec=2.0)
        r = client.post(
            "/v1/dubbing/start",
            json={"asset_id": asset_id, "target_language": "es"},
            headers=info["headers"],
        )
        assert r.status_code == 202
        body = r.json()
        assert body["credits_held"] == 4  # 2s * 2
        job = _wait_job(client, info["headers"], body["job"]["id"])
        assert job["status"] == "completed"

    def test_dubbing_unsupported_format_returns_400(self, client):
        info = _register(client)
        r = client.post(
            "/v1/dubbing/upload",
            json={"filename": "doc.pdf", "mime_type": "application/pdf", "size_bytes": 1024},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "UNSUPPORTED_FORMAT"

    def test_dubbing_awaiting_upload_returns_400(self, client):
        """Calling dubbing/start before uploading the file must fail."""
        info = _signup(client)
        _grant_plus(client, info)
        r = client.post(
            "/v1/dubbing/upload",
            json={"filename": "x.wav", "mime_type": "audio/wav", "size_bytes": 1024},
            headers=info["headers"],
        )
        asset_id = r.json()["asset_id"]
        r2 = client.post(
            "/v1/dubbing/start",
            json={"asset_id": asset_id, "target_language": "es"},
            headers=info["headers"],
        )
        assert r2.status_code == 400
        assert r2.json()["error"]["code"] == "UPLOAD_NOT_COMPLETED"


# ---------------------------------------------------------------------------
# Translate
# ---------------------------------------------------------------------------

class TestTranslate:
    def test_translate_returns_translated_text(self, client):
        info = _register(client)
        r = client.post(
            "/v1/translate/text",
            json={"text": "Welcome to the show.", "target_language": "es"},
            headers=info["headers"],
        )
        assert r.status_code == 200
        body = r.json()
        assert "translated_text" in body
        assert "detected_source_language" in body

    def test_translate_ratelimit_headers_present(self, client):
        info = _register(client)
        r = client.post(
            "/v1/translate/text",
            json={"text": "Hello", "target_language": "ru"},
            headers=info["headers"],
        )
        assert "X-RateLimit-Remaining" in r.headers
        assert "X-RateLimit-Limit" in r.headers
        assert "X-RateLimit-Reset" in r.headers

    def test_translate_unsupported_language_returns_400(self, client):
        info = _register(client)
        r = client.post(
            "/v1/translate/text",
            json={"text": "Hello", "target_language": "xx"},
            headers=info["headers"],
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "LANGUAGE_NOT_SUPPORTED"

    def test_translate_text_too_long_returns_400(self, client):
        info = _register(client)
        r = client.post(
            "/v1/translate/text",
            json={"text": "x" * 5001, "target_language": "es"},
            headers=info["headers"],
        )
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# Pronunciation Rules
# ---------------------------------------------------------------------------

class TestPronunciationRules:
    def _rule_payload(self, term=None):
        return {
            "term": term or f"TestWord{uuid.uuid4().hex[:4]}",
            "pronunciation": "С‚РµСЃС‚",
            "rule_type": "word",
            "locale": "ru",
        }

    def test_create_global_rule(self, client):
        info = _register(client)
        rule = self._rule_payload()
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        assert r.status_code == 201
        body = r.json()
        assert body["term"] == rule["term"]
        assert body["project_id"] is None

    def test_create_project_scoped_rule(self, client):
        info = _register(client)
        r_proj = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = r_proj.json()["id"]
        rule = {**self._rule_payload(), "project_id": pid}
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        assert r.status_code == 201
        assert r.json()["project_id"] == pid

    def test_duplicate_rule_returns_409(self, client):
        info = _register(client)
        rule = self._rule_payload("DuplicateTest")
        client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        r2 = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "RULE_ALREADY_EXISTS"

    def test_list_rules(self, client):
        info = _register(client)
        rule = self._rule_payload()
        client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        r = client.get("/v1/pronunciation-rules", headers=info["headers"])
        assert r.status_code == 200
        assert "rules" in r.json()
        assert len(r.json()["rules"]) >= 1

    def test_list_rules_filter_by_locale(self, client):
        info = _register(client)
        client.post("/v1/pronunciation-rules", json=self._rule_payload(), headers=info["headers"])
        r = client.get("/v1/pronunciation-rules", params={"locale": "ru"}, headers=info["headers"])
        assert all(x["locale"] == "ru" for x in r.json()["rules"])

    def test_get_single_rule_via_list(self, client):
        """No GET /pronunciation-rules/{id} endpoint вЂ” verify via list filtering."""
        info = _register(client)
        rule = self._rule_payload()
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        rule_id = r.json()["id"]
        r2 = client.get("/v1/pronunciation-rules", headers=info["headers"])
        assert r2.status_code == 200
        assert any(x["id"] == rule_id for x in r2.json()["rules"])

    def test_patch_rule(self, client):
        info = _register(client)
        rule = self._rule_payload()
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        rule_id = r.json()["id"]
        r2 = client.patch(
            f"/v1/pronunciation-rules/{rule_id}",
            json={"pronunciation": "РёР·РјРµРЅРµРЅРѕ"},
            headers=info["headers"],
        )
        assert r2.status_code == 200
        assert r2.json()["pronunciation"] == "РёР·РјРµРЅРµРЅРѕ"

    def test_delete_rule(self, client):
        info = _register(client)
        rule = self._rule_payload()
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        rule_id = r.json()["id"]
        r2 = client.delete(f"/v1/pronunciation-rules/{rule_id}", headers=info["headers"])
        assert r2.status_code == 204
        # After delete the rule should no longer appear in the list
        r3 = client.get("/v1/pronunciation-rules", headers=info["headers"])
        assert all(x["id"] != rule_id for x in r3.json()["rules"])

    def test_rule_preview(self, client):
        info = _signup(client)
        # preview needs a voice with a matching locale
        r_voices = client.get("/v1/voices", params={"language": "ru"}, headers=info["headers"])
        ru_voices = r_voices.json()["voices"]
        if not ru_voices:
            pytest.skip("no russian voice in seed")
        voice = ru_voices[0]
        rule = {**self._rule_payload(), "voice_id": voice["id"], "sample_text": "РЎР»РѕРІРѕ TestWord123."}
        r = client.post("/v1/pronunciation-rules/preview", json=rule, headers=info["headers"])
        assert r.status_code == 202
        job = _wait_job(client, info["headers"], r.json()["job"]["id"])
        assert job["status"] == "completed"

    def test_foreign_rule_returns_404(self, client):
        info_a = _register(client)
        info_b = _register(client)
        rule = self._rule_payload()
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info_a["headers"])
        rule_id = r.json()["id"]
        r2 = client.delete(f"/v1/pronunciation-rules/{rule_id}", headers=info_b["headers"])
        assert r2.status_code == 404


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

class TestJobs:
    def test_get_job_returns_status(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Quick test.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        job_id = r.json()["job"]["id"]
        r2 = client.get(f"/v1/jobs/{job_id}", headers=info["headers"])
        assert r2.status_code == 200
        assert r2.json()["id"] == job_id
        assert r2.json()["status"] in ("queued", "processing", "completed", "failed")
        _wait_job(client, info["headers"], job_id)

    def test_foreign_job_returns_404(self, client):
        info_a = _signup(client)
        info_b = _signup(client)
        _grant_plus(client, info_a)
        voice = _pick_voice(client, info_a["headers"])
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Secret.", "voice_id": voice["id"]},
            headers=info_a["headers"],
        )
        job_id = r.json()["job"]["id"]
        r2 = client.get(f"/v1/jobs/{job_id}", headers=info_b["headers"])
        assert r2.status_code == 404
        _wait_job(client, info_a["headers"], job_id)

    def test_nonexistent_job_returns_404(self, client):
        info = _register(client)
        r = client.get(f"/v1/jobs/{uuid.uuid4()}", headers=info["headers"])
        assert r.status_code == 404

    def test_completed_job_has_output_asset(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Assets test.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        job = _wait_job(client, info["headers"], r.json()["job"]["id"])
        assert job["status"] == "completed"
        assert job["output_asset"] is not None
        assert "download_url" in job["output_asset"]
        assert job["credits_charged"] >= 1


# ---------------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------------

class TestAssets:
    def _generate_and_get_asset_id(self, client, headers):
        voice = _pick_voice(client, headers)
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Asset test.", "voice_id": voice["id"]},
            headers=headers,
        )
        job = _wait_job(client, headers, r.json()["job"]["id"])
        return job["output_asset"]["id"]

    def test_get_asset_returns_download_url(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        asset_id = self._generate_and_get_asset_id(client, info["headers"])
        r = client.get(f"/v1/assets/{asset_id}", headers=info["headers"])
        assert r.status_code == 200
        assert "download_url" in r.json()

    def test_get_foreign_asset_returns_404(self, client):
        info_a = _signup(client)
        info_b = _register(client)
        _grant_plus(client, info_a)
        asset_id = self._generate_and_get_asset_id(client, info_a["headers"])
        r = client.get(f"/v1/assets/{asset_id}", headers=info_b["headers"])
        assert r.status_code == 404

    def test_export_same_format_returns_200(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        asset_id = self._generate_and_get_asset_id(client, info["headers"])
        r = client.post(
            "/v1/assets/export",
            json={"asset_id": asset_id, "format": "wav"},
            headers=info["headers"],
        )
        assert r.status_code == 200
        assert "download_url" in r.json()

    def test_delete_unused_asset(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        # generate, then create a new variant to de-activate the first asset
        pid_r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = pid_r.json()["id"]
        voice = _pick_voice(client, info["headers"])
        b_r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Delete me.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = b_r.json()["id"]
        r1 = client.post(f"/v1/blocks/{bid}/rerender", headers=info["headers"])
        job1 = _wait_job(client, info["headers"], r1.json()["job"]["id"])
        first_asset_id = job1["output_asset"]["id"]

        # generate a second variant so first is no longer active
        r2 = client.post(f"/v1/blocks/{bid}/variants", headers=info["headers"])
        job2 = _wait_job(client, info["headers"], r2.json()["job"]["id"])
        client.post(
            f"/v1/blocks/{bid}/select-variant",
            json={"variant_id": job2["variant_id"]},
            headers=info["headers"],
        )
        # now first asset is not in use вЂ” delete should succeed
        r_del = client.delete(f"/v1/assets/{first_asset_id}", headers=info["headers"])
        assert r_del.status_code == 204

    def test_delete_active_asset_returns_409(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        pid_r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = pid_r.json()["id"]
        voice = _pick_voice(client, info["headers"])
        b_r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "Active.", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = b_r.json()["id"]
        r_render = client.post(f"/v1/blocks/{bid}/rerender", headers=info["headers"])
        job = _wait_job(client, info["headers"], r_render.json()["job"]["id"])
        asset_id = job["output_asset"]["id"]
        r_del = client.delete(f"/v1/assets/{asset_id}", headers=info["headers"])
        assert r_del.status_code == 409
        assert r_del.json()["error"]["code"] == "ASSET_IN_USE"


# ---------------------------------------------------------------------------
# Billing (Adapty is the only purchase path — no Apple validate-ios-purchase)
# ---------------------------------------------------------------------------

class TestBilling:
    def _webhook(self, client, user_id: str, event_type: str, product: str,
                 expires_at: str = "2027-01-01T00:00:00Z") -> dict:
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": event_type,
                "event_id": f"test-{uuid.uuid4().hex}",
                "customer_user_id": user_id,
                "vendor_product_id": product,
                "expires_at": expires_at,
            },
        )
        return r

    def test_adapty_grants_plus(self, client):
        info = _register(client)
        r = self._webhook(client, info["user_id"], "subscription_initial_purchase", "com.aivoice.plus.monthly")
        assert r.status_code == 200
        assert r.json()["status"] == "applied"
        sub = client.get("/v1/me/subscription", headers=info["headers"]).json()
        assert sub["plan"] == "plus"
        credits = client.get("/v1/me/credits", headers=info["headers"]).json()
        assert credits["balance"] == 60 + 1800

    def test_adapty_grants_pro(self, client):
        info = _register(client)
        self._webhook(client, info["user_id"], "subscription_initial_purchase", "com.aivoice.pro.monthly")
        sub = client.get("/v1/me/subscription", headers=info["headers"]).json()
        assert sub["plan"] == "pro"
        credits = client.get("/v1/me/credits", headers=info["headers"]).json()
        assert credits["balance"] == 60 + 7200

    def test_adapty_grants_credit_pack_600(self, client):
        info = _register(client)
        self._webhook(client, info["user_id"], "non_subscription_purchase", "com.aivoice.credits.600")
        credits = client.get("/v1/me/credits", headers=info["headers"]).json()
        assert credits["balance"] == 60 + 600

    def test_adapty_grants_credit_pack_3000(self, client):
        info = _register(client)
        self._webhook(client, info["user_id"], "non_subscription_purchase", "com.aivoice.credits.3000")
        credits = client.get("/v1/me/credits", headers=info["headers"]).json()
        assert credits["balance"] == 60 + 3000

    def test_adapty_idempotent_by_event_id(self, client):
        info = _register(client)
        event_id = f"dedup-{uuid.uuid4().hex}"
        payload = {
            "event_type": "subscription_initial_purchase",
            "event_id": event_id,
            "customer_user_id": info["user_id"],
            "vendor_product_id": "com.aivoice.plus.monthly",
            "expires_at": "2027-01-01T00:00:00Z",
        }
        client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=payload)
        balance1 = client.get("/v1/me/credits", headers=info["headers"]).json()["balance"]
        r2 = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=payload)
        assert r2.json()["status"] == "duplicate"
        balance2 = client.get("/v1/me/credits", headers=info["headers"]).json()["balance"]
        assert balance1 == balance2

    def test_billing_history_contains_signup_grant(self, client):
        info = _register(client)
        r = client.get("/v1/billing/history", headers=info["headers"])
        assert r.status_code == 200
        body = r.json()
        assert "entries" in body
        assert any(e["type"] == "grant" for e in body["entries"])

    def test_billing_history_after_credit_pack(self, client):
        info = _register(client)
        self._webhook(client, info["user_id"], "non_subscription_purchase", "com.aivoice.credits.600")
        r = client.get("/v1/billing/history", headers=info["headers"])
        assert any(e["type"] == "purchase" for e in r.json()["entries"])

    def test_billing_history_pagination(self, client):
        info = _register(client)
        r = client.get("/v1/billing/history", params={"limit": 1}, headers=info["headers"])
        assert r.status_code == 200
        assert len(r.json()["entries"]) == 1


# ---------------------------------------------------------------------------
# Webhooks вЂ” Adapty
# ---------------------------------------------------------------------------

class TestAdaptyWebhook:
    def test_subscription_initial_purchase(self, client):
        info = _register(client)
        event = {
            "event_type": "subscription_initial_purchase",
            "event_id": f"evt-{uuid.uuid4().hex}",
            "customer_user_id": info["user_id"],
            "vendor_product_id": "com.aivoice.pro.monthly",
            "expires_at": "2026-08-01T00:00:00Z",
        }
        r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
        assert r.status_code == 200
        assert r.json()["status"] == "applied"
        r2 = client.get("/v1/me/subscription", headers=info["headers"])
        assert r2.json()["plan"] == "pro"

    def test_subscription_renewed(self, client):
        info = _register(client)
        for event_type in ("subscription_initial_purchase", "subscription_renewed"):
            r = client.post(
                "/v1/webhooks/adapty",
                headers=ADAPTY_HEADERS,
                json={
                    "event_type": event_type,
                    "event_id": f"evt-{uuid.uuid4().hex}",
                    "customer_user_id": info["user_id"],
                    "vendor_product_id": "com.aivoice.plus.monthly",
                    "expires_at": "2026-09-01T00:00:00Z",
                },
            )
            assert r.json()["status"] == "applied"

    def test_webhook_idempotent_by_event_id(self, client):
        info = _register(client)
        event_id = f"dedup-{uuid.uuid4().hex}"
        event = {
            "event_type": "subscription_initial_purchase",
            "event_id": event_id,
            "customer_user_id": info["user_id"],
            "vendor_product_id": "com.aivoice.pro.monthly",
            "expires_at": "2026-09-01T00:00:00Z",
        }
        client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
        balance_after_first = client.get("/v1/me/credits", headers=info["headers"]).json()["balance"]
        r2 = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=event)
        assert r2.json()["status"] == "duplicate"
        balance_after_second = client.get("/v1/me/credits", headers=info["headers"]).json()["balance"]
        assert balance_after_first == balance_after_second

    def test_credit_pack_via_webhook(self, client):
        info = _register(client)
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "non_subscription_purchase",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": info["user_id"],
                "vendor_product_id": "com.aivoice.credits.600",
            },
        )
        assert r.json()["status"] == "applied"
        r2 = client.get("/v1/me/credits", headers=info["headers"])
        assert r2.json()["balance"] == 60 + 600

    def test_subscription_expired_downgrades_to_free(self, client):
        info = _register(client)
        # first buy plus
        client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "subscription_initial_purchase",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": info["user_id"],
                "vendor_product_id": "com.aivoice.plus.monthly",
                "expires_at": "2026-09-01T00:00:00Z",
            },
        )
        # then expire
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "subscription_expired",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": info["user_id"],
            },
        )
        assert r.json()["status"] == "applied"
        r = client.get("/v1/me/subscription", headers=info["headers"])
        assert r.json()["plan"] == "free"

    def test_subscription_cancelled_keeps_access(self, client):
        info = _register(client)
        client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "subscription_initial_purchase",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": info["user_id"],
                "vendor_product_id": "com.aivoice.plus.monthly",
                "expires_at": "2027-01-01T00:00:00Z",
            },
        )
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "subscription_cancelled",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": info["user_id"],
            },
        )
        assert r.json()["status"] == "applied"
        # auto-renew off but still in paid period -> access kept
        sub = client.get("/v1/me/subscription", headers=info["headers"]).json()
        assert sub["plan"] == "plus"
        assert sub["premium_voices"] is True

    def test_unknown_user_acknowledged(self, client):
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "subscription_renewed",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": "00000000-0000-0000-0000-000000000000",
                "vendor_product_id": "com.aivoice.plus.monthly",
            },
        )
        assert r.status_code == 200
        assert r.json()["status"] == "user_not_found"

    def test_unknown_event_type_acknowledged(self, client):
        info = _register(client)
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "event_type": "some_future_event",
                "event_id": f"evt-{uuid.uuid4().hex}",
                "customer_user_id": info["user_id"],
            },
        )
        assert r.status_code == 200
        assert r.json()["status"] == "ignored"

    # --- auth + verification-ping behaviour ---

    def test_missing_bearer_401(self, client):
        r = client.post("/v1/webhooks/adapty", json={"event_type": "x", "event_id": "z", "customer_user_id": "y"})
        assert r.status_code == 401

    def test_wrong_bearer_401(self, client):
        r = client.post("/v1/webhooks/adapty", headers={"Authorization": "Bearer nope"}, json={"event_type": "x"})
        assert r.status_code == 401

    def test_empty_ping_200(self, client):
        r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, content=b"")
        assert r.status_code == 200
        assert r.json()["status"] == "ignored"
        assert r.json()["reason"] == "empty_body"

    def test_invalid_json_200(self, client):
        r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, content=b"not json")
        assert r.status_code == 200
        assert r.json()["reason"] == "invalid_json"

    def test_not_an_object_200(self, client):
        r = client.post("/v1/webhooks/adapty", headers=ADAPTY_HEADERS, json=[1, 2, 3])
        assert r.status_code == 200
        assert r.json()["reason"] == "not_an_object"

    def test_missing_event_id_200(self, client):
        info = _register(client)
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={"event_type": "subscription_renewed", "customer_user_id": info["user_id"]},
        )
        assert r.status_code == 200
        assert r.json()["reason"] == "missing_event_id"

    def test_defensive_nested_payload(self, client):
        info = _register(client)
        r = client.post(
            "/v1/webhooks/adapty",
            headers=ADAPTY_HEADERS,
            json={
                "id": f"evt-{uuid.uuid4().hex}",
                "event_type": "SUBSCRIPTION_STARTED",  # uppercase -> lowercased
                "profile": {"customer_user_id": info["user_id"]},
                "event_properties": {
                    "product_id": "com.aivoice.plus.monthly",
                    "expires_at": "2027-01-01T00:00:00Z",
                },
            },
        )
        assert r.status_code == 200
        assert r.json()["status"] == "applied"
        assert client.get("/v1/me/subscription", headers=info["headers"]).json()["plan"] == "plus"


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

class TestAdmin:
    def test_grant_credits_success(self, client):
        info = _register(client)
        r = client.post(
            "/v1/admin/users/credits",
            json={"user_id": info["user_id"], "amount": 300, "reason": "Test grant"},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 200
        assert r.json()["credits"]["balance"] == 60 + 300

    def test_grant_credits_visible_in_history(self, client):
        info = _register(client)
        client.post(
            "/v1/admin/users/credits",
            json={"user_id": info["user_id"], "amount": 100},
            headers=ADMIN_HEADERS,
        )
        r = client.get("/v1/billing/history", headers=info["headers"])
        assert any(e["source"] == "admin_adjustment" for e in r.json()["entries"])

    def test_grant_credits_no_key_returns_401(self, client):
        info = _register(client)
        r = client.post(
            "/v1/admin/users/credits",
            json={"user_id": info["user_id"], "amount": 100},
        )
        assert r.status_code == 401

    def test_grant_credits_wrong_key_returns_401(self, client):
        info = _register(client)
        r = client.post(
            "/v1/admin/users/credits",
            json={"user_id": info["user_id"], "amount": 100},
            headers={"X-Admin-Api-Key": "wrong-key"},
        )
        assert r.status_code == 401

    def test_grant_credits_unknown_user_returns_404(self, client):
        r = client.post(
            "/v1/admin/users/credits",
            json={"user_id": "00000000-0000-0000-0000-000000000000", "amount": 10},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 404

    def test_deduct_credits_invalid_amount_returns_422(self, client):
        """Admin schema enforces amount >= 1; negative values are rejected."""
        info = _register(client)
        r = client.post(
            "/v1/admin/users/credits",
            json={"user_id": info["user_id"], "amount": -20, "reason": "Correction"},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code in (400, 422)

    def test_set_subscription_grants_premium(self, client):
        info = _register(client)
        r = client.post(
            "/v1/admin/users/subscription",
            json={"user_id": info["user_id"], "plan": "pro"},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["subscription"]["plan"] == "pro"
        assert body["subscription"]["status"] == "active"
        assert body["subscription"]["premium_voices"] is True
        assert body["credits"]["balance"] == 60 + 7200  # signup + pro monthly grant
        # reflected on the user-facing endpoint
        sub = client.get("/v1/me/subscription", headers=info["headers"]).json()
        assert sub["plan"] == "pro" and sub["premium_voices"] is True

    def test_set_subscription_without_credits(self, client):
        info = _register(client)
        r = client.post(
            "/v1/admin/users/subscription",
            json={"user_id": info["user_id"], "plan": "plus", "grant_credits": False},
            headers=ADMIN_HEADERS,
        )
        assert r.json()["subscription"]["plan"] == "plus"
        assert r.json()["credits"]["balance"] == 60  # no extra grant

    def test_set_subscription_downgrade_free(self, client):
        info = _register(client)
        client.post("/v1/admin/users/subscription",
                    json={"user_id": info["user_id"], "plan": "pro"}, headers=ADMIN_HEADERS)
        r = client.post("/v1/admin/users/subscription",
                        json={"user_id": info["user_id"], "plan": "free"}, headers=ADMIN_HEADERS)
        assert r.json()["subscription"]["plan"] == "free"
        assert r.json()["subscription"]["premium_voices"] is False

    def test_set_subscription_no_key_returns_401(self, client):
        info = _register(client)
        r = client.post(
            "/v1/admin/users/subscription",
            json={"user_id": info["user_id"], "plan": "pro"},
        )
        assert r.status_code == 401

    def test_set_subscription_unknown_user_404(self, client):
        r = client.post(
            "/v1/admin/users/subscription",
            json={"user_id": "00000000-0000-0000-0000-000000000000", "plan": "pro"},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Project render edge cases
# ---------------------------------------------------------------------------

class TestProjectRender:
    def test_render_without_blocks_returns_409(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.post(f"/v1/projects/{pid}/render", headers=info["headers"])
        assert r2.status_code == 409

    def test_render_with_block_without_variant_returns_409(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        r = client.post("/v1/projects", json={"type": "tts"}, headers=info["headers"])
        pid = r.json()["id"]
        voice = _pick_voice(client, info["headers"])
        b_r = client.post(
            f"/v1/projects/{pid}/blocks",
            json={"text": "No variant", "voice_id": voice["id"]},
            headers=info["headers"],
        )
        bid = b_r.json()["id"]
        r2 = client.post(f"/v1/projects/{pid}/render", headers=info["headers"])
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "PROJECT_NOT_RENDERABLE"
        assert bid in r2.json()["error"]["details"]["blocks_without_variant"]

    def test_render_voice_changer_project_returns_400(self, client):
        info = _register(client)
        r = client.post("/v1/projects", json={"type": "voice_changer"}, headers=info["headers"])
        pid = r.json()["id"]
        r2 = client.post(f"/v1/projects/{pid}/render", headers=info["headers"])
        assert r2.status_code == 400

    def test_full_render_flow(self, client):
        info = _signup(client)
        _grant_plus(client, info)
        r = client.post("/v1/projects", json={"type": "tts", "title": "Render test"}, headers=info["headers"])
        pid = r.json()["id"]
        voice = _pick_voice(client, info["headers"])
        for text in ["Block A.", "Block B."]:
            b_r = client.post(
                f"/v1/projects/{pid}/blocks",
                json={"text": text, "voice_id": voice["id"]},
                headers=info["headers"],
            )
            bid = b_r.json()["id"]
            rr = client.post(f"/v1/blocks/{bid}/rerender", headers=info["headers"])
            _wait_job(client, info["headers"], rr.json()["job"]["id"])
        r2 = client.post(f"/v1/projects/{pid}/render", headers=info["headers"])
        assert r2.status_code == 202
        job = _wait_job(client, info["headers"], r2.json()["job"]["id"])
        assert job["status"] == "completed"
        assert job["credits_charged"] == 0  # render is free


# ---------------------------------------------------------------------------
# Error shape consistency
# ---------------------------------------------------------------------------

class TestErrorShapes:
    """Every non-2xx response must have { error: { code, message } }."""

    def _assert_error_shape(self, r):
        assert "error" in r.json(), f"Missing 'error' key: {r.json()}"
        err = r.json()["error"]
        assert "code" in err, f"Missing 'code': {err}"
        assert "message" in err, f"Missing 'message': {err}"

    def test_401_has_error_shape(self, client):
        r = client.get("/v1/me")
        self._assert_error_shape(r)

    def test_404_has_error_shape(self, client):
        info = _register(client)
        r = client.get(f"/v1/projects/{uuid.uuid4()}", headers=info["headers"])
        self._assert_error_shape(r)

    def test_402_has_error_shape(self, client):
        info = _register(client)
        voice = _pick_voice(client, info["headers"])
        r = client.post(
            "/v1/tts/generate",
            json={"text": "x" * 1500, "voice_id": voice["id"]},
            headers=info["headers"],
        )
        self._assert_error_shape(r)
        assert "details" in r.json()["error"]

    def test_403_has_error_shape(self, client):
        info = _register(client)
        premium = _pick_voice(client, info["headers"], premium=True)
        r = client.post(
            "/v1/tts/generate",
            json={"text": "Hello", "voice_id": premium["id"]},
            headers=info["headers"],
        )
        self._assert_error_shape(r)

    def test_409_has_error_shape(self, client):
        info = _register(client)
        rule = {
            "term": f"Shape{uuid.uuid4().hex[:4]}",
            "pronunciation": "x",
            "rule_type": "word",
            "locale": "en",
        }
        client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        r = client.post("/v1/pronunciation-rules", json=rule, headers=info["headers"])
        self._assert_error_shape(r)

    def test_400_has_error_shape(self, client):
        info = _register(client)
        r = client.post("/v1/auth/register", json={"user_id": "bad-uuid"})
        self._assert_error_shape(r)

