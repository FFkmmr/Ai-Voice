"""ORM -> API response mapping shared by routers."""

import base64

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Asset, BlockVariant, Project, ProjectBlock, RenderJob
from app.schemas import (
    AssetOutputResponse,
    BlockResponse,
    JobAcceptedResponse,
    JobErrorResponse,
    JobResponse,
    Pauses,
    ProjectResponse,
    ProjectSummaryResponse,
    VariantResponse,
)
from app.services import storage


def asset_out(asset: Asset) -> AssetOutputResponse:
    url, expires = storage.download_url(asset)
    return AssetOutputResponse(
        id=asset.id,
        kind=asset.kind,
        mime_type=asset.mime_type,
        duration=asset.duration,
        size_bytes=asset.size_bytes,
        download_url=url,
        download_url_expires_at=expires,
    )


async def job_out(db: AsyncSession, job: RenderJob) -> JobResponse:
    output = None
    if job.status == "completed" and job.output_asset_id:
        asset = await db.get(Asset, job.output_asset_id)
        if asset is not None:
            output = asset_out(asset)
    error = None
    if job.error_code:
        error = JobErrorResponse(code=job.error_code, message=job.error_message or "")
    return JobResponse(
        id=job.id,
        job_type=job.job_type,
        status=job.status,
        progress=job.progress,
        project_id=job.project_id,
        block_id=job.block_id,
        variant_id=job.variant_id,
        poll_interval_sec=job.poll_interval_sec,
        estimated_duration_sec=job.estimated_duration_sec,
        credits_charged=job.credits_charged,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        error=error,
        output_asset=output,
    )


async def job_accepted(db: AsyncSession, job: RenderJob) -> JobAcceptedResponse:
    return JobAcceptedResponse(job=await job_out(db, job), credits_held=job.credits_held)


def variant_out(variant: BlockVariant) -> VariantResponse:
    return VariantResponse(
        id=variant.id,
        status=variant.status,
        output_asset_id=variant.output_asset_id,
        duration=variant.duration,
        settings=variant.settings_json or {},
        created_at=variant.created_at,
    )


def block_is_stale(block: ProjectBlock, active_variant: BlockVariant | None) -> bool:
    if active_variant is None:
        return False
    return block.audio_settings_updated_at > active_variant.created_at


def block_out(block: ProjectBlock, variants: list[BlockVariant]) -> BlockResponse:
    active = next((v for v in variants if v.id == block.active_variant_id), None)
    return BlockResponse(
        id=block.id,
        order_index=block.order_index,
        text=block.text,
        voice_id=block.voice_id,
        style_id=block.style_id,
        speed=block.speed,
        pitch=block.pitch,
        pauses=Pauses(**(block.pauses_json or {})),
        is_stale=block_is_stale(block, active),
        active_variant_id=block.active_variant_id,
        variants=[variant_out(v) for v in variants],
    )


async def project_duration(db: AsyncSession, project: Project) -> float | None:
    if not project.output_asset_id:
        return None
    asset = await db.get(Asset, project.output_asset_id)
    return asset.duration if asset else None


async def project_summary_out(db: AsyncSession, project: Project) -> ProjectSummaryResponse:
    return ProjectSummaryResponse(
        id=project.id,
        type=project.type,
        title=project.title,
        status=project.status,
        is_favorite=project.is_favorite,
        duration=await project_duration(db, project),
        output_asset_id=project.output_asset_id,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


async def load_blocks(db: AsyncSession, project_id: str) -> list[tuple[ProjectBlock, list[BlockVariant]]]:
    blocks = list(
        (
            await db.execute(
                select(ProjectBlock)
                .where(ProjectBlock.project_id == project_id)
                .order_by(ProjectBlock.order_index)
            )
        ).scalars()
    )
    result = []
    for block in blocks:
        variants = list(
            (
                await db.execute(
                    select(BlockVariant)
                    .where(BlockVariant.block_id == block.id)
                    .order_by(BlockVariant.created_at.desc())
                )
            ).scalars()
        )
        result.append((block, variants))
    return result


async def project_out(db: AsyncSession, project: Project) -> ProjectResponse:
    summary = await project_summary_out(db, project)
    blocks = []
    if project.type == "tts":
        blocks = [block_out(b, v) for b, v in await load_blocks(db, project.id)]
    return ProjectResponse(
        **summary.model_dump(),
        source_language=project.source_language,
        target_language=project.target_language,
        source_asset_id=project.source_asset_id,
        blocks=blocks,
    )


# --- cursor pagination (offset encoded; enough for v1) ---

def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        return max(0, int(base64.urlsafe_b64decode(cursor.encode()).decode()))
    except Exception:
        return 0
