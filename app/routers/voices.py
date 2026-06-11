from fastapi import APIRouter, Query, Response
from sqlalchemy import select

from app.deps import DB, CurrentUser
from app.models import Voice
from app.schemas import VoiceResponse, VoicesListResponse

router = APIRouter(prefix="/voices", tags=["Voices"])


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
                preview_url=v.preview_url,
                is_premium=v.is_premium,
                supported_features=v.supported_features or [],
            )
            for v in voices
        ],
        languages=all_languages,
    )
