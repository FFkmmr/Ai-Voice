from fastapi import APIRouter, Response

from app.deps import DB, CurrentUser
from app.errors import ApiError
from app.schemas import TranslateRequest, TranslateResponse
from app.routers._common import plan_limit
from app.services import crm_runtime, provider_costs, ratelimit
from app.services.provider import get_provider

router = APIRouter(prefix="/translate", tags=["Translation"])

SUPPORTED_LANGUAGES = {"en", "ru", "es", "de", "fr", "it", "pt", "ja", "ko", "zh"}


@router.post("/text", response_model=TranslateResponse)
async def translate_text(body: TranslateRequest, db: DB, user: CurrentUser, response: Response):
    """Synchronous translation before TTS / dubbing confirmation. Free, rate-limited."""
    cfg = await crm_runtime.effective_settings(db)
    if len(body.text) > cfg.translate_text_max:
        raise ApiError(
            400, "TEXT_TOO_LONG", f"Maximum {cfg.translate_text_max} characters",
            {"max": cfg.translate_text_max, "actual": len(body.text)},
        )
    if body.target_language.lower() not in SUPPORTED_LANGUAGES:
        raise ApiError(
            400, "LANGUAGE_NOT_SUPPORTED", "Target language is not supported",
            {"supported": sorted(SUPPORTED_LANGUAGES)},
        )
    limit = await plan_limit(db, user, cfg.rl_translate)
    headers = ratelimit.check("translate", user.id, limit)
    response.headers.update(headers)

    provider_costs.usage_scope.set(provider_costs.Scope("translate", user_id=user.id))
    translated, detected = await (await get_provider()).translate(
        body.text, body.target_language.lower(), body.source_language
    )
    return TranslateResponse(
        translated_text=translated,
        detected_source_language=detected,
        target_language=body.target_language.lower(),
    )
