import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from app.config import settings


# --- passwords ---

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


# --- JWT access tokens (RS256 if key pair configured, HS256 dev fallback) ---

def _jwt_keys() -> tuple[str, str, str]:
    """Returns (algorithm, sign_key, verify_key)."""
    if settings.jwt_private_key and settings.jwt_public_key:
        return "RS256", settings.jwt_private_key, settings.jwt_public_key
    return "HS256", settings.secret_key, settings.secret_key


def create_access_token(user_id: str) -> str:
    alg, sign_key, _ = _jwt_keys()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=settings.access_token_ttl_sec)).timestamp()),
    }
    return jwt.encode(payload, sign_key, algorithm=alg)


def decode_access_token(token: str) -> str:
    """Returns user_id. Raises jwt exceptions on invalid/expired tokens."""
    alg, _, verify_key = _jwt_keys()
    payload = jwt.decode(token, verify_key, algorithms=[alg])
    if payload.get("type") != "access":
        raise jwt.InvalidTokenError("not an access token")
    return payload["sub"]


# --- opaque refresh tokens ---

def new_refresh_token() -> str:
    return "rt_" + secrets.token_hex(32)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- signed URLs for local storage backend (HMAC over asset_id + purpose + exp) ---

def sign_file_url(asset_id: str, purpose: str, ttl_sec: int | None = None) -> tuple[str, int]:
    """Returns (signature, expires_unix)."""
    exp = int(time.time()) + (ttl_sec or settings.signed_url_ttl_sec)
    sig = hmac.new(
        settings.secret_key.encode(), f"{purpose}:{asset_id}:{exp}".encode(), hashlib.sha256
    ).hexdigest()
    return sig, exp


def verify_file_url(asset_id: str, purpose: str, exp: int, sig: str) -> bool:
    if exp < int(time.time()):
        return False
    expected = hmac.new(
        settings.secret_key.encode(), f"{purpose}:{asset_id}:{exp}".encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, sig)
