from datetime import datetime, timezone

from fastapi import APIRouter
from sqlalchemy import select

from app.config import settings
from app.deps import DB, CurrentUser, get_owned_project
from app.errors import ApiError, not_found
from app.models import BlockVariant, ProjectBlock, RenderJob
from app.presenters import block_out, job_accepted, project_out
from app.schemas import (
    BlockCreateRequest,
    BlockPatchRequest,
    BlockResponse,
    BlocksReorderRequest,
    JobAcceptedResponse,
    ProjectResponse,
    SelectVariantRequest,
    VariantCreateRequest,
)
from app.routers._common import check_jobs_rate_limit, get_voice_checked
from app.services import credits, crm_runtime
from app.services import jobs as jobs_service

router = APIRouter(tags=["Blocks"])

AUDIO_FIELDS = ("text", "voice_id", "style_id", "speed", "pitch", "pauses")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _get_owned_block(db, user_id: str, block_id: str) -> ProjectBlock:
    block = await db.get(ProjectBlock, block_id)
    if block is None:
        raise not_found("Block")
    await get_owned_project(db, user_id, block.project_id)  # 404 if foreign
    return block


async def _block_variants(db, block_id: str) -> list[BlockVariant]:
    return list(
        (
            await db.execute(
                select(BlockVariant)
                .where(BlockVariant.block_id == block_id)
                .order_by(BlockVariant.created_at.desc())
            )
        ).scalars()
    )


async def _validate_text(db, text: str) -> None:
    block_text_max = (await crm_runtime.effective_settings(db)).block_text_max
    if len(text) > block_text_max:
        raise ApiError(
            400, "TEXT_TOO_LONG", f"Maximum {block_text_max} characters per block",
            {"max": block_text_max, "actual": len(text)},
        )


@router.post("/projects/{project_id}/blocks", response_model=BlockResponse, status_code=201)
async def create_block(project_id: str, body: BlockCreateRequest, db: DB, user: CurrentUser):
    project = await get_owned_project(db, user.id, project_id)
    if project.type != "tts":
        raise ApiError(400, "VALIDATION_ERROR", "Blocks are available only in TTS projects")
    await _validate_text(db, body.text)

    blocks = list(
        (
            await db.execute(
                select(ProjectBlock)
                .where(ProjectBlock.project_id == project.id)
                .order_by(ProjectBlock.order_index)
            )
        ).scalars()
    )
    blocks_max = (await crm_runtime.effective_settings(db)).blocks_per_project_max
    if len(blocks) >= blocks_max:
        raise ApiError(
            400, "BLOCK_LIMIT_EXCEEDED",
            f"Maximum {blocks_max} blocks per project",
        )

    # insertion position + settings inheritance from the previous block
    insert_at = len(blocks)
    prev = blocks[-1] if blocks else None
    if body.after_block_id is not None:
        idx = next((i for i, b in enumerate(blocks) if b.id == body.after_block_id), None)
        if idx is None:
            raise ApiError(400, "VALIDATION_ERROR", "after_block_id does not belong to this project")
        insert_at, prev = idx + 1, blocks[idx]

    voice_id = body.voice_id or (prev.voice_id if prev else None)
    if voice_id is None:
        raise ApiError(400, "VALIDATION_ERROR", "voice_id is required for the first block")
    await get_voice_checked(db, user, voice_id, feature="tts", style_id=body.style_id)

    block = ProjectBlock(
        project_id=project.id,
        order_index=insert_at,
        text=body.text,
        voice_id=voice_id,
        style_id=body.style_id if body.style_id is not None else (prev.style_id if prev else None),
        speed=body.speed if body.speed is not None else (prev.speed if prev else 1.0),
        pitch=body.pitch if body.pitch is not None else (prev.pitch if prev else 0),
        pauses_json=body.pauses.model_dump() if body.pauses else (dict(prev.pauses_json) if prev else {}),
    )
    for b in blocks[insert_at:]:
        b.order_index += 1
    db.add(block)
    await db.commit()
    return block_out(block, [])


@router.post("/projects/{project_id}/blocks/reorder", response_model=ProjectResponse)
async def reorder_blocks(project_id: str, body: BlocksReorderRequest, db: DB, user: CurrentUser):
    project = await get_owned_project(db, user.id, project_id)
    blocks = {
        b.id: b
        for b in (
            await db.execute(select(ProjectBlock).where(ProjectBlock.project_id == project.id))
        ).scalars()
    }
    if set(body.block_ids) != set(blocks.keys()) or len(body.block_ids) != len(blocks):
        raise ApiError(400, "VALIDATION_ERROR", "The full list of project blocks in the new order is required")
    for i, block_id in enumerate(body.block_ids):
        blocks[block_id].order_index = i
    await db.commit()
    return await project_out(db, project)


@router.patch("/blocks/{block_id}", response_model=BlockResponse)
async def patch_block(block_id: str, body: BlockPatchRequest, db: DB, user: CurrentUser):
    block = await _get_owned_block(db, user.id, block_id)
    data = body.model_dump(exclude_unset=True)
    if "text" in data and data["text"] is not None:
        await _validate_text(db, data["text"])
    if "voice_id" in data and data["voice_id"] is not None:
        await get_voice_checked(db, user, data["voice_id"], feature="tts")
    if data.get("style_id") is not None:
        # the style must fit the voice the block ends up with, old or new
        await get_voice_checked(
            db, user, data.get("voice_id") or block.voice_id, feature="tts",
            style_id=data["style_id"],
        )

    audio_changed = False
    for field, value in data.items():
        if field == "pauses":
            block.pauses_json = body.pauses.model_dump() if body.pauses else {}
        else:
            setattr(block, field, value)
        if field in AUDIO_FIELDS:
            audio_changed = True
    if audio_changed:
        block.audio_settings_updated_at = _utcnow()
    await db.commit()
    return block_out(block, await _block_variants(db, block.id))


@router.delete("/blocks/{block_id}", status_code=204)
async def delete_block(block_id: str, db: DB, user: CurrentUser):
    block = await _get_owned_block(db, user.id, block_id)
    for variant in await _block_variants(db, block.id):
        await db.delete(variant)
    siblings = (
        await db.execute(
            select(ProjectBlock).where(
                ProjectBlock.project_id == block.project_id,
                ProjectBlock.order_index > block.order_index,
            )
        )
    ).scalars()
    for s in siblings:
        s.order_index -= 1
    await db.delete(block)
    await db.commit()
    return None


def _variant_settings_snapshot(block: ProjectBlock, overrides: dict | None = None) -> dict:
    snap = {
        "text": block.text,
        "voice_id": block.voice_id,
        "style_id": block.style_id,
        "speed": block.speed,
        "pitch": block.pitch,
        "pauses": block.pauses_json or {},
    }
    if overrides:
        snap.update({k: v for k, v in overrides.items() if v is not None})
    return snap


async def _start_block_render(
    db, user, block: ProjectBlock, settings_snap: dict, auto_activate: bool
) -> JobAcceptedResponse:
    await check_jobs_rate_limit(db, user)
    variant = BlockVariant(block_id=block.id, status="pending", settings_json=settings_snap)
    db.add(variant)
    await db.flush()
    rate = await crm_runtime.tariff(db, "tts")
    cost = credits.estimate_tts_cost(settings_snap["text"], rate)
    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="block_render",
        params={
            "text": settings_snap["text"],
            "voice_id": settings_snap["voice_id"],
            "style_id": settings_snap["style_id"],
            "speed": settings_snap["speed"],
            "pitch": settings_snap["pitch"],
            "auto_activate": auto_activate,
            "credit_rate": rate,
        },
        cost_estimate=cost,
        description="Block generation",
        project_id=block.project_id,
        block_id=block.id,
        variant_id=variant.id,
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return await job_accepted(db, job)


@router.post("/blocks/{block_id}/rerender", response_model=JobAcceptedResponse, status_code=202)
async def rerender_block(block_id: str, db: DB, user: CurrentUser):
    """New variant with the current settings; auto-activated on success."""
    block = await _get_owned_block(db, user.id, block_id)
    active_job = (
        await db.execute(
            select(RenderJob.id).where(
                RenderJob.block_id == block.id,
                RenderJob.status.in_(("queued", "processing")),
            ).limit(1)
        )
    ).scalar_one_or_none()
    if active_job:
        raise ApiError(409, "BLOCK_RENDER_IN_PROGRESS", "Generation is already in progress for this block")
    await get_voice_checked(db, user, block.voice_id, feature="tts")
    return await _start_block_render(db, user, block, _variant_settings_snapshot(block), True)


@router.post("/blocks/{block_id}/variants", response_model=JobAcceptedResponse, status_code=202)
async def create_variant(block_id: str, db: DB, user: CurrentUser, body: VariantCreateRequest | None = None):
    """Alternative take for A/B compare — does not switch the active variant."""
    block = await _get_owned_block(db, user.id, block_id)
    variants = await _block_variants(db, block.id)
    variants_max = (await crm_runtime.effective_settings(db)).variants_per_block_max
    if len(variants) >= variants_max:
        raise ApiError(
            400, "VARIANT_LIMIT_EXCEEDED",
            f"Maximum {variants_max} variants per block — delete one or select a final",
        )
    overrides = body.model_dump(exclude_unset=True) if body else {}
    snap = _variant_settings_snapshot(block, overrides)
    # only an explicitly requested style is validated — a stale one stored on the
    # block still renders (the provider mapping drops an unknown emotion)
    await get_voice_checked(
        db, user, snap["voice_id"], feature="tts", style_id=overrides.get("style_id"),
    )
    return await _start_block_render(db, user, block, snap, False)


@router.post("/blocks/{block_id}/select-variant", response_model=BlockResponse)
async def select_variant(block_id: str, body: SelectVariantRequest, db: DB, user: CurrentUser):
    block = await _get_owned_block(db, user.id, block_id)
    variant = await db.get(BlockVariant, body.variant_id)
    if variant is None or variant.block_id != block.id:
        raise ApiError(400, "VALIDATION_ERROR", "The variant does not belong to this block")
    if variant.status != "ready":
        raise ApiError(400, "VALIDATION_ERROR", "The variant is not ready yet")
    block.active_variant_id = variant.id
    # selected variant defines the current sound -> block is no longer stale
    block.audio_settings_updated_at = variant.created_at
    await db.commit()
    return block_out(block, await _block_variants(db, block.id))
