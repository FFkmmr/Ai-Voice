"""Local filesystem storage with HMAC-signed URLs.

Mirrors the S3 presigned-URL contract from the spec: upload via presigned PUT,
download via signed GET, bucket is private. Swap to a real S3 backend by
replacing this module (the rest of the app only uses these functions).
"""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import settings
from app.models import Asset, new_uuid
from app.security import sign_file_url


def _root() -> Path:
    root = Path(settings.storage_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


def allocate_path(asset_id: str, ext: str) -> str:
    """Relative storage path for a new file."""
    return f"{asset_id[:2]}/{asset_id}{ext}"


def abs_path(storage_path: str) -> Path:
    p = _root() / storage_path
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def save_bytes(storage_path: str, data: bytes) -> int:
    p = abs_path(storage_path)
    p.write_bytes(data)
    return len(data)


def read_bytes(storage_path: str) -> bytes:
    return abs_path(storage_path).read_bytes()


def exists(storage_path: str) -> bool:
    return abs_path(storage_path).is_file()


def file_size(storage_path: str) -> int:
    return abs_path(storage_path).stat().st_size


def delete_file(storage_path: str) -> None:
    try:
        os.remove(abs_path(storage_path))
    except FileNotFoundError:
        pass


def download_url(asset: Asset) -> tuple[str, datetime]:
    """Signed GET URL, TTL 1 hour."""
    sig, exp = sign_file_url(asset.id, "download")
    url = f"{settings.base_url}{settings.api_prefix}/files/{asset.id}?exp={exp}&sig={sig}"
    return url, datetime.fromtimestamp(exp, tz=timezone.utc)


def upload_url(asset_id: str) -> tuple[str, datetime]:
    """Signed PUT URL for direct upload, TTL 1 hour."""
    sig, exp = sign_file_url(asset_id, "upload")
    url = f"{settings.base_url}{settings.api_prefix}/uploads/{asset_id}?exp={exp}&sig={sig}"
    return url, datetime.fromtimestamp(exp, tz=timezone.utc)


EXT_BY_MIME = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}

AUDIO_MIMES = {"audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav", "audio/wave", "audio/mp4", "audio/x-m4a"}
VIDEO_MIMES = {"video/mp4", "video/quicktime"}


def make_upload_asset(user_id: str, mime_type: str, kind: str) -> Asset:
    asset_id = new_uuid()
    ext = EXT_BY_MIME.get(mime_type, "")
    return Asset(
        id=asset_id,
        user_id=user_id,
        kind=kind,
        mime_type=mime_type,
        storage_path=allocate_path(asset_id, ext),
        status="awaiting_upload",
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=24),
    )
