"""Regression tests for the prod bugfix batch:
  - dubbing language normalization to ISO 639-1
  - format-aware project assembly (concat_audio)
  - public voice preview endpoint (lazy-generated + cached)
"""

import os
import tempfile
import uuid

_tmp = tempfile.mkdtemp(prefix="aivoice_bugfix_test_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/test.db"
os.environ["STORAGE_DIR"] = f"{_tmp}/storage"
os.environ["BASE_URL"] = "http://testserver"
os.environ["FAL_API_KEY"] = ""  # MockProvider (real playable WAV)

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


# ---------- language normalization (bug A) ----------

def test_normalize_language_names_and_codes():
    from app.services.lang import normalize_language
    assert normalize_language("English") == "en"
    assert normalize_language("english") == "en"
    assert normalize_language("EN") == "en"
    assert normalize_language("Russian") == "ru"
    assert normalize_language("русский") == "ru"
    assert normalize_language("en-US") == "en"
    assert normalize_language("Spanish") == "es"
    assert normalize_language("klingon") is None
    assert normalize_language(None) is None
    assert normalize_language("") is None


def test_dubbing_rejects_unsupported_language(client):
    _uid, headers = _auth(client)
    r = client.post(
        "/v1/dubbing/start",
        headers=headers,
        json={"asset_id": "does-not-matter", "target_language": "klingon"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "LANGUAGE_NOT_SUPPORTED"


def test_dubbing_accepts_language_name(client):
    """target_language='English' must pass normalization (reaches asset check, not language error)."""
    _uid, headers = _auth(client)
    r = client.post(
        "/v1/dubbing/start",
        headers=headers,
        json={"asset_id": str(uuid.uuid4()), "target_language": "English"},
    )
    # language accepted -> fails later on the missing asset, NOT on language
    assert r.status_code == 404
    assert r.json()["error"]["code"] != "LANGUAGE_NOT_SUPPORTED"


# ---------- format-aware assembly (bug B) ----------

def test_concat_audio_wav_path():
    from app.services import audio
    a = audio.generate_tone_wav(0.3, freq=220)
    b = audio.generate_tone_wav(0.3, freq=330)
    data, mime, ext, dur = audio.concat_audio([(a, 0.0, 0.1), (b, 0.1, 0.0)])
    assert mime == "audio/wav" and ext == ".wav"
    assert data[:4] == b"RIFF"
    assert dur > 0.6  # two 0.3s tones + 0.2s of pauses


def test_is_wav_detects_riff():
    from app.services import audio
    assert audio._is_wav(audio.generate_tone_wav(0.1)) is True
    assert audio._is_wav(b"ID3\x04not-a-wav") is False


# ---------- voice preview (bug C) ----------

def test_voices_preview_url_on_our_domain(client):
    _uid, headers = _auth(client)
    voices = client.get("/v1/voices", headers=headers).json()["voices"]
    assert voices
    for v in voices:
        assert v["preview_url"] == f"http://testserver/v1/voices/{v['id']}/preview"


def test_voice_preview_public_and_cached(client):
    _uid, headers = _auth(client)
    voice_id = client.get("/v1/voices", headers=headers).json()["voices"][0]["id"]

    # public: no auth header required
    r = client.get(f"/v1/voices/{voice_id}/preview")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/")
    assert len(r.content) > 0

    # second call served from cache, same bytes
    r2 = client.get(f"/v1/voices/{voice_id}/preview")
    assert r2.status_code == 200
    assert r2.content == r.content


def test_voice_preview_unknown_voice_404(client):
    r = client.get(f"/v1/voices/{uuid.uuid4()}/preview")
    assert r.status_code == 404
