"""Regression tests: catalog style_id must never reach minimax as an emotion.

Bug: style ids from the voice catalog ("conversational", "narration", "promo",
"audiobook") were written straight into voice_setting.emotion, which only accepts
happy/sad/angry/fearful/disgusted/surprised/neutral. fal answered 422, the job
failed as PROVIDER_FAILED ("temporarily unavailable") and credits were refunded —
every single generation carrying a style.
"""

import os
import tempfile
import uuid

_tmp = tempfile.mkdtemp(prefix="aivoice_style_test_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/test.db"
os.environ["STORAGE_DIR"] = f"{_tmp}/storage"
os.environ["BASE_URL"] = "http://testserver"
os.environ["FAL_API_KEY"] = ""  # MockProvider

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def _auth(client):
    uid = str(uuid.uuid4())
    r = client.post("/v1/auth/register", json={"user_id": uid})
    return uid, {"Authorization": f"Bearer {r.json()['access_token']}"}


def _voice_with_style(client, headers):
    for v in client.get("/v1/voices", headers=headers).json()["voices"]:
        if v["styles"] and not v["is_premium"] and "tts" in v["supported_features"]:
            return v
    raise AssertionError("seed catalog has no free voice with styles")


# ---------- style -> emotion mapping ----------

def test_catalog_styles_map_to_valid_emotions():
    from app.services.provider import _MINIMAX_EMOTIONS, emotion_for_style
    for style in ("conversational", "narration", "promo", "audiobook"):
        assert emotion_for_style(style) in _MINIMAX_EMOTIONS


def test_every_seeded_style_is_mapped():
    """A style shipped in the catalog must never fall back to 'no emotion'."""
    from app.seed import SEED_VOICES
    from app.services.provider import _MINIMAX_EMOTIONS, emotion_for_style
    for voice in SEED_VOICES:
        for style in voice[6]:
            assert emotion_for_style(style) in _MINIMAX_EMOTIONS, style


def test_raw_emotions_pass_through():
    from app.services.provider import emotion_for_style
    assert emotion_for_style("happy") == "happy"
    assert emotion_for_style("Neutral") == "neutral"


def test_unknown_style_is_dropped_not_fatal():
    from app.services.provider import emotion_for_style
    assert emotion_for_style("whisper-shout") is None
    assert emotion_for_style(None) is None
    assert emotion_for_style("") is None


# ---------- input validation ----------

def test_generate_rejects_style_the_voice_lacks(client):
    _uid, headers = _auth(client)
    voice = _voice_with_style(client, headers)
    r = client.post(
        "/v1/tts/generate",
        headers=headers,
        json={"text": "Hello there.", "voice_id": voice["id"], "style_id": "no-such-style"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert r.json()["error"]["details"]["allowed_styles"] == voice["styles"]


def test_generate_accepts_a_catalog_style(client):
    _uid, headers = _auth(client)
    voice = _voice_with_style(client, headers)
    r = client.post(
        "/v1/tts/generate",
        headers=headers,
        json={"text": "Hello there.", "voice_id": voice["id"], "style_id": voice["styles"][0]},
    )
    assert r.status_code == 202


def test_preview_rejects_style_the_voice_lacks(client):
    _uid, headers = _auth(client)
    voice = _voice_with_style(client, headers)
    r = client.post(
        "/v1/tts/preview",
        headers=headers,
        json={"text": "Hi.", "voice_id": voice["id"], "style_id": "no-such-style"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


# ---------- provider error classification ----------

def test_4xx_is_a_bad_request_5xx_is_an_outage():
    from app.services.provider import ProviderBadRequest, ProviderError, _http_error
    assert isinstance(_http_error("fal result", "m", 422), ProviderBadRequest)
    assert isinstance(_http_error("fal result", "m", 400), ProviderBadRequest)
    # rate limiting and server errors are transient -> plain ProviderError
    assert not isinstance(_http_error("fal result", "m", 429), ProviderBadRequest)
    assert not isinstance(_http_error("fal result", "m", 503), ProviderBadRequest)
    assert isinstance(_http_error("fal result", "m", 503), ProviderError)
