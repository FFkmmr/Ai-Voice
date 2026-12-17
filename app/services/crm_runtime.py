"""Values the CRM may change without a redeploy: credit tariffs and an allowlist
of product settings. Overrides live in `crm_overrides` and are read from the
database on use, so every worker honours a change immediately.
"""

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.models import CrmOverride, utcnow

TARIFF = "tariff"
SETTING = "setting"

TARIFF_TOKENS_MAX = 1000
TARIFF_DECIMAL_PLACES = 2
CLOUDPAYMENTS_APP_ID = "cloudpayments.app_id"


class CrmBadRequest(Exception):
    pass


class CrmConflict(Exception):
    pass


class CrmNotFound(Exception):
    pass


@dataclass(frozen=True)
class TariffSpec:
    tariff_id: str
    name: str
    model_field: str  # Settings attribute holding the provider model


TARIFFS: tuple[TariffSpec, ...] = (
    TariffSpec("tts", "Text to speech", "fal_speech_model"),
    TariffSpec("voice_change", "Voice changer", "fal_vc_model"),
    TariffSpec("dubbing", "Dubbing", "fal_dubbing_model"),
)
_TARIFF_BY_ID = {t.tariff_id: t for t in TARIFFS}

# job_type -> tariff; job types absent here are free (previews, local render/export)
JOB_TARIFF = {
    "tts": "tts",
    "block_render": "tts",
    "voice_change": "voice_change",
    "dubbing": "dubbing",
}


@dataclass(frozen=True)
class SettingSpec:
    setting_id: str
    field: str  # Settings attribute
    index: int | None  # position inside a (free, paid) tuple
    label: str
    group: str
    minimum: int
    maximum: int  # for kind "text": the maximum length
    kind: str = "integer"  # integer | text
    description: str = ""

    def base(self, cfg: Settings) -> int | str:
        value = getattr(cfg, self.field)
        if self.kind == "text":
            return str(value or "").strip()
        return int(value if self.index is None else value[self.index])

    def parse(self, value: object) -> int | str:
        if self.kind == "text":
            # "" is allowed: it switches the feature off
            if not isinstance(value, str):
                raise CrmBadRequest(f"{self.setting_id} must be a string")
            text = value.strip()
            if len(text) > self.maximum:
                raise CrmBadRequest(f"{self.setting_id} must be at most {self.maximum} characters")
            if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text):
                raise CrmBadRequest(f"{self.setting_id} must not contain whitespace or control characters")
            return text
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise CrmBadRequest(f"{self.setting_id} must be an integer")
        text = str(value).strip()
        if not text.isascii() or not text.isdigit() or len(text) > len(str(self.maximum)):
            raise CrmBadRequest(f"{self.setting_id} must be an integer")
        number = int(text)
        if not self.minimum <= number <= self.maximum:
            raise CrmBadRequest(
                f"{self.setting_id} must be between {self.minimum} and {self.maximum}"
            )
        return number


def _pair(field: str, label: str, group: str, minimum: int, maximum: int) -> tuple[SettingSpec, ...]:
    return (
        SettingSpec(f"{field}.free", field, 0, f"{label} (free plan)", group, minimum, maximum),
        SettingSpec(f"{field}.paid", field, 1, f"{label} (paid plan)", group, minimum, maximum),
    )


SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec("signup_grant", "signup_grant", None, "Signup credits", "Credits", 0, 100_000),
    SettingSpec("block_text_max", "block_text_max", None,
                "Maximum text length of a block, characters", "Limits", 1, 20_000),
    SettingSpec("preview_text_max", "preview_text_max", None,
                "Maximum text length of a preview, characters", "Limits", 1, 5_000),
    SettingSpec("translate_text_max", "translate_text_max", None,
                "Maximum text length of a translation, characters", "Limits", 1, 50_000),
    SettingSpec("blocks_per_project_max", "blocks_per_project_max", None,
                "Maximum blocks per project", "Limits", 1, 1_000),
    SettingSpec("variants_per_block_max", "variants_per_block_max", None,
                "Maximum variants per block", "Limits", 1, 100),
    *_pair("voice_changer_max_duration", "Voice changer source length, seconds", "Limits", 1, 86_400),
    *_pair("dubbing_max_duration", "Dubbing source length, seconds", "Limits", 1, 86_400),
    *_pair("rl_jobs_total", "Generation jobs per 24h", "Rate limits", 0, 100_000),
    *_pair("rl_tts_preview", "TTS previews per 24h", "Rate limits", 0, 100_000),
    *_pair("rl_pronunciation_preview", "Pronunciation previews per 24h", "Rate limits", 0, 100_000),
    *_pair("rl_translate", "Translations per 24h", "Rate limits", 0, 100_000),
    SettingSpec(
        CLOUDPAYMENTS_APP_ID, "cloudpayments_app_id", None, "UUID CloudPayments", "CloudPayments", 0, 128,
        kind="text",
        description=(
            "App id (app_id) in the BroadApps payment aggregator (CLOUDPAYMENTS_APP_ID). Card payments "
            "work when both it and API KEY CloudPayments are set."
        ),
    ),
)
_SETTING_BY_ID = {s.setting_id: s for s in SETTINGS}


async def _rows(db: AsyncSession, resource: str) -> dict[str, CrmOverride]:
    rows = (await db.execute(select(CrmOverride).where(CrmOverride.resource == resource))).scalars()
    return {row.item_id: row for row in rows}


def aware(value: datetime | None) -> datetime | None:
    """Timestamps are stored as naive UTC."""
    return value.replace(tzinfo=timezone.utc) if value is not None else None


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def check_version(current: datetime | None, expected: datetime | None) -> None:
    if expected is not None and current != _naive_utc(expected):
        raise CrmConflict("Changed by another operator, reload and retry")


async def _store(
    db: AsyncSession, resource: str, item_id: str, row: CrmOverride | None, value, actor: str | None
) -> CrmOverride:
    if row is None:
        row = CrmOverride(resource=resource, item_id=item_id, value={"v": value})
        db.add(row)
    else:
        row.value = {"v": value}
    row.actor = (actor or "admin")[:255]
    row.updated_at = utcnow()
    return row


# ---------- tariffs ----------

def _tariff_value(spec: TariffSpec, row: CrmOverride | None) -> float:
    if row is not None:
        value = row.value.get("v")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= TARIFF_TOKENS_MAX:
            return float(value)
    return float(settings.credit_tariffs[spec.tariff_id])


async def tariff(db: AsyncSession, tariff_id: str) -> float:
    """Credits per second currently charged for an operation."""
    spec = _TARIFF_BY_ID[tariff_id]
    row = await db.get(CrmOverride, (TARIFF, tariff_id))
    return _tariff_value(spec, row)


def _tariff_item(spec: TariffSpec, row: CrmOverride | None) -> dict:
    return {
        "tariff_id": spec.tariff_id,
        "kind": "other",
        "name": spec.name,
        "provider": "fal",
        "model": getattr(settings, spec.model_field),
        "unit": "second",
        "options": None,
        "tokens": _tariff_value(spec, row),
        "updated_at": aware(row.updated_at) if row is not None else None,
    }


async def list_tariffs(db: AsyncSession) -> list[dict]:
    rows = await _rows(db, TARIFF)
    return [_tariff_item(spec, rows.get(spec.tariff_id)) for spec in TARIFFS]


async def update_tariff(
    db: AsyncSession, tariff_id: str, tokens: float, if_updated_at: datetime | None, actor: str | None
) -> dict:
    spec = _TARIFF_BY_ID.get(tariff_id)
    if spec is None:
        raise CrmBadRequest("Unknown tariff")
    if not 0 <= tokens <= TARIFF_TOKENS_MAX:
        raise CrmBadRequest(f"tokens must be between 0 and {TARIFF_TOKENS_MAX}")
    if round(tokens, TARIFF_DECIMAL_PLACES) != tokens:
        raise CrmBadRequest(f"tokens allows at most {TARIFF_DECIMAL_PLACES} decimal places")
    row = await db.get(CrmOverride, (TARIFF, tariff_id))
    check_version(row.updated_at if row is not None else None, if_updated_at)
    previous = _tariff_value(spec, row)
    changed = previous != tokens
    if changed:
        row = await _store(db, TARIFF, tariff_id, row, tokens, actor)
        await db.commit()
    return {
        **_tariff_item(spec, row),
        "previous_tokens": previous,
        "changed": changed,
        "effective_after_seconds": 0,
    }


# ---------- settings ----------

def _setting_value(spec: SettingSpec, row: CrmOverride | None, cfg: Settings) -> int | str:
    if row is not None:
        try:
            return spec.parse(row.value.get("v"))
        except CrmBadRequest:
            pass
    return spec.base(cfg)


async def effective_settings(db: AsyncSession) -> Settings:
    """Config with the CRM setting overrides applied."""
    rows = await _rows(db, SETTING)
    if not rows:
        return settings
    update: dict = {}
    for spec in SETTINGS:
        row = rows.get(spec.setting_id)
        if row is None:
            continue
        value = _setting_value(spec, row, settings)
        if spec.index is None:
            update[spec.field] = value
        else:
            pair = list(update.get(spec.field, getattr(settings, spec.field)))
            pair[spec.index] = value
            update[spec.field] = tuple(pair)
    return settings.model_copy(update=update) if update else settings


def _setting_item(spec: SettingSpec, row: CrmOverride | None) -> dict:
    if spec.kind == "text":
        return {
            "setting_id": spec.setting_id,
            "type": "string",
            "label": spec.label,
            "value": str(_setting_value(spec, row, settings)),
            "group": spec.group,
            "description": spec.description,
            "constraints": {"max_length": spec.maximum},
            "readonly": False,
            "updated_at": aware(row.updated_at) if row is not None else None,
        }
    return {
        "setting_id": spec.setting_id,
        "type": "string",
        "label": spec.label,
        "value": str(_setting_value(spec, row, settings)),
        "group": spec.group,
        "description": f"Integer, {spec.minimum}-{spec.maximum}.",
        "constraints": {"max_length": len(str(spec.maximum))},
        "readonly": False,
        "updated_at": aware(row.updated_at) if row is not None else None,
    }


async def setting_value(db: AsyncSession, setting_id: str) -> int | str:
    """Effective value of one setting, read from the database now."""
    spec = _SETTING_BY_ID[setting_id]
    return _setting_value(spec, await db.get(CrmOverride, (SETTING, setting_id)), settings)


async def list_settings(db: AsyncSession) -> list[dict]:
    rows = await _rows(db, SETTING)
    return [_setting_item(spec, rows.get(spec.setting_id)) for spec in SETTINGS]


async def update_setting(
    db: AsyncSession, setting_id: str, value: object, if_updated_at: datetime | None, actor: str | None
) -> dict:
    spec = _SETTING_BY_ID.get(setting_id)
    if spec is None:
        raise CrmBadRequest("Unknown setting")
    row = await db.get(CrmOverride, (SETTING, setting_id))
    check_version(row.updated_at if row is not None else None, if_updated_at)
    parsed = spec.parse(value)
    previous = _setting_value(spec, row, settings)
    changed = previous != parsed
    if changed:
        row = await _store(db, SETTING, setting_id, row, parsed, actor)
        await db.commit()
    return {
        **_setting_item(spec, row),
        "previous_value": str(previous),
        "changed": changed,
        "effective_after_seconds": 0,
    }
