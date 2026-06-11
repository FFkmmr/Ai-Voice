from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- core ---
    app_name: str = "AI Voice API"
    api_prefix: str = "/v1"
    base_url: str = "http://localhost:8000"  # used to build signed file/upload URLs
    debug: bool = False

    # --- database ---
    database_url: str = "sqlite+aiosqlite:///./aivoice.db"

    # --- security ---
    secret_key: str = "dev-secret-change-me-0123456789abcdef"  # HS256 JWT + HMAC for signed URLs
    jwt_private_key: str | None = None  # PEM; if set together with public key -> RS256
    jwt_public_key: str | None = None
    access_token_ttl_sec: int = 3600
    refresh_token_ttl_days: int = 90
    signed_url_ttl_sec: int = 3600

    # --- adapty ---
    # Shared secret expected in the Adapty-Signature header; None = no check (dev).
    adapty_webhook_secret: str | None = None

    # --- redis ---
    # None = in-memory fallback (dev/test). Set to e.g. redis://localhost:6379/0 in prod.
    redis_url: str | None = None

    # --- admin ---
    admin_api_key: str = "dev-admin-key-change-me"

    # --- storage ---
    storage_dir: str = "./storage"

    # --- credits / plans ---
    signup_grant: int = 60
    plan_monthly_grant: dict[str, int] = {"plus": 1800, "pro": 7200}
    credit_pack_products: dict[str, int] = {
        "com.aivoice.credits.600": 600,
        "com.aivoice.credits.3000": 3000,
    }
    subscription_products: dict[str, str] = {
        "com.aivoice.plus.monthly": "plus",
        "com.aivoice.pro.monthly": "pro",
    }

    # --- limits ---
    block_text_max: int = 2000
    preview_text_max: int = 300
    translate_text_max: int = 5000
    blocks_per_project_max: int = 50
    variants_per_block_max: int = 5
    rules_global_max: int = 500
    rules_project_max: int = 200
    voice_changer_max_bytes: int = 100 * 1024 * 1024
    dubbing_max_bytes: int = 500 * 1024 * 1024
    # max source duration, seconds: (free, paid)
    voice_changer_max_duration: tuple[int, int] = (60, 15 * 60)
    dubbing_max_duration: tuple[int, int] = (5 * 60, 30 * 60)

    # --- rate limits per rolling 24h: (free, paid) ---
    rl_tts_preview: tuple[int, int] = (20, 200)
    rl_pronunciation_preview: tuple[int, int] = (10, 100)
    rl_translate: tuple[int, int] = (20, 500)
    rl_jobs_total: tuple[int, int] = (30, 300)

    # --- worker ---
    worker_concurrency: int = 2
    # Mock provider simulated processing time per job, seconds
    mock_provider_delay_sec: float = 0.5


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
