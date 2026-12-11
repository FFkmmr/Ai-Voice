"""AI provider abstraction.

Provider API keys live only on the backend. Two implementations:

  MockProvider — generates playable WAV tones, no external services (dev/test).

  FalProvider  — fal.ai queue API (FAL_BASE_URL, submit → poll → fetch result):
    * TTS           → FAL_SPEECH_MODEL (minimax/speech-02-turbo)
    * Voice Changer → FAL_REFINE_MODEL (ace-step/audio-to-audio)
    * Dubbing       → FAL_DUBBING_MODEL (elevenlabs/dubbing: аудио и видео,
                      auto-detect исходного языка, голоса сохраняются)
    * Translation   → FAL_TEXT_MODEL (openrouter/router) + FAL_TRANSLATE_LLM
    * FAL_MUSIC_MODEL — зарезервирована под будущие music-фичи, эндпоинтов нет

Selection in get_provider(): fal key set (CRM overlay or FAL_API_KEY) → FalProvider,
otherwise MockProvider. Every accepted fal request is recorded in provider_usage.
"""

import asyncio
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass

import httpx

from app.config import settings
from app.db import SessionMaker
from app.services import audio, credentials, provider_costs

log = logging.getLogger("aivoice.provider")

# very small dictionary so the mock translator looks alive in demos
_MOCK_PHRASES = {
    ("welcome to the show.", "es"): "Bienvenidos al programa.",
    ("welcome to the show.", "ru"): "Добро пожаловать на шоу.",
}


@dataclass
class ProviderResult:
    provider_job_id: str
    audio_bytes: bytes
    duration_sec: float  # 0 = unknown, the worker probes the saved file
    mime_type: str = "audio/wav"
    ext: str = ".wav"


@dataclass
class AudioSource:
    """Source audio handed to the provider (voice changer / dubbing)."""

    data: bytes
    mime_type: str
    public_url: str | None = None  # signed URL; informational, providers upload bytes themselves


class ProviderError(Exception):
    """Provider call failed; the worker maps it to a failed job + refund."""


class ProviderBadRequest(ProviderError):
    """Provider rejected the payload (4xx) — our bug, not an outage: the same
    input will fail again, so it must not be reported as "try again later"."""


class MockProvider:
    """Deterministic-ish mock: TTS duration = chars/15 (matches the credit
    estimate), tone frequency depends on voice so different voices sound
    different in previews."""

    async def _delay(self) -> None:
        await asyncio.sleep(settings.mock_provider_delay_sec)

    def _voice_freq(self, provider_voice_id: str) -> float:
        h = int(hashlib.sha256(provider_voice_id.encode()).hexdigest(), 16)
        return 160.0 + (h % 240)  # 160–400 Hz

    async def tts(
        self, text: str, provider_voice_id: str, speed: float = 1.0, pitch: int = 0,
        style: str | None = None, language: str | None = None,
    ) -> ProviderResult:
        await self._delay()
        base = max(0.5, len(text) / 15.0)
        duration = base / max(speed, 0.1)
        freq = self._voice_freq(provider_voice_id) * (2 ** (pitch / 12))
        wav = audio.generate_tone_wav(duration, freq=freq)
        return ProviderResult(f"mock-tts-{uuid.uuid4().hex[:12]}", wav, audio.wav_duration(wav))

    async def convert_voice(
        self, source: AudioSource | None, source_duration_sec: float, provider_voice_id: str,
    ) -> ProviderResult:
        await self._delay()
        wav = audio.generate_tone_wav(source_duration_sec, freq=self._voice_freq(provider_voice_id))
        return ProviderResult(f"mock-vc-{uuid.uuid4().hex[:12]}", wav, audio.wav_duration(wav))

    async def dub(
        self, source: AudioSource | None, source_duration_sec: float, target_language: str,
        provider_voice_id: str | None = None, source_language: str | None = None,
    ) -> ProviderResult:
        await self._delay()
        freq = self._voice_freq(provider_voice_id or target_language)
        wav = audio.generate_tone_wav(source_duration_sec, freq=freq)
        return ProviderResult(f"mock-dub-{uuid.uuid4().hex[:12]}", wav, audio.wav_duration(wav))

    async def translate(
        self, text: str, target_language: str, source_language: str | None = None,
    ) -> tuple[str, str]:
        """Returns (translated_text, detected_source_language)."""
        detected = source_language or "en"
        translated = _MOCK_PHRASES.get(
            (text.strip().lower(), target_language), f"[{target_language}] {text}"
        )
        return translated, detected


# minimax language_boost values by ISO 639-1
_LANGUAGE_BOOST = {
    "en": "English", "ru": "Russian", "es": "Spanish", "de": "German",
    "fr": "French", "it": "Italian", "pt": "Portuguese",
    "ja": "Japanese", "ko": "Korean", "zh": "Chinese",
}

_MIME_BY_EXT = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".flac": "audio/flac", ".mp4": "video/mp4", ".mov": "video/quicktime",
}

# minimax voice_setting.emotion accepts only this closed set — anything else is a 422
_MINIMAX_EMOTIONS = {
    "happy", "sad", "angry", "fearful", "disgusted", "surprised", "neutral",
}

# catalog style ids (Voice.styles, exposed by GET /v1/voices) -> minimax emotion
_EMOTION_BY_STYLE = {
    "narration": "neutral",
    "audiobook": "neutral",
    "conversational": "neutral",
    "promo": "happy",
}


def emotion_for_style(style: str | None) -> str | None:
    """Catalog style -> minimax emotion. An unknown style drops the emotion
    instead of failing the whole generation: a stale style_id on an old block
    should still render, just without the emotional colouring."""
    if not style:
        return None
    key = style.strip().lower()
    if key in _MINIMAX_EMOTIONS:
        return key
    emotion = _EMOTION_BY_STYLE.get(key)
    if emotion is None:
        log.warning("unknown style %r — generating without emotion", style)
    return emotion


def _http_error(what: str, model: str, status: int) -> ProviderError:
    """4xx (except 429) means fal refused our payload — not a transient outage."""
    cls = ProviderBadRequest if 400 <= status < 500 and status != 429 else ProviderError
    return cls(f"{what} failed for {model}: {status}")


class FalProvider:
    """fal.ai queue API: POST {base}/{model} → { status_url, response_url },
    poll status until COMPLETED, then fetch the result JSON."""

    def __init__(self, api_key: str):
        self._api_key = api_key

    # ---------- queue plumbing ----------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Key {self._api_key}"}

    async def _run(
        self, model: str, payload: dict, timeout_sec: int | None = None, units: float | None = None,
    ) -> dict:
        """units = billable units of the request (characters / minutes), see provider_costs."""
        timeout = httpx.Timeout(30.0, read=120.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            submit = await client.post(
                f"{settings.fal_base_url}/{model}", json=payload, headers=self._headers()
            )
            if submit.status_code >= 400:
                log.error("fal submit %s -> %s: %s", model, submit.status_code, submit.text[:500])
                raise _http_error("fal submit", model, submit.status_code)
            sub = submit.json()
            status_url, response_url = sub["status_url"], sub["response_url"]
            usage_id = await provider_costs.open_call(
                model=model, units=units, request_id=sub.get("request_id"),
                status_url=status_url, response_url=response_url,
            )

            deadline = time.monotonic() + (timeout_sec or settings.fal_timeout_sec)
            while True:
                if time.monotonic() > deadline:
                    raise ProviderError("fal request timed out")
                await asyncio.sleep(settings.fal_poll_interval_sec)
                status = (await client.get(status_url, headers=self._headers())).json()
                state = status.get("status")
                if state == "COMPLETED":
                    break
                if state in ("FAILED", "CANCELLED", "ERROR"):
                    log.error("fal job %s failed: %s", model, status)
                    await provider_costs.settle_failed(usage_id)
                    raise ProviderError(f"fal job failed: {state}")

            result = await client.get(response_url, headers=self._headers())
            if result.status_code >= 400:
                log.error("fal result %s -> %s: %s", model, result.status_code, result.text[:500])
                await provider_costs.settle_failed(usage_id)
                raise _http_error("fal result", model, result.status_code)
            data = result.json()
            await provider_costs.settle_ok(
                usage_id, model, units, data, result.headers.get("x-fal-billable-units")
            )
            return data

    async def _upload_source(self, source: AudioSource) -> str:
        """Uploads source audio to fal CDN storage and returns its URL.
        Data URIs are rejected by some models (ace-step → 500), so always upload."""
        ext = next((e for e, m in _MIME_BY_EXT.items() if m == source.mime_type), ".mp3")
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0)) as client:
            init = await client.post(
                "https://rest.fal.ai/storage/upload/initiate?storage_type=fal-cdn-v3",
                json={"content_type": source.mime_type, "file_name": f"source{ext}"},
                headers=self._headers(),
            )
            if init.status_code >= 400:
                log.error("fal storage initiate -> %s: %s", init.status_code, init.text[:300])
                raise ProviderError("fal storage upload failed")
            info = init.json()
            put = await client.put(
                info["upload_url"], content=source.data,
                headers={"Content-Type": source.mime_type},
            )
            if put.status_code >= 400:
                raise ProviderError("fal storage upload failed")
            return info["file_url"]

    @staticmethod
    def _audio_url(result: dict) -> str:
        """Output audio URL across fal model result shapes."""
        audio_field = result.get("audio")
        if isinstance(audio_field, dict) and audio_field.get("url"):
            return audio_field["url"]
        if isinstance(audio_field, str):
            return audio_field
        for key in ("audio_url", "audio_file", "video", "output"):
            value = result.get(key)
            if isinstance(value, dict) and value.get("url"):
                return value["url"]
            if isinstance(value, str) and value.startswith("http"):
                return value
        raise ProviderError("fal result has no audio url")

    async def _download(self, url: str) -> tuple[bytes, str, str]:
        """Returns (bytes, mime_type, ext)."""
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0)) as client:
            r = await client.get(url)
            r.raise_for_status()
        mime = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        path = url.split("?")[0].lower()
        ext = next((e for e in _MIME_BY_EXT if path.endswith(e)), None)
        if not mime or mime == "application/octet-stream":
            mime = _MIME_BY_EXT.get(ext or "", "audio/mpeg")
        if ext is None:
            ext = next((e for e, m in _MIME_BY_EXT.items() if m == mime), ".mp3")
        return r.content, mime, ext

    # ---------- provider interface ----------

    async def tts(
        self, text: str, provider_voice_id: str, speed: float = 1.0, pitch: int = 0,
        style: str | None = None, language: str | None = None,
    ) -> ProviderResult:
        payload: dict = {
            "text": text,
            "voice_setting": {
                "voice_id": provider_voice_id,
                "speed": speed,
                "pitch": pitch,
                "vol": 1,
            },
        }
        emotion = emotion_for_style(style)
        if emotion:
            payload["voice_setting"]["emotion"] = emotion
        boost = _LANGUAGE_BOOST.get((language or "").lower())
        if boost:
            payload["language_boost"] = boost

        model = settings.fal_speech_model
        result = await self._run(
            model, payload, units=provider_costs.units_for(model, characters=len(text))
        )
        data, mime, ext = await self._download(self._audio_url(result))
        duration = (result.get("duration_ms") or 0) / 1000
        return ProviderResult(
            provider_job_id=f"fal-tts-{uuid.uuid4().hex[:12]}",
            audio_bytes=data, duration_sec=duration, mime_type=mime, ext=ext,
        )

    async def convert_voice(
        self, source: AudioSource | None, source_duration_sec: float, provider_voice_id: str,
    ) -> ProviderResult:
        """ElevenLabs voice changer: same speech, different speaker voice.
        provider_voice_id here is the ElevenLabs voice name (e.g. 'Rachel')."""
        if source is None:
            raise ProviderError("voice changer requires source audio")
        payload: dict = {
            "audio_url": await self._upload_source(source),
            "voice": provider_voice_id,
            "output_format": "mp3_44100_128",
        }
        model = settings.fal_vc_model
        result = await self._run(
            model, payload, units=provider_costs.units_for(model, seconds=source_duration_sec)
        )
        data, mime, ext = await self._download(self._audio_url(result))
        return ProviderResult(
            provider_job_id=f"fal-vc-{uuid.uuid4().hex[:12]}",
            audio_bytes=data, duration_sec=0, mime_type=mime, ext=ext,
        )

    async def dub(
        self, source: AudioSource | None, source_duration_sec: float, target_language: str,
        provider_voice_id: str | None = None, source_language: str | None = None,
    ) -> ProviderResult:
        """ElevenLabs dubbing: принимает аудио или видео, source auto-detect,
        исходные голоса сохраняются (voice_id не используется моделью)."""
        if source is None:
            raise ProviderError("dubbing requires source media")
        if provider_voice_id:
            log.info("elevenlabs dubbing preserves original voices; voice_id ignored")
        url_key = "video_url" if source.mime_type.startswith("video/") else "audio_url"
        payload: dict = {url_key: await self._upload_source(source), "target_lang": target_language}
        if source_language:
            payload["source_lang"] = source_language

        model = settings.fal_dubbing_model
        result = await self._run(
            model, payload, timeout_sec=3300,
            units=provider_costs.units_for(model, seconds=source_duration_sec),
        )
        data, mime, ext = await self._download(self._audio_url(result))
        return ProviderResult(
            provider_job_id=f"fal-dub-{uuid.uuid4().hex[:12]}",
            audio_bytes=data, duration_sec=0, mime_type=mime, ext=ext,
        )

    async def translate(
        self, text: str, target_language: str, source_language: str | None = None,
    ) -> tuple[str, str]:
        """LLM-перевод через openrouter/router. Просим строгий JSON, при
        неудачном парсинге используем сырой ответ как перевод."""
        import json

        system = (
            "You are a translation engine. Detect the source language of the user text "
            f"and translate it into the language with ISO 639-1 code '{target_language}'. "
            'Reply with ONLY a JSON object: {"detected_source_language": "<iso 639-1>", '
            '"translated_text": "<translation>"}'
        )
        result = await self._run(
            settings.fal_text_model,
            {
                "prompt": text,
                "system_prompt": system,
                "model": settings.fal_translate_llm,
                "temperature": 0,
            },
        )
        output = (result.get("output") or "").strip()
        if result.get("error"):
            raise ProviderError(f"fal translate failed: {result['error']}")
        try:
            cleaned = output.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            parsed = json.loads(cleaned)
            return (
                str(parsed.get("translated_text") or output),
                str(parsed.get("detected_source_language") or source_language or "auto"),
            )
        except (json.JSONDecodeError, AttributeError):
            return output, source_language or "auto"


_mock = MockProvider()


async def get_provider() -> MockProvider | FalProvider:
    async with SessionMaker() as db:
        api_key = await credentials.resolve(db, credentials.FAL_API_KEY)
    return FalProvider(api_key) if api_key else _mock
