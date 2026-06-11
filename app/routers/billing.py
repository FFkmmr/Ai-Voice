from fastapi import APIRouter, Query
from sqlalchemy import select

from app.deps import DB, CurrentUser
from app.models import CreditLedger
from app.presenters import decode_cursor, encode_cursor
from app.schemas import (
    BillingHistoryResponse,
    LedgerEntryResponse,
)

router = APIRouter(prefix="/billing", tags=["Billing"])


@router.get("/history", response_model=BillingHistoryResponse)
async def billing_history(
    db: DB,
    user: CurrentUser,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
):
    """Ledger entries; internal hold rows are excluded."""
    offset = decode_cursor(cursor)
    rows = list(
        (
            await db.execute(
                select(CreditLedger)
                .where(CreditLedger.user_id == user.id, CreditLedger.type != "hold")
                .order_by(CreditLedger.created_at.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        ).scalars()
    )
    next_cursor = encode_cursor(offset + limit) if len(rows) > limit else None
    return BillingHistoryResponse(
        entries=[
            LedgerEntryResponse(
                id=e.id, type=e.type, amount=e.amount, source=e.source,
                description=e.description, created_at=e.created_at,
            )
            for e in rows[:limit]
        ],
        next_cursor=next_cursor,
    )
