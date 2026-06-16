"""Voice catalog seed. In production the catalog is synced from the AI
provider by a periodic task; this seed gives the dev environment a realistic
picker out of the box."""

from sqlalchemy import func, select

from app.db import SessionMaker
from app.models import Voice

ALL = ["tts", "voice_changer", "dubbing"]

# provider_voice_id = minimax voice ids (TTS via fal-ai/minimax/speech-02-turbo)
# vc_voice_id       = ElevenLabs voice name (Voice Changer via fal-ai/elevenlabs/voice-changer)
#                     None = voice not available for voice_changer
SEED_VOICES = [
    # name, provider_voice_id, vc_voice_id, language, locale, gender, styles, premium, features
    ("Natalie", "Calm_Woman",        "Rachel",    "en", "en-US", "female", ["narration", "promo"],        False, ALL),
    ("Ken",     "Casual_Guy",        "Adam",      "en", "en-US", "male",   ["conversational"],            False, ALL),
    ("Amara",   "Wise_Woman",        "Aria",      "en", "en-GB", "female", ["narration", "audiobook"],    True,  ALL),
    ("Diego",   "Deep_Voice_Man",    "George",    "es", "es-ES", "male",   ["conversational", "promo"],   False, ALL),
    ("Lucia",   "Lively_Girl",       "Laura",     "es", "es-MX", "female", ["narration"],                 True,  ALL),
    ("Alisa",   "Sweet_Girl_2",      "Matilda",   "ru", "ru-RU", "female", ["narration", "promo"],        False, ALL),
    ("Maxim",   "Patient_Man",       "Liam",      "ru", "ru-RU", "male",   ["conversational"],            False, ["tts", "voice_changer"]),
    ("Greta",   "Inspirational_girl","Charlotte", "de", "de-DE", "female", ["narration"],                 False, ALL),
    ("Louis",   "Determined_Man",    "Charlie",   "fr", "fr-FR", "male",   ["conversational", "narration"], True, ALL),
    ("Sakura",  "Lovely_Girl",       None,        "ja", "ja-JP", "female", ["narration"],                 True,  ["tts", "dubbing"]),
]


async def seed_voices() -> None:
    async with SessionMaker() as db:
        count = (await db.execute(select(func.count(Voice.id)))).scalar_one()
        if count:
            return
        for i, (name, provider_id, vc_id, lang, locale, gender, styles, premium, features) in enumerate(SEED_VOICES):
            db.add(
                Voice(
                    provider_voice_id=provider_id,
                    vc_voice_id=vc_id,
                    name=name,
                    language=lang,
                    locale=locale,
                    gender=gender,
                    styles=styles,
                    # preview_url is computed dynamically by the voices router
                    # (GET /voices/{id}/preview on our own domain) — not stored
                    preview_url="",
                    is_premium=premium,
                    supported_features=features,
                    sort_order=i,
                )
            )
        await db.commit()
