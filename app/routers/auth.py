from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from sqlalchemy import select

from app.config import settings
from app.deps import DB, CurrentUser, client_ip
from app.errors import ApiError
from app.models import RefreshSession, Subscription, User, new_uuid
from app.schemas import (
    AuthTokensResponse,
    EmailAuthRequest,
    EmailSignInRequest,
    RefreshRequest,
    RegisterRequest,
)
from app.security import (
    create_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
)
from app.services import credits, crm_runtime, ratelimit

router = APIRouter(prefix="/auth", tags=["Auth"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _issue_tokens(db, user: User, is_new_user: bool, family_id: str | None = None) -> AuthTokensResponse:
    refresh = new_refresh_token()
    db.add(
        RefreshSession(
            user_id=user.id,
            token_hash=hash_refresh_token(refresh),
            family_id=family_id or new_uuid(),
            expires_at=_utcnow() + timedelta(days=settings.refresh_token_ttl_days),
        )
    )
    await db.commit()
    return AuthTokensResponse(
        access_token=create_access_token(user.id),
        refresh_token=refresh,
        expires_in=settings.access_token_ttl_sec,
        is_new_user=is_new_user,
    )


async def _create_user(db, email: str | None, auth_provider: str, **kwargs) -> User:
    user = User(email=email.lower() if email else None, auth_provider=auth_provider, **kwargs)
    db.add(user)
    await db.flush()
    db.add(Subscription(user_id=user.id))
    await credits.grant(
        db, user.id, (await crm_runtime.effective_settings(db)).signup_grant,
        "signup_bonus", "Signup bonus",
    )
    return user


@router.post("/register", response_model=AuthTokensResponse)
async def register(body: RegisterRequest, db: DB):
    """Anonymous registration by a client-generated user_id (UUID, stored in
    Keychain). Idempotent: an existing user gets a fresh token pair. The same
    user_id is passed to Adapty as customer_user_id."""
    user_id = str(body.user_id)
    user = await db.get(User, user_id)
    is_new = user is None
    if user is not None and user.auth_provider != "device":
        raise ApiError(409, "USER_ID_CONFLICT", "This identifier is already taken")
    if is_new:
        user = await _create_user(db, None, "device", id=user_id)
    return await _issue_tokens(db, user, is_new)


@router.post("/email/signup", response_model=AuthTokensResponse)
async def email_signup(body: EmailAuthRequest, db: DB):
    existing = (
        await db.execute(select(User).where(User.email == body.email.lower()))
    ).scalar_one_or_none()
    if existing is not None:
        raise ApiError(409, "EMAIL_ALREADY_EXISTS", "An account with this email already exists")
    user = await _create_user(db, body.email, "email", password_hash=hash_password(body.password))
    return await _issue_tokens(db, user, is_new_user=True)


@router.post("/email/signin", response_model=AuthTokensResponse)
async def email_signin(body: EmailSignInRequest, db: DB, request: Request):
    ip = client_ip(request)
    ratelimit.check_bruteforce(body.email, ip)
    user = (
        await db.execute(select(User).where(User.email == body.email.lower()))
    ).scalar_one_or_none()
    if user is None or user.password_hash is None or not verify_password(body.password, user.password_hash):
        ratelimit.register_fail(body.email, ip)
        raise ApiError(401, "INVALID_CREDENTIALS", "Invalid email or password")
    ratelimit.reset_fails(body.email, ip)
    return await _issue_tokens(db, user, is_new_user=False)


@router.post("/refresh", response_model=AuthTokensResponse)
async def refresh_tokens(body: RefreshRequest, db: DB):
    token_hash = hash_refresh_token(body.refresh_token)
    session = (
        await db.execute(select(RefreshSession).where(RefreshSession.token_hash == token_hash))
    ).scalar_one_or_none()
    if session is None:
        raise ApiError(401, "INVALID_REFRESH_TOKEN", "Invalid refresh token")
    if session.rotated or session.revoked:
        # reuse of a rotated token -> revoke the whole session family
        family = (
            await db.execute(
                select(RefreshSession).where(RefreshSession.family_id == session.family_id)
            )
        ).scalars()
        for s in family:
            s.revoked = True
        await db.commit()
        raise ApiError(401, "INVALID_REFRESH_TOKEN", "Invalid refresh token")
    if session.expires_at < _utcnow():
        raise ApiError(401, "INVALID_REFRESH_TOKEN", "Refresh token expired")

    session.rotated = True
    user = await db.get(User, session.user_id)
    if user is None:
        raise ApiError(401, "INVALID_REFRESH_TOKEN", "User not found")
    return await _issue_tokens(db, user, is_new_user=False, family_id=session.family_id)


@router.post("/logout", status_code=204)
async def logout(db: DB, user: CurrentUser):
    sessions = (
        await db.execute(
            select(RefreshSession).where(
                RefreshSession.user_id == user.id, RefreshSession.revoked.is_(False)
            )
        )
    ).scalars()
    for s in sessions:
        s.revoked = True
    await db.commit()
    return None
