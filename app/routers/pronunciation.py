from fastapi import APIRouter, Query, Response
from sqlalchemy import func, select

from app.config import settings
from app.deps import DB, CurrentUser, get_owned_project
from app.errors import ApiError, not_found
from app.models import PronunciationRule
from app.presenters import job_accepted
from app.schemas import (
    JobAcceptedResponse,
    RuleCreateRequest,
    RulePatchRequest,
    RulePreviewRequest,
    RuleResponse,
    RulesListResponse,
)
from app.routers._common import get_voice_checked, plan_limit
from app.services import crm_runtime, ratelimit
from app.services import jobs as jobs_service

router = APIRouter(prefix="/pronunciation-rules", tags=["Pronunciation"])


def _rule_out(rule: PronunciationRule) -> RuleResponse:
    return RuleResponse(
        id=rule.id,
        term=rule.term,
        pronunciation=rule.pronunciation,
        rule_type=rule.rule_type,
        locale=rule.locale,
        project_id=rule.project_id,
        created_at=rule.created_at,
    )


@router.get("", response_model=RulesListResponse)
async def list_rules(
    db: DB,
    user: CurrentUser,
    project_id: str | None = Query(default=None),
    rule_type: str | None = Query(default=None, pattern="^(word|brand|acronym|number|date|currency)$"),
):
    stmt = select(PronunciationRule).where(PronunciationRule.user_id == user.id)
    if project_id:
        await get_owned_project(db, user.id, project_id)
        stmt = stmt.where(
            (PronunciationRule.project_id == project_id) | (PronunciationRule.project_id.is_(None))
        )
    else:
        stmt = stmt.where(PronunciationRule.project_id.is_(None))
    if rule_type:
        stmt = stmt.where(PronunciationRule.rule_type == rule_type)
    rules = (await db.execute(stmt.order_by(PronunciationRule.created_at.desc()))).scalars()
    return RulesListResponse(rules=[_rule_out(r) for r in rules])


@router.post("", response_model=RuleResponse, status_code=201)
async def create_rule(body: RuleCreateRequest, db: DB, user: CurrentUser):
    if body.project_id:
        await get_owned_project(db, user.id, body.project_id)

    duplicate = (
        await db.execute(
            select(PronunciationRule).where(
                PronunciationRule.user_id == user.id,
                func.lower(PronunciationRule.term) == body.term.lower(),
                PronunciationRule.locale == body.locale.lower(),
                PronunciationRule.project_id == body.project_id
                if body.project_id
                else PronunciationRule.project_id.is_(None),
            )
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise ApiError(409, "RULE_ALREADY_EXISTS", "A rule for this term already exists")

    scope_filter = (
        PronunciationRule.project_id == body.project_id
        if body.project_id
        else PronunciationRule.project_id.is_(None)
    )
    count = (
        await db.execute(
            select(func.count(PronunciationRule.id)).where(
                PronunciationRule.user_id == user.id, scope_filter
            )
        )
    ).scalar_one()
    limit = settings.rules_project_max if body.project_id else settings.rules_global_max
    if count >= limit:
        raise ApiError(400, "RULE_LIMIT_EXCEEDED", f"Rule limit reached ({limit})")

    rule = PronunciationRule(
        user_id=user.id,
        project_id=body.project_id,
        term=body.term,
        pronunciation=body.pronunciation,
        rule_type=body.rule_type,
        locale=body.locale.lower(),
    )
    db.add(rule)
    await db.commit()
    return _rule_out(rule)


@router.patch("/{rule_id}", response_model=RuleResponse)
async def patch_rule(rule_id: str, body: RulePatchRequest, db: DB, user: CurrentUser):
    rule = await db.get(PronunciationRule, rule_id)
    if rule is None or rule.user_id != user.id:
        raise not_found("Rule")
    if body.pronunciation is not None:
        rule.pronunciation = body.pronunciation
    if body.rule_type is not None:
        rule.rule_type = body.rule_type
    await db.commit()
    return _rule_out(rule)


@router.delete("/{rule_id}", status_code=204)
async def delete_rule(rule_id: str, db: DB, user: CurrentUser):
    rule = await db.get(PronunciationRule, rule_id)
    if rule is None or rule.user_id != user.id:
        raise not_found("Rule")
    await db.delete(rule)
    await db.commit()
    return None


@router.post("/preview", response_model=JobAcceptedResponse, status_code=202)
async def preview_rule(body: RulePreviewRequest, db: DB, user: CurrentUser, response: Response):
    """Voices a sample phrase with the rule applied — the rule is passed inline,
    no need to save it first. Free, daily-limited; asset lives 24h."""
    await get_voice_checked(db, user, body.voice_id, feature="tts")
    limit = await plan_limit(db, user, (await crm_runtime.effective_settings(db)).rl_pronunciation_preview)
    headers = ratelimit.check("pron_preview", user.id, limit, "PREVIEW_LIMIT_EXCEEDED")
    response.headers.update(headers)

    sample = body.sample_text or f"{body.term}."
    job = await jobs_service.create_job(
        db,
        user_id=user.id,
        job_type="pronunciation_preview",
        params={
            "text": sample,
            "term": body.term,
            "pronunciation": body.pronunciation,
            "voice_id": body.voice_id,
        },
    )
    await db.commit()
    jobs_service.enqueue(job.id)
    return await job_accepted(db, job)
