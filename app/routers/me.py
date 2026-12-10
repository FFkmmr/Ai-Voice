from sqlalchemy import delete, select, update

from fastapi import APIRouter

from app.deps import DB, CurrentUser
from app.models import (
    Asset,
    BlockVariant,
    CreditLedger,
    CrmSubscriptionGrant,
    ProcessedTransaction,
    Project,
    ProjectBlock,
    PronunciationRule,
    ProviderUsage,
    RefreshSession,
    RenderJob,
    Subscription,
    User,
)
from app.schemas import CreditsResponse, SubscriptionResponse, UserResponse
from app.services import credits, storage

router = APIRouter(prefix="/me", tags=["User"])


@router.get("", response_model=UserResponse)
async def get_me(user: CurrentUser):
    return UserResponse(
        id=user.id, email=user.email, auth_provider=user.auth_provider, created_at=user.created_at
    )


@router.delete("", status_code=204)
async def delete_me(db: DB, user: CurrentUser):
    """Full account deletion (App Store requirement). The Apple subscription
    itself is cancelled by the user — the client shows a reminder."""
    assets = list((await db.execute(select(Asset).where(Asset.user_id == user.id))).scalars())
    for asset in assets:
        storage.delete_file(asset.storage_path)

    project_ids = select(Project.id).where(Project.user_id == user.id)
    block_ids = select(ProjectBlock.id).where(ProjectBlock.project_id.in_(project_ids))
    await db.execute(delete(BlockVariant).where(BlockVariant.block_id.in_(block_ids)))
    await db.execute(delete(ProjectBlock).where(ProjectBlock.project_id.in_(project_ids)))
    for table in (RenderJob, Asset, PronunciationRule, Project, CreditLedger,
                  ProcessedTransaction, Subscription, RefreshSession, CrmSubscriptionGrant):
        await db.execute(delete(table).where(table.user_id == user.id))
    # provider spend stays in the daily totals, detached from the deleted account
    await db.execute(
        update(ProviderUsage).where(ProviderUsage.user_id == user.id)
        .values(user_id=None, render_job_id=None)
    )
    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()
    return None


@router.get("/subscription", response_model=SubscriptionResponse)
async def get_subscription(db: DB, user: CurrentUser):
    sub = await credits.get_subscription(db, user.id)
    await db.commit()
    return SubscriptionResponse(
        plan=sub.plan, status=sub.status, renew_at=sub.renew_at, premium_voices=sub.is_paid
    )


@router.get("/credits", response_model=CreditsResponse)
async def get_credits(db: DB, user: CurrentUser):
    sub = await credits.get_subscription(db, user.id)
    balance, held = await credits.get_balance(db, user.id)
    return CreditsResponse(
        balance=balance,
        held=held,
        available=balance - held,
        monthly_grant=await credits.monthly_grant(db, sub),
        grant_renews_at=sub.renew_at,
    )
