from fastapi import APIRouter, Response
from sqlalchemy import func, select

from app.deps import DB, CurrentUser, get_owned_project
from app.errors import ApiError
from app.models import BlockVariant, Project, ProjectBlock
from app.presenters import job_accepted, job_out
from app.schemas import GenerateAcceptedResponse, JobAcceptedResponse, TTSGenerateRequest, TTSPreviewRequest
from app.routers._common import check_jobs_rate_limit, get_voice_checked, plan_limit
from app.services import credits, crm_runtime, ratelimit
from app.services import jobs as jobs_service

router = APIRouter(prefix="/tts", tags=["TTS"])


@router.post("/generate", response_model=GenerateAcceptedResponse, status_code=202)
async def tts_generate(body: TTSGenerateRequest, db: DB, user: CurrentUser):
    """Quick Create: text -> project with one block -> generation job.
    With project_id the block is appended to an existing project."""
    cfg = await crm_runtime.effective_settings(db)
    if len(body.text) > cfg.block_text_max:
        raise ApiError(
            400, "TEXT_TOO_LONG", f"Maximum {cfg.block_text_max} characters",
            {"max": cfg.block_text_max, "actual": len(body.text)},
        )
    voice = await get_voice_checked(db, user, body.voice_id, feature="tts", style_id=body.style_id)
    await check_jobs_rate_limit(db, user)

    if body.project_id:
        project = await get_owned_project(db, user.id, body.project_id)
        if project.type != "tts":
            raise ApiError(400, "VALIDATION_ERROR", "project_id must reference a TTS project")
        order_index = (
            await db.execute(
                select(func.count(ProjectBlock.id)).where(ProjectBlock.project_id == project.id)
            )
        ).scalar_one()
    else:
        title = body.title or (body.text[:40] + ("…" if len(body.text) > 40 else ""))
        project = Project(
            user_id=user.id, type="tts", title=title,
            source_language=body.language or voice.language,
        )
        db.add(project)
        await db.flush()
        order_index = 0

    block = ProjectBlock(
        project_id=project.id,
        order_index=order_index,
        text=body.text,
        voice_id=body.voice_id,
        style_id=body.style_id,
        speed=body.speed,
        pitch=body.pitch,
        pauses_json={},
    )
    db.add(block)
    await db.flush()
    variant = BlockVariant(
        block_id=block.id,
        status="pending",
        settings_json={
            "text": body.text, "voice_id": body.voice_id, "style_id": body.style_id,
            "speed": body.speed, "pitch": body.pitch, "pauses": {},
        },
    )
    db.add(variant)
    await db.flush()

    rate = await crm_runtime.tariff(db, "tts")
    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="tts",
        params={
            "text": body.text, "voice_id": body.voice_id, "style_id": body.style_id,
            "speed": body.speed, "pitch": body.pitch, "language": body.language,
            "auto_activate": True, "credit_rate": rate,
        },
        cost_estimate=credits.estimate_tts_cost(body.text, rate),
        description=f"TTS: {project.title}",
        project_id=project.id,
        block_id=block.id,
        variant_id=variant.id,
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return GenerateAcceptedResponse(
        job=await job_out(db, job),
        credits_held=job.credits_held,
        project_id=project.id,
        block_id=block.id,
        variant_id=variant.id,
    )


@router.post("/preview", response_model=JobAcceptedResponse, status_code=202)
async def tts_preview(body: TTSPreviewRequest, db: DB, user: CurrentUser, response: Response):
    """Free quick listen before saving. Not attached to a project, asset lives 24h."""
    cfg = await crm_runtime.effective_settings(db)
    if len(body.text) > cfg.preview_text_max:
        raise ApiError(
            400, "TEXT_TOO_LONG", f"Maximum {cfg.preview_text_max} characters for a preview",
            {"max": cfg.preview_text_max, "actual": len(body.text)},
        )
    await get_voice_checked(db, user, body.voice_id, feature="tts", style_id=body.style_id)
    limit = await plan_limit(db, user, cfg.rl_tts_preview)
    headers = ratelimit.check("tts_preview", user.id, limit, "PREVIEW_LIMIT_EXCEEDED")
    response.headers.update(headers)

    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="tts_preview",
        params={
            "text": body.text, "voice_id": body.voice_id, "style_id": body.style_id,
            "speed": body.speed, "pitch": body.pitch, "language": body.language,
        },
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return await job_accepted(db, job)
