"""CRM-managed credentials: write-only secrets over the .env values.

A value is stored Fernet-encrypted in `crm_credentials`; the API returns
metadata and a fingerprint only. Resolution order: CRM overlay ("" = explicitly
disabled) -> environment. Callers read the effective value with resolve().
"""

import hashlib
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import CrmCredential, utcnow
from app.services.crm_runtime import CrmBadRequest, aware

FAL_API_KEY = "fal.api_key"
ADAPTY_WEBHOOK_SECRET = "adapty.webhook_secret"
CLOUDPAYMENTS_API_TOKEN = "cloudpayments.api_token"

MAX_LENGTH = 4096


class CredentialUnavailable(Exception):
    """Storage key missing, or a stored value cannot be decrypted."""


@dataclass(frozen=True)
class Spec:
    credential_id: str
    label: str
    group: str
    description: str
    env_field: str


SPECS: tuple[Spec, ...] = (
    Spec(FAL_API_KEY, "fal.ai API key", "AI providers",
         "Key for TTS, voice changer, dubbing and translation. Empty = mock provider.", "fal_api_key"),
    Spec(ADAPTY_WEBHOOK_SECRET, "Adapty webhook secret", "Adapty",
         "Bearer secret of the purchase webhook; must match the Adapty console.", "adapty_webhook_secret"),
    Spec(CLOUDPAYMENTS_API_TOKEN, "API KEY CloudPayments", "CloudPayments",
         "Bearer token of the app in the BroadApps payment aggregator: card payment links, payment "
         "verification and subscription cancel (CLOUDPAYMENTS_API_TOKEN). Empty = card payments off.",
         "cloudpayments_api_token"),
)
_SPEC_BY_ID = {spec.credential_id: spec for spec in SPECS}


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


@lru_cache
def _fernet(raw: str | None) -> MultiFernet | None:
    keys = [key.strip() for key in (raw or "").split(",") if key.strip()]
    try:
        return MultiFernet([Fernet(key.encode("ascii")) for key in keys]) if keys else None
    except ValueError:
        return None


def encryption_configured() -> bool:
    return _fernet(settings.credentials_encryption_key) is not None


def _decrypt(token: str) -> str:
    fernet = _fernet(settings.credentials_encryption_key)
    if fernet is None:
        raise CredentialUnavailable("CREDENTIALS_ENCRYPTION_KEY is not configured")
    try:
        return fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise CredentialUnavailable("stored credential cannot be decrypted") from exc


def _env(spec: Spec) -> str:
    return getattr(settings, spec.env_field) or ""


async def resolve(db: AsyncSession, credential_id: str) -> str:
    """Effective value; "" = not configured or disabled."""
    spec = _SPEC_BY_ID[credential_id]
    row = await db.get(CrmCredential, credential_id)
    return _decrypt(row.value_enc) if row is not None else _env(spec)


def _item(spec: Spec, row: CrmCredential | None) -> dict:
    if row is not None:
        source, stamp, updated_at = "overlay", row.fingerprint or None, row.updated_at
    else:
        value = _env(spec)
        source, stamp, updated_at = ("env" if value else "unset"), None, None
        if value:
            stamp = fingerprint(value)
    return {
        "credential_id": spec.credential_id,
        "label": spec.label,
        "group": spec.group,
        "description": spec.description,
        "constraints": {"max_length": MAX_LENGTH},
        "configured": stamp is not None,
        "source": source,
        "fingerprint": stamp,
        "updated_at": aware(updated_at),
    }


async def describe(db: AsyncSession) -> list[dict]:
    rows = {row.credential_id: row for row in (await db.execute(select(CrmCredential))).scalars()}
    return [_item(spec, rows.get(spec.credential_id)) for spec in SPECS]


async def update(db: AsyncSession, credential_id: str, value: str | None) -> dict:
    """String -> encrypted overlay ("" disables); None -> back to .env."""
    spec = _SPEC_BY_ID.get(credential_id)
    if spec is None:
        raise CrmBadRequest("Unknown credential")
    if value is not None:
        # rejections never quote the value
        if len(value) > MAX_LENGTH:
            raise CrmBadRequest(f"Value is longer than {MAX_LENGTH} characters")
        if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value):
            raise CrmBadRequest("Value contains whitespace or control characters")
    row = await db.get(CrmCredential, credential_id)
    if value is None:
        changed = row is not None
        if changed:
            await db.delete(row)
            row = None
    else:
        fernet = _fernet(settings.credentials_encryption_key)
        if fernet is None:
            raise CredentialUnavailable("Credential storage is not configured")
        stamp = fingerprint(value) if value else ""
        changed = row is None or row.fingerprint != stamp
        if changed:
            if row is None:
                row = CrmCredential(credential_id=credential_id)
                db.add(row)
            row.value_enc = fernet.encrypt(value.encode("utf-8")).decode("ascii")
            row.fingerprint = stamp
            row.updated_at = utcnow()
    if changed:
        await db.commit()
    return {**_item(spec, row), "changed": changed, "effective_after_seconds": 0}
