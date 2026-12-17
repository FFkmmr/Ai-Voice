import json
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
    # Static bearer token Adapty sends as `Authorization: Bearer <secret>` (Adapty
    # does NOT HMAC-sign payloads). REQUIRED in prod: if unset the webhook is
    # fail-closed and returns 500. Generate: python -c "import secrets; print(secrets.token_urlsafe(32))"
    adapty_webhook_secret: str | None = None

    # --- CloudPayments through the BroadApps payment aggregator (as in Chat Bot) ---
    # App id and token are the .env values under the CRM setting `cloudpayments.app_id` and the
    # CRM credential `cloudpayments.api_token`; either one empty switches card payments off
    # (checkout/status/cancel -> 503, webhook -> 500).
    cloudpayments_api_base: str = "https://pay.broadapps.dev/api/v1"
    cloudpayments_app_id: str = ""
    cloudpayments_api_token: str = ""
    # Aggregator payment statuses meaning "paid", comma-separated.
    cloudpayments_paid_statuses: str = "succeeded"
    # A verified payment older than this is not credited.
    cloudpayments_payment_freshness_hours: int = 72
    cloudpayments_webhook_rate_limit_per_ip: int = 120
    # JSON: aggregator product code -> credits, for codes outside the product catalog.
    cloudpayments_product_tokens: str = "{}"
    # Credits of a subscription whose code is neither in the catalog nor in the map above.
    cloudpayments_subscription_tokens_grant: int = 100

    def cloudpayments_paid_status_set(self) -> frozenset[str]:
        """Statuses meaning "paid"; empty -> ``succeeded``."""
        statuses = {s.strip().lower() for s in (self.cloudpayments_paid_statuses or "").split(",") if s.strip()}
        return frozenset(statuses or {"succeeded"})

    def cloudpayments_product_token_map(self) -> dict[str, int]:
        """Valid ``CLOUDPAYMENTS_PRODUCT_TOKENS`` entries, keys lowercased; broken JSON -> empty."""
        try:
            parsed = json.loads(self.cloudpayments_product_tokens or "{}")
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            code.strip().lower(): tokens
            for code, tokens in parsed.items()
            if isinstance(code, str) and code.strip() and type(tokens) is int and tokens > 0
        }

    # --- redis ---
    # None = in-memory fallback (dev/test). Set to e.g. redis://localhost:6379/0 in prod.
    redis_url: str | None = None

    # --- admin ---
    admin_api_key: str = "dev-admin-key-change-me"
    # Fernet key(s), comma-separated, for provider keys set from the CRM
    # (/v1/admin/credentials). Unset = credentials are read-only (.env values only).
    # Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    credentials_encryption_key: str | None = None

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
    # credits charged per second of resulting audio (defaults; the CRM overrides them)
    credit_tariffs: dict[str, float] = {"tts": 1, "voice_change": 1, "dubbing": 2}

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

    # --- fal.ai provider ---
    # Set FAL_API_KEY to switch the provider from mock to fal.ai.
    fal_api_key: str | None = None
    fal_base_url: str = "https://queue.fal.run"
    fal_music_model: str = "fal-ai/minimax-music"              # reserved for music features
    fal_vc_model: str = "fal-ai/elevenlabs/voice-changer"      # voice changer (speech-to-speech)
    fal_speech_model: str = "fal-ai/minimax/speech-02-turbo"   # TTS
    fal_dubbing_model: str = "fal-ai/elevenlabs/dubbing"       # dubbing (audio/video -> dubbed)
    fal_text_model: str = "openrouter/router"                  # LLM endpoint (translation)
    fal_translate_llm: str = "google/gemini-2.5-flash"         # model passed to the LLM endpoint
    fal_poll_interval_sec: float = 1.0
    fal_timeout_sec: int = 240  # per fal request; dubbing uses the longer worker bound

    # --- worker ---
    worker_concurrency: int = 2
    # Mock provider simulated processing time per job, seconds
    mock_provider_delay_sec: float = 0.5


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
