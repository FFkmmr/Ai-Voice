"""AI provider abstraction.

Provider API keys live only here, on the backend. The default MockProvider
generates real WAV audio so every flow works without external services —
swap in a real provider (Murf/ElevenLabs/...) by implementing the same
interface and wiring it in get_provider().
"""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass

from app.config import settings
from app.services import audio

# very small dictionary so the mock translator looks alive in demos
_MOCK_PHRASES = {
    ("welcome to the show.", "es"): "Bienvenidos al programa.",
    ("welcome to the show.", "ru"): "Добро пожаловать на шоу.",
}


@dataclass
class ProviderResult:
    provider_job_id: str
    audio_wav: bytes
    duration_sec: float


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
        self, source_duration_sec: float, provider_voice_id: str,
    ) -> ProviderResult:
        await self._delay()
        wav = audio.generate_tone_wav(source_duration_sec, freq=self._voice_freq(provider_voice_id))
        return ProviderResult(f"mock-vc-{uuid.uuid4().hex[:12]}", wav, audio.wav_duration(wav))

    async def dub(
        self, source_duration_sec: float, target_language: str,
        provider_voice_id: str | None = None,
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


_provider = MockProvider()


def get_provider() -> MockProvider:
    return _provider
