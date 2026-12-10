import asyncio

from fastapi import APIRouter, Query, Response
from fastapi.responses import FileResponse
from sqlalchemy import select

from app.config import settings
from app.deps import DB, CurrentUser
from app.errors import not_found
from app.models import Voice
from app.schemas import VoiceResponse, VoicesListResponse
from app.services.provider import get_provider
from app.services import provider_costs, storage

router = APIRouter(prefix="/voices", tags=["Voices"])

# short neutral sample phrase per language for voice previews (fallback: en)
SAMPLE_PHRASE = {
    "en": "Hi, this is a preview of my voice.",
    "ru": "Привет, это пример звучания моего голоса.",
    "es": "Hola, esta es una muestra de mi voz.",
    "de": "Hallo, das ist eine Hörprobe meiner Stimme.",
    "fr": "Bonjour, ceci est un aperçu de ma voix.",
    "it": "Ciao, questa è un'anteprima della mia voce.",
    "pt": "Olá, esta é uma amostra da minha voz.",
    "ja": "こんにちは、これは私の声のサンプルです。",
    "ko": "안녕하세요, 제 목소리 샘플입니다.",
    "zh": "你好，这是我的声音样本。",
}

_PREVIEW_EXTS = (".mp3", ".wav", ".m4a")
_MIME_BY_EXT = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4"}
_preview_locks: dict[str, asyncio.Lock] = {}


def _preview_url(voice_id: str) -> str:
    return f"{settings.base_url}{settings.api_prefix}/voices/{voice_id}/preview"


def _lock_for(voice_id: str) -> asyncio.Lock:
    lock = _preview_locks.get(voice_id)
    if lock is None:
        lock = _preview_locks[voice_id] = asyncio.Lock()
    return lock


def _cached_preview(voice_id: str) -> str | None:
    for ext in _PREVIEW_EXTS:
        rel = f"previews/{voice_id}{ext}"
        if storage.exists(rel):
            return rel
    return None


@router.get("", response_model=VoicesListResponse)
async def list_voices(
    db: DB,
    user: CurrentUser,
    response: Response,
    language: str | None = Query(default=None),
    feature: str | None = Query(default=None, pattern="^(tts|voice_changer|dubbing)$"),
):
    stmt = select(Voice).where(Voice.is_active.is_(True)).order_by(Voice.sort_order)
    if language:
        stmt = stmt.where(Voice.language == language.lower())
    voices = list((await db.execute(stmt)).scalars())
    if feature:
        voices = [v for v in voices if feature in (v.supported_features or [])]

    all_languages = sorted(
        {v.language for v in (await db.execute(select(Voice).where(Voice.is_active.is_(True)))).scalars()}
    )
    response.headers["Cache-Control"] = "max-age=3600"
    return VoicesListResponse(
        voices=[
            VoiceResponse(
                id=v.id,
                name=v.name,
                language=v.language,
                locale=v.locale,
                gender=v.gender,
                styles=v.styles or [],
                # computed on our own domain (valid TLS via Traefik); generated on first hit
                preview_url=_preview_url(v.id),
                is_premium=v.is_premium,
                supported_features=v.supported_features or [],
            )
            for v in voices
        ],
        languages=all_languages,
    )


@router.get("/{voice_id}/preview", include_in_schema=True)
async def voice_preview(voice_id: str, db: DB):
    """Public (no auth) voice sample. Generated on first request via the provider
    and cached permanently so the catalog has working previews on our own domain."""
    voice = await db.get(Voice, voice_id)
    if voice is None or not voice.is_active:
        raise not_found("Voice")

    rel = _cached_preview(voice_id)
    if rel is None:
        async with _lock_for(voice_id):
            rel = _cached_preview(voice_id)  # re-check after acquiring the lock
            if rel is None:
                phrase = SAMPLE_PHRASE.get(voice.language, SAMPLE_PHRASE["en"])
                provider_costs.usage_scope.set(provider_costs.Scope("voice_preview"))
                result = await (await get_provider()).tts(
                    phrase, voice.provider_voice_id, language=voice.language
                )
                rel = f"previews/{voice_id}{result.ext}"
                storage.save_bytes(rel, result.audio_bytes)

    ext = "." + rel.rsplit(".", 1)[-1]
    return FileResponse(
        storage.abs_path(rel),
        media_type=_MIME_BY_EXT.get(ext, "audio/mpeg"),
        headers={"Cache-Control": "public, max-age=86400"},
    )
