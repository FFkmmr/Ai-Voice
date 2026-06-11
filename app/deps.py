from typing import Annotated

import jwt as pyjwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.errors import ApiError, not_found
from app.models import Project, User
from app.security import decode_access_token

_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    if creds is None:
        raise ApiError(401, "UNAUTHORIZED", "Требуется авторизация")
    try:
        user_id = decode_access_token(creds.credentials)
    except pyjwt.ExpiredSignatureError:
        raise ApiError(401, "TOKEN_EXPIRED", "Access token истёк")
    except pyjwt.InvalidTokenError:
        raise ApiError(401, "UNAUTHORIZED", "Невалидный access token")
    user = await db.get(User, user_id)
    if user is None:
        raise ApiError(401, "UNAUTHORIZED", "Пользователь не найден")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
DB = Annotated[AsyncSession, Depends(get_db)]


async def get_owned_project(db: AsyncSession, user_id: str, project_id: str) -> Project:
    """Foreign/deleted projects -> 404 (not 403: do not leak existence)."""
    project = await db.get(Project, project_id)
    if project is None or project.user_id != user_id or project.deleted_at is not None:
        raise not_found("Проект")
    return project


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"
