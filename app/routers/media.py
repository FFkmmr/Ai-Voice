"""Voice Changer + Dubbing: two-step upload (presigned PUT) -> start job.
Also the internal signed-URL file endpoints backing the local storage."""

import math

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse

from app.config import settings
from app.deps import DB, CurrentUser
from app.errors import ApiError, not_found
from app.models import Asset, Project
from app.presenters import job_out
from app.schemas import (
    DubbingStartRequest,
    GenerateAcceptedResponse,
    UploadRequest,
    UploadResponse,
    VoiceChangerConvertRequest,
)
from app.routers._common import check_jobs_rate_limit, get_voice_checked, plan_limit
from app.security import verify_file_url
from app.services import audio, credits, crm_runtime, storage
from app.services import jobs as jobs_service
from app.services.lang import normalize_language

router = APIRouter(tags=["Voice Changer", "Dubbing"])


def _validate_upload(body: UploadRequest, allow_video: bool, max_bytes: int) -> None:
    allowed = set(storage.AUDIO_MIMES) | (set(storage.VIDEO_MIMES) if allow_video else set())
    if body.mime_type not in allowed:
        raise ApiError(
            400, "UNSUPPORTED_FORMAT", "Unsupported file format",
            {"mime_type": body.mime_type},
        )
    if body.size_bytes > max_bytes:
        raise ApiError(
            400, "FILE_TOO_LARGE", "File is too large",
            {"max_bytes": max_bytes, "actual_bytes": body.size_bytes},
        )


async def _make_upload(db, user, body: UploadRequest, allow_video: bool, max_bytes: int) -> UploadResponse:
    _validate_upload(body, allow_video, max_bytes)
    kind = "source_video" if body.mime_type in storage.VIDEO_MIMES else "source_audio"
    asset = storage.make_upload_asset(user.id, body.mime_type, kind)
    db.add(asset)
    await db.commit()
    url, expires = storage.upload_url(asset.id)
    return UploadResponse(asset_id=asset.id, upload_url=url, expires_at=expires)


async def _require_uploaded_source(db, user, asset_id: str, max_duration: int) -> Asset:
    asset = await db.get(Asset, asset_id)
    if asset is None or asset.user_id != user.id:
        raise not_found("File")
    if asset.status != "ready" or not storage.exists(asset.storage_path):
        raise ApiError(400, "UPLOAD_NOT_COMPLETED", "File has not been uploaded to upload_url yet")
    if asset.duration is None:
        asset.duration = audio.probe_duration(storage.abs_path(asset.storage_path), asset.size_bytes)
    if asset.duration > max_duration:
        raise ApiError(
            400, "DURATION_LIMIT_EXCEEDED", "File is too long for your plan",
            {"limit_sec": max_duration, "actual_sec": math.ceil(asset.duration)},
        )
    return asset


# ---------- Voice Changer ----------

@router.post("/voice-changer/upload", response_model=UploadResponse, status_code=201, tags=["Voice Changer"])
async def voice_changer_upload(body: UploadRequest, db: DB, user: CurrentUser):
    return await _make_upload(db, user, body, allow_video=False, max_bytes=settings.voice_changer_max_bytes)


@router.post("/voice-changer/convert", response_model=GenerateAcceptedResponse, status_code=202, tags=["Voice Changer"])
async def voice_changer_convert(body: VoiceChangerConvertRequest, db: DB, user: CurrentUser):
    voice = await get_voice_checked(db, user, body.voice_id, feature="voice_changer")
    await check_jobs_rate_limit(db, user)
    cfg = await crm_runtime.effective_settings(db)
    max_duration = await plan_limit(db, user, cfg.voice_changer_max_duration)
    asset = await _require_uploaded_source(db, user, body.asset_id, max_duration)

    project = Project(
        user_id=user.id, type="voice_changer",
        title=body.title or "Voice change", source_asset_id=asset.id,
    )
    db.add(project)
    await db.flush()
    asset.project_id = project.id

    rate = await crm_runtime.tariff(db, "voice_change")
    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="voice_change",
        params={
            "voice_id": voice.id, "source_duration": asset.duration, "source_asset_id": asset.id,
            "credit_rate": rate,
        },
        cost_estimate=credits.estimate_duration_cost(asset.duration, rate),
        description=f"Voice change: {project.title}",
        project_id=project.id,
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return GenerateAcceptedResponse(
        job=await job_out(db, job), credits_held=job.credits_held, project_id=project.id
    )


# ---------- Dubbing ----------

@router.post("/dubbing/upload", response_model=UploadResponse, status_code=201, tags=["Dubbing"])
async def dubbing_upload(body: UploadRequest, db: DB, user: CurrentUser):
    return await _make_upload(db, user, body, allow_video=True, max_bytes=settings.dubbing_max_bytes)


@router.post("/dubbing/start", response_model=GenerateAcceptedResponse, status_code=202, tags=["Dubbing"])
async def dubbing_start(body: DubbingStartRequest, db: DB, user: CurrentUser):
    # providers require ISO 639-1; the client may send a name ("English") or code
    target_language = normalize_language(body.target_language)
    if target_language is None:
        raise ApiError(
            400, "LANGUAGE_NOT_SUPPORTED", "Target language is not supported",
            {"value": body.target_language},
        )
    source_language = normalize_language(body.source_language)  # optional, None = auto-detect

    if body.voice_id:
        await get_voice_checked(db, user, body.voice_id, feature="dubbing")
    await check_jobs_rate_limit(db, user)
    cfg = await crm_runtime.effective_settings(db)
    max_duration = await plan_limit(db, user, cfg.dubbing_max_duration)
    asset = await _require_uploaded_source(db, user, body.asset_id, max_duration)

    project = Project(
        user_id=user.id, type="dubbing",
        title=body.title or f"Dubbing {target_language.upper()}",
        source_language=source_language,
        target_language=target_language,
        source_asset_id=asset.id,
    )
    db.add(project)
    await db.flush()
    asset.project_id = project.id

    rate = await crm_runtime.tariff(db, "dubbing")
    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="dubbing",
        params={
            "voice_id": body.voice_id,
            "source_duration": asset.duration,
            "source_asset_id": asset.id,
            "source_language": source_language,
            "target_language": target_language,
            "credit_rate": rate,
        },
        cost_estimate=credits.estimate_duration_cost(asset.duration, rate),
        description=f"Dubbing: {project.title}",
        project_id=project.id,
        estimated_duration_sec=max(30, int(asset.duration)),
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return GenerateAcceptedResponse(
        job=await job_out(db, job), credits_held=job.credits_held, project_id=project.id
    )


# ---------- signed file endpoints (local storage backend) ----------

@router.put("/uploads/{asset_id}", status_code=204, include_in_schema=False)
async def upload_file(asset_id: str, request: Request, db: DB,
                      exp: int = Query(...), sig: str = Query(...)):
    """Presigned PUT target. Auth = URL signature (mirrors S3 presigned upload)."""
    if not verify_file_url(asset_id, "upload", exp, sig):
        raise ApiError(401, "INVALID_SIGNATURE", "Upload link is invalid or expired")
    asset = await db.get(Asset, asset_id)
    if asset is None or asset.status != "awaiting_upload":
        raise not_found("Upload")
    data = await request.body()
    if not data:
        raise ApiError(400, "VALIDATION_ERROR", "Empty request body")
    size = storage.save_bytes(asset.storage_path, data)
    asset.size_bytes = size
    asset.status = "ready"
    asset.duration = audio.probe_duration(storage.abs_path(asset.storage_path), size)
    await db.commit()
    return None


@router.get("/files/{asset_id}", include_in_schema=False)
async def download_file(asset_id: str, db: DB, exp: int = Query(...), sig: str = Query(...)):
    """Signed GET target. Auth = URL signature (mirrors S3 signed download)."""
    if not verify_file_url(asset_id, "download", exp, sig):
        raise ApiError(401, "INVALID_SIGNATURE", "Download link is invalid or expired")
    asset = await db.get(Asset, asset_id)
    if asset is None or not storage.exists(asset.storage_path):
        raise not_found("File")
    return FileResponse(storage.abs_path(asset.storage_path), media_type=asset.mime_type)
