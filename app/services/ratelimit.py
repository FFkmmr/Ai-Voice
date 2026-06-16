"""Rolling-window rate limiting keyed by user_id.

Backend selection:
  - REDIS_URL set → Redis sliding window (via sorted sets); survives restarts,
    works across multiple worker processes.
  - REDIS_URL not set → in-memory deque (dev / single-process mode).

The public API (`check`, `check_bruteforce`, `register_fail`, `reset_fails`)
is the same in both modes.
"""

import time
from collections import defaultdict, deque

from app.errors import ApiError

WINDOW_SEC = 24 * 3600
_BRUTE_WINDOW = 15 * 60
_BRUTE_LIMIT = 5

# ---------------------------------------------------------------------------
# in-memory store (dev / test)
# ---------------------------------------------------------------------------

_hits: dict[str, deque[float]] = defaultdict(deque)
_fails: dict[str, deque[float]] = defaultdict(deque)


def _prune(q: deque, window: float, now: float) -> None:
    while q and q[0] <= now - window:
        q.popleft()


# ---------------------------------------------------------------------------
# Redis store (production)
# ---------------------------------------------------------------------------

_redis_client = None


def _get_redis():
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    from app.config import settings
    if not settings.redis_url:
        return None
    import redis as redis_lib
    _redis_client = redis_lib.from_url(settings.redis_url, decode_responses=True)
    return _redis_client


def _redis_sliding_window(key: str, window_sec: int, limit: int, now: float) -> int:
    """Adds a hit and returns the current count within the window.
    Uses a Redis sorted set: score = timestamp, member = timestamp:uuid."""
    r = _get_redis()
    import uuid
    member = f"{now}:{uuid.uuid4().hex}"
    pipe = r.pipeline()
    pipe.zremrangebyscore(key, "-inf", now - window_sec)
    pipe.zadd(key, {member: now})
    pipe.zcard(key)
    pipe.expire(key, window_sec + 60)
    results = pipe.execute()
    return results[2]  # zcard after add


def _redis_count(key: str, window_sec: int, now: float) -> int:
    r = _get_redis()
    r.zremrangebyscore(key, "-inf", now - window_sec)
    return r.zcard(key)


def _redis_clear(key: str) -> None:
    r = _get_redis()
    r.delete(key)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def check(key: str, user_id: str, limit: int, error_code: str = "RATE_LIMIT_EXCEEDED") -> dict[str, str]:
    """Register a hit; raise 429 when over the limit.
    Returns X-RateLimit-* headers for the response."""
    now = time.time()
    full_key = f"rl:{key}:{user_id}"
    reset = int(now + WINDOW_SEC)

    if _get_redis() is not None:
        count = _redis_sliding_window(full_key, WINDOW_SEC, limit + 1, now)
        if count > limit:
            raise ApiError(
                429, error_code, "Rate limit exceeded, please try again later",
                {"limit": limit, "reset": reset},
            )
        remaining = max(0, limit - count)
    else:
        _prune(_hits[full_key], WINDOW_SEC, now)
        q = _hits[full_key]
        if q:
            reset = int(q[0] + WINDOW_SEC)
        if len(q) >= limit:
            raise ApiError(
                429, error_code, "Rate limit exceeded, please try again later",
                {"limit": limit, "reset": reset},
            )
        q.append(now)
        remaining = max(0, limit - len(q))

    return {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset),
    }


def check_bruteforce(email: str, ip: str) -> None:
    now = time.time()
    key = f"{email.lower()}:{ip}"

    if _get_redis() is not None:
        rkey = f"bf:{key}"
        count = _redis_count(rkey, _BRUTE_WINDOW, now)
        if count >= _BRUTE_LIMIT:
            raise ApiError(429, "TOO_MANY_ATTEMPTS", "Too many login attempts, please try again in 15 minutes")
    else:
        q = _fails[key]
        _prune(q, _BRUTE_WINDOW, now)
        if len(q) >= _BRUTE_LIMIT:
            raise ApiError(429, "TOO_MANY_ATTEMPTS", "Too many login attempts, please try again in 15 minutes")


def register_fail(email: str, ip: str) -> None:
    now = time.time()
    key = f"{email.lower()}:{ip}"
    if _get_redis() is not None:
        import uuid
        rkey = f"bf:{key}"
        _get_redis().zadd(rkey, {f"{now}:{uuid.uuid4().hex}": now})
        _get_redis().expire(rkey, _BRUTE_WINDOW + 60)
    else:
        _fails[key].append(now)


def reset_fails(email: str, ip: str) -> None:
    key = f"{email.lower()}:{ip}"
    if _get_redis() is not None:
        _redis_clear(f"bf:{key}")
    else:
        _fails.pop(key, None)
