from datetime import datetime, timezone

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.deps import DB, CurrentUser, get_owned_project
from app.errors import ApiError
from app.models import BlockVariant, Project, ProjectBlock, RenderJob
from app.presenters import (
    block_is_stale,
    decode_cursor,
    encode_cursor,
    job_accepted,
    job_out,
    load_blocks,
    project_out,
    project_summary_out,
)
from app.schemas import (
    JobAcceptedResponse,
    JobsListResponse,
    ProjectCreateRequest,
    ProjectPatchRequest,
    ProjectRenderRequest,
    ProjectResponse,
    ProjectsPageResponse,
)
from app.services import jobs as jobs_service
from app.routers._common import check_jobs_rate_limit

router = APIRouter(prefix="/projects", tags=["Projects"])


@router.get("", response_model=ProjectsPageResponse)
async def list_projects(
    db: DB,
    user: CurrentUser,
    type: str | None = Query(default=None, pattern="^(tts|voice_changer|dubbing)$"),
    search: str | None = Query(default=None),
    favorite: bool | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
):
    stmt = (
        select(Project)
        .where(Project.user_id == user.id, Project.deleted_at.is_(None))
        .order_by(Project.updated_at.desc())
    )
    if type:
        stmt = stmt.where(Project.type == type)
    if search:
        stmt = stmt.where(Project.title.ilike(f"%{search}%"))
    if favorite:
        stmt = stmt.where(Project.is_favorite.is_(True))

    offset = decode_cursor(cursor)
    rows = list((await db.execute(stmt.offset(offset).limit(limit + 1))).scalars())
    next_cursor = encode_cursor(offset + limit) if len(rows) > limit else None
    return ProjectsPageResponse(
        projects=[await project_summary_out(db, p) for p in rows[:limit]],
        next_cursor=next_cursor,
    )


@router.post("", response_model=ProjectResponse, status_code=201)
async def create_project(body: ProjectCreateRequest, db: DB, user: CurrentUser):
    project = Project(
        user_id=user.id,
        type=body.type,
        title=body.title or "Untitled",
        source_language=body.source_language,
    )
    db.add(project)
    await db.commit()
    return await project_out(db, project)


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: str, db: DB, user: CurrentUser):
    project = await get_owned_project(db, user.id, project_id)
    return await project_out(db, project)


@router.patch("/{project_id}", response_model=ProjectResponse)
async def patch_project(project_id: str, body: ProjectPatchRequest, db: DB, user: CurrentUser):
    project = await get_owned_project(db, user.id, project_id)
    if body.title is not None:
        project.title = body.title
    if body.is_favorite is not None:
        project.is_favorite = body.is_favorite
    await db.commit()
    return await project_out(db, project)


@router.delete("/{project_id}", status_code=204)
async def delete_project(project_id: str, db: DB, user: CurrentUser):
    """Soft delete; files are wiped by the cleanup task after 7 days."""
    project = await get_owned_project(db, user.id, project_id)
    project.deleted_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    return None


@router.post("/{project_id}/duplicate", response_model=ProjectResponse, status_code=201)
async def duplicate_project(project_id: str, db: DB, user: CurrentUser):
    """Copies blocks and references to ready assets — no regeneration, no credits."""
    src = await get_owned_project(db, user.id, project_id)
    copy = Project(
        user_id=user.id,
        type=src.type,
        title=f"{src.title} Copy",
        status="ready" if src.output_asset_id else "draft",
        source_language=src.source_language,
        target_language=src.target_language,
        source_asset_id=src.source_asset_id,
        output_asset_id=src.output_asset_id,
    )
    db.add(copy)
    await db.flush()

    for block, variants in await load_blocks(db, src.id):
        new_block = ProjectBlock(
            project_id=copy.id,
            order_index=block.order_index,
            text=block.text,
            voice_id=block.voice_id,
            style_id=block.style_id,
            speed=block.speed,
            pitch=block.pitch,
            pauses_json=block.pauses_json,
        )
        db.add(new_block)
        await db.flush()
        for variant in variants:
            if variant.status != "ready":
                continue
            new_variant = BlockVariant(
                block_id=new_block.id,
                status="ready",
                output_asset_id=variant.output_asset_id,
                duration=variant.duration,
                settings_json=variant.settings_json,
            )
            db.add(new_variant)
            await db.flush()
            if variant.id == block.active_variant_id:
                new_block.active_variant_id = new_variant.id
    await db.commit()
    return await project_out(db, copy)


@router.post("/{project_id}/render", response_model=JobAcceptedResponse, status_code=202)
async def render_project(
    project_id: str, db: DB, user: CurrentUser, body: ProjectRenderRequest | None = None
):
    """Assembles the final file from active variants. Local stitching — free."""
    project = await get_owned_project(db, user.id, project_id)
    if project.type != "tts":
        raise ApiError(400, "VALIDATION_ERROR", "Assembly is available only for TTS projects")
    force = body.force if body else False

    blocks = await load_blocks(db, project.id)
    if not blocks:
        raise ApiError(
            409, "PROJECT_NOT_RENDERABLE", "The project has no blocks",
            {"blocks_without_variant": [], "stale_blocks": []},
        )
    without_variant = [b.id for b, v in blocks if not b.active_variant_id]
    stale = [
        b.id
        for b, variants in blocks
        if b.active_variant_id
        and block_is_stale(b, next((x for x in variants if x.id == b.active_variant_id), None))
    ]
    if without_variant or (stale and not force):
        raise ApiError(
            409, "PROJECT_NOT_RENDERABLE",
            "Some blocks are not generated or are stale",
            {"blocks_without_variant": without_variant, "stale_blocks": stale},
        )

    await check_jobs_rate_limit(db, user)
    job = await jobs_service.create_job(
        db, user_id=user.id, job_type="project_render", params={"force": force}, project_id=project.id,
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return await job_accepted(db, job)


@router.get("/{project_id}/jobs", response_model=JobsListResponse)
async def project_jobs(project_id: str, db: DB, user: CurrentUser):
    project = await get_owned_project(db, user.id, project_id)
    rows = list(
        (
            await db.execute(
                select(RenderJob)
                .where(RenderJob.project_id == project.id)
                .order_by(RenderJob.created_at.desc())
            )
        ).scalars()
    )
    return JobsListResponse(jobs=[await job_out(db, j) for j in rows])
