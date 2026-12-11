"""Async job processing.

Queue backend:
  - REDIS_URL not set → asyncio.Queue (dev / single-process).
  - REDIS_URL set     → Redis list (`LPUSH` / blocking `BRPOP`); survives
                        restarts, supports multiple worker processes.

One pipeline for all job types:

  validate limits -> hold credits -> RenderJob(queued) -> 202
  worker: provider call -> file to storage -> Asset -> debit actual ->
          attach to project/block/variant
  on error: failed + readable error, hold refunded
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import SessionMaker
from app.models import (
    Asset,
    BlockVariant,
    Project,
    ProjectBlock,
    RenderJob,
    Voice,
    new_uuid,
)
from app.services import audio, credits, crm_runtime, pronunciation, provider_costs, storage
from app.services.provider import (
    AudioSource,
    ProviderBadRequest,
    ProviderError,
    ProviderResult,
    get_provider,
)

log = logging.getLogger("aivoice.jobs")

_REDIS_QUEUE_KEY = "aivoice:job_queue"

_queue: asyncio.Queue[str] = asyncio.Queue()
_workers: list[asyncio.Task] = []

JOB_TIMEOUT_SEC = {"dubbing": 3600}
DEFAULT_JOB_TIMEOUT_SEC = 300


def _use_redis() -> bool:
    return bool(settings.redis_url)


_BRPOP_TIMEOUT = 5
_SOCKET_TIMEOUT = _BRPOP_TIMEOUT + 5  # must exceed brpop timeout

_redis_sync_client = None


def _get_redis_sync():
    """Sync Redis client reused across calls; socket_timeout exceeds brpop timeout."""
    global _redis_sync_client
    if _redis_sync_client is None:
        import redis as redis_lib
        _redis_sync_client = redis_lib.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=_SOCKET_TIMEOUT,
            socket_connect_timeout=10,
        )
    return _redis_sync_client


def enqueue(job_id: str) -> None:
    if _use_redis():
        import redis as redis_lib
        r = redis_lib.from_url(settings.redis_url, decode_responses=True)
        r.lpush(_REDIS_QUEUE_KEY, job_id)
    else:
        _queue.put_nowait(job_id)


async def _redis_dequeue() -> str:
    """Blocking pop from Redis list, returns job_id. Runs in a thread pool."""
    loop = asyncio.get_running_loop()
    while True:
        result = await loop.run_in_executor(
            None, lambda: _get_redis_sync().brpop(_REDIS_QUEUE_KEY, timeout=_BRPOP_TIMEOUT)
        )
        if result is not None:
            _, job_id = result
            return job_id


async def start_workers() -> None:
    for i in range(settings.worker_concurrency):
        _workers.append(asyncio.create_task(_worker_loop(i)))


async def stop_workers() -> None:
    for t in _workers:
        t.cancel()
    _workers.clear()


async def _worker_loop(idx: int) -> None:
    while True:
        if _use_redis():
            try:
                job_id = await _redis_dequeue()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("worker %s: Redis dequeue error, retrying in 2s", idx)
                global _redis_sync_client
                _redis_sync_client = None  # force reconnect on next attempt
                await asyncio.sleep(2)
                continue
        else:
            job_id = await _queue.get()
        try:
            async with SessionMaker() as db:
                job = await db.get(RenderJob, job_id)
                if job is None or job.status != "queued":
                    continue
                job.status = "processing"
                job.started_at = datetime.now(timezone.utc).replace(tzinfo=None)
                await db.commit()

                timeout = JOB_TIMEOUT_SEC.get(job.job_type, DEFAULT_JOB_TIMEOUT_SEC)
                try:
                    await asyncio.wait_for(_process(db, job), timeout=timeout)
                    await _finish_ok(db, job)
                except asyncio.TimeoutError:
                    await _finish_fail(db, job, "PROVIDER_TIMEOUT",
                                       "Generation timed out. Credits were refunded.")
                except JobFailure as exc:
                    await _finish_fail(db, job, exc.code, exc.message)
                except ProviderBadRequest:
                    log.exception("job %s rejected by provider", job_id)
                    await _finish_fail(db, job, "PROVIDER_REJECTED",
                                       "The generation request was rejected. Credits were refunded.")
                except ProviderError:
                    log.exception("job %s provider error", job_id)
                    await _finish_fail(db, job, "PROVIDER_FAILED",
                                       "The generation service is temporarily unavailable. Credits were refunded.")
                except Exception:
                    log.exception("job %s failed", job_id)
                    await _finish_fail(db, job, "PROVIDER_FAILED",
                                       "Generation failed. Credits were refunded.")
                await db.commit()
        except Exception:
            log.exception("worker %s crashed on job %s", idx, job_id)
        finally:
            if not _use_redis():
                _queue.task_done()


class JobFailure(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message


# ---------- processing per job type ----------

async def _process(db: AsyncSession, job: RenderJob) -> None:
    handlers = {
        "tts": _process_tts_like,
        "tts_preview": _process_tts_like,
        "block_render": _process_tts_like,
        "pronunciation_preview": _process_tts_like,
        "voice_change": _process_voice_change,
        "dubbing": _process_dubbing,
        "project_render": _process_project_render,
        "export": _process_export,
    }
    provider_costs.usage_scope.set(
        provider_costs.Scope(job.job_type, user_id=job.user_id, render_job_id=job.id)
    )
    await handlers[job.job_type](db, job)


async def _save_output_asset(
    db: AsyncSession, job: RenderJob, data: bytes, duration: float,
    kind: str = "output_audio", mime_type: str = "audio/wav", ext: str = ".wav",
) -> Asset:
    asset_id = new_uuid()
    path = storage.allocate_path(asset_id, ext)
    size = storage.save_bytes(path, data)
    if duration <= 0:  # provider did not report duration — probe the saved file
        duration = audio.probe_duration(storage.abs_path(path), size)
    expires = None
    if kind == "preview":
        expires = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=24)
    asset = Asset(
        id=asset_id, user_id=job.user_id, project_id=job.project_id,
        kind=kind, mime_type=mime_type, storage_path=path,
        duration=duration, size_bytes=size, status="ready", expires_at=expires,
    )
    db.add(asset)
    job.output_asset_id = asset_id
    return asset


def _save_result(db: AsyncSession, job: RenderJob, result: ProviderResult, kind: str = "output_audio"):
    if kind == "output_audio" and result.mime_type.startswith("video/"):
        kind = "output_video"  # dubbing of a video returns a dubbed video
    return _save_output_asset(
        db, job, result.audio_bytes, result.duration_sec,
        kind=kind, mime_type=result.mime_type, ext=result.ext,
    )


async def _source_audio(db: AsyncSession, job: RenderJob) -> AudioSource:
    """Source audio for voice change / dubbing, with a signed URL for providers
    that can fetch it directly."""
    asset_id = job.params_json.get("source_asset_id")
    asset = await db.get(Asset, asset_id) if asset_id else None
    if asset is None or not storage.exists(asset.storage_path):
        raise JobFailure("ASSET_MISSING", "Source file not found, please upload again")
    url, _ = storage.download_url(asset)
    return AudioSource(
        data=storage.read_bytes(asset.storage_path),
        mime_type=asset.mime_type,
        public_url=url,
    )


async def _voice_for(db: AsyncSession, voice_id: str) -> Voice:
    voice = await db.get(Voice, voice_id)
    if voice is None:
        raise JobFailure("VOICE_NOT_FOUND", "The selected voice is unavailable")
    return voice


async def _process_tts_like(db: AsyncSession, job: RenderJob) -> None:
    """tts / tts_preview / block_render / pronunciation_preview: text -> audio."""
    p = job.params_json
    voice = await _voice_for(db, p["voice_id"])

    text = p["text"]
    if job.job_type != "pronunciation_preview":
        text = await pronunciation.apply_for_generation(
            db, job.user_id, job.project_id, text, voice.language
        )
    else:
        # the rule under preview is passed inline, not stored
        text = pronunciation._apply_one(text, p["term"], p["pronunciation"])

    result = await (await get_provider()).tts(
        text, voice.provider_voice_id,
        speed=p.get("speed", 1.0), pitch=p.get("pitch", 0),
        style=p.get("style_id"), language=p.get("language"),
    )
    job.provider_job_id = result.provider_job_id
    job.progress = 100

    kind = "preview" if job.job_type in ("tts_preview", "pronunciation_preview") else "output_audio"
    asset = await _save_result(db, job, result, kind=kind)

    if job.variant_id:
        variant = await db.get(BlockVariant, job.variant_id)
        if variant is not None:
            variant.status = "ready"
            variant.provider_job_id = result.provider_job_id
            variant.output_asset_id = asset.id
            variant.duration = asset.duration
            if job.params_json.get("auto_activate") and job.block_id:
                block = await db.get(ProjectBlock, job.block_id)
                if block is not None:
                    block.active_variant_id = variant.id


async def _process_voice_change(db: AsyncSession, job: RenderJob) -> None:
    p = job.params_json
    voice = await _voice_for(db, p["voice_id"])
    vc_id = voice.vc_voice_id or voice.provider_voice_id  # fallback for MockProvider / missing mapping
    source = await _source_audio(db, job)
    result = await (await get_provider()).convert_voice(source, p["source_duration"], vc_id)
    job.provider_job_id = result.provider_job_id
    job.progress = 100
    asset = await _save_result(db, job, result)
    await _attach_project_output(db, job, asset)


async def _process_dubbing(db: AsyncSession, job: RenderJob) -> None:
    p = job.params_json
    provider_voice = None
    if p.get("voice_id"):
        provider_voice = (await _voice_for(db, p["voice_id"])).provider_voice_id
    source = await _source_audio(db, job)
    result = await (await get_provider()).dub(
        source, p["source_duration"], p["target_language"], provider_voice,
        source_language=p.get("source_language"),
    )
    job.provider_job_id = result.provider_job_id
    job.progress = 100
    asset = await _save_result(db, job, result)
    await _attach_project_output(db, job, asset)


async def _process_project_render(db: AsyncSession, job: RenderJob) -> None:
    """Concatenate active-variant audio of all blocks (order_index) with pauses.
    Local stitching, no provider, no credits.
    force=True skips stale blocks (uses their existing audio as-is)."""
    force = job.params_json.get("force", False)
    blocks = list(
        (
            await db.execute(
                select(ProjectBlock)
                .where(ProjectBlock.project_id == job.project_id)
                .order_by(ProjectBlock.order_index)
            )
        ).scalars()
    )
    parts: list[tuple[bytes, float, float]] = []
    for block in blocks:
        if not block.active_variant_id:
            raise JobFailure("PROJECT_NOT_RENDERABLE", "Not all blocks have been generated")
        variant = await db.get(BlockVariant, block.active_variant_id)
        if variant is None or not variant.output_asset_id:
            if force:
                continue
            raise JobFailure("PROJECT_NOT_RENDERABLE", "Not all blocks have been generated")
        asset = await db.get(Asset, variant.output_asset_id)
        if asset is None or not storage.exists(asset.storage_path):
            if force:
                continue
            raise JobFailure("ASSET_MISSING", "Block audio not found, please re-render the block")
        pauses = block.pauses_json or {}
        parts.append(
            (
                storage.read_bytes(asset.storage_path),
                pauses.get("before_ms", 0) / 1000,
                pauses.get("after_ms", 0) / 1000,
            )
        )
    if not parts:
        raise JobFailure("PROJECT_NOT_RENDERABLE", "The project has no blocks")
    combined, mime, ext, duration = audio.concat_audio(parts)
    asset = await _save_output_asset(db, job, combined, duration, mime_type=mime, ext=ext)
    await _attach_project_output(db, job, asset)


async def _process_export(db: AsyncSession, job: RenderJob) -> None:
    p = job.params_json
    src_asset = await db.get(Asset, p["asset_id"])
    if src_asset is None:
        raise JobFailure("ASSET_MISSING", "Source file not found")
    target_format = p["format"]
    export_id = new_uuid()
    dst_rel = storage.allocate_path(export_id, f".{target_format}")
    ok = audio.transcode(storage.abs_path(src_asset.storage_path), storage.abs_path(dst_rel))
    if not ok:
        raise JobFailure(
            "FORMAT_NOT_AVAILABLE",
            "Conversion to this format is currently unavailable, download the original format",
        )
    mime = {"mp3": "audio/mpeg", "wav": "audio/wav", "mp4": "video/mp4"}[target_format]
    asset = Asset(
        id=export_id, user_id=job.user_id, project_id=src_asset.project_id,
        kind="export", mime_type=mime, storage_path=dst_rel,
        duration=src_asset.duration, size_bytes=storage.file_size(dst_rel), status="ready",
    )
    db.add(asset)
    job.output_asset_id = export_id
    job.progress = 100


async def _attach_project_output(db: AsyncSession, job: RenderJob, asset: Asset) -> None:
    if job.project_id:
        project = await db.get(Project, job.project_id)
        if project is not None:
            project.output_asset_id = asset.id


# ---------- finishing ----------

async def _finish_ok(db: AsyncSession, job: RenderJob) -> None:
    job.status = "completed"
    job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    job.progress = 100
    actual = 0
    if job.credits_held > 0:
        asset = await db.get(Asset, job.output_asset_id) if job.output_asset_id else None
        duration = asset.duration if asset and asset.duration else 0
        rate = job.params_json.get("credit_rate")
        if rate is None:  # job created before tariffs were stored with the job
            tariff_id = crm_runtime.JOB_TARIFF.get(job.job_type)
            rate = await crm_runtime.tariff(db, tariff_id) if tariff_id else 1
        actual = min(
            credits.estimate_duration_cost(duration, rate) if duration else job.credits_held,
            job.credits_held,  # never charge above the reserved estimate
        )
        await credits.settle_success(db, job.id, actual)
    job.credits_charged = actual
    await _refresh_project_status(db, job)


async def _finish_fail(db: AsyncSession, job: RenderJob, code: str, message: str) -> None:
    job.status = "failed"
    job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    job.error_code = code
    job.error_message = message
    job.credits_charged = 0
    if job.credits_held > 0:
        await credits.settle_failure(db, job.id)
    if job.variant_id:
        variant = await db.get(BlockVariant, job.variant_id)
        if variant is not None:
            variant.status = "failed"
    await _refresh_project_status(db, job)


async def _refresh_project_status(db: AsyncSession, job: RenderJob) -> None:
    if not job.project_id:
        return
    project = await db.get(Project, job.project_id)
    if project is None:
        return
    active = (
        await db.execute(
            select(RenderJob.id).where(
                RenderJob.project_id == project.id,
                RenderJob.status.in_(("queued", "processing")),
            ).limit(1)
        )
    ).scalar_one_or_none()
    if active:
        project.status = "processing"
    elif job.status == "failed" and not project.output_asset_id:
        project.status = "failed"
    elif project.output_asset_id or project.type == "tts":
        project.status = "ready"


# ---------- creation helper (used by routers) ----------

async def create_job(
    db: AsyncSession,
    *,
    user_id: str,
    job_type: str,
    params: dict,
    cost_estimate: int = 0,
    description: str = "",
    project_id: str | None = None,
    block_id: str | None = None,
    variant_id: str | None = None,
    estimated_duration_sec: int | None = None,
) -> RenderJob:
    """Creates the job + credit hold. Caller commits, then calls enqueue(job.id)."""
    job = RenderJob(
        user_id=user_id,
        project_id=project_id,
        block_id=block_id,
        variant_id=variant_id,
        job_type=job_type,
        params_json=params,
        credits_held=cost_estimate,
        estimated_duration_sec=estimated_duration_sec,
    )
    db.add(job)
    await db.flush()
    if cost_estimate > 0:
        await credits.require_and_hold(db, user_id, cost_estimate, job.id, description)
    if project_id:
        project = await db.get(Project, project_id)
        if project is not None:
            project.status = "processing"
    return job
