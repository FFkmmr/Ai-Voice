"""Voice catalog seed. In production the catalog is synced from the AI
provider by a periodic task; this seed gives the dev environment a realistic
picker out of the box."""

from sqlalchemy import func, select

from app.db import SessionMaker
from app.models import Voice

ALL = ["tts", "voice_changer", "dubbing"]

SEED_VOICES = [
    # name, language, locale, gender, styles, premium, features
    ("Natalie", "en", "en-US", "female", ["narration", "promo"], False, ALL),
    ("Ken", "en", "en-US", "male", ["conversational"], False, ALL),
    ("Amara", "en", "en-GB", "female", ["narration", "audiobook"], True, ALL),
    ("Diego", "es", "es-ES", "male", ["conversational", "promo"], False, ALL),
    ("Lucia", "es", "es-MX", "female", ["narration"], True, ALL),
    ("Alisa", "ru", "ru-RU", "female", ["narration", "promo"], False, ALL),
    ("Maxim", "ru", "ru-RU", "male", ["conversational"], False, ["tts", "voice_changer"]),
    ("Greta", "de", "de-DE", "female", ["narration"], False, ALL),
    ("Louis", "fr", "fr-FR", "male", ["conversational", "narration"], True, ALL),
    ("Sakura", "ja", "ja-JP", "female", ["narration"], True, ["tts", "dubbing"]),
]


async def seed_voices() -> None:
    async with SessionMaker() as db:
        count = (await db.execute(select(func.count(Voice.id)))).scalar_one()
        if count:
            return
        for i, (name, lang, locale, gender, styles, premium, features) in enumerate(SEED_VOICES):
            db.add(
                Voice(
                    provider_voice_id=f"mock-{name.lower()}",
                    name=name,
                    language=lang,
                    locale=locale,
                    gender=gender,
                    styles=styles,
                    preview_url=f"https://cdn.aivoice.app/voices/{name.lower()}.mp3",
                    is_premium=premium,
                    supported_features=features,
                    sort_order=i,
                )
            )
        await db.commit()
