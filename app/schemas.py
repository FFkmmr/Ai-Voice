from datetime import datetime
from typing import Literal

from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

# ---------- auth ----------

class RegisterRequest(BaseModel):
    # client-generated stable UUID (stored in Keychain); also used as
    # customer_user_id in Adapty
    user_id: UUID


class EmailAuthRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class EmailSignInRequest(BaseModel):
    email: EmailStr
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class AuthTokensResponse(BaseModel):
    access_token: str
    refresh_token: str
    expires_in: int
    is_new_user: bool = False


# ---------- user ----------

class UserResponse(BaseModel):
    id: str
    email: str | None
    auth_provider: str
    created_at: datetime


class SubscriptionResponse(BaseModel):
    plan: str
    status: str
    renew_at: datetime | None
    premium_voices: bool


class CreditsResponse(BaseModel):
    balance: int
    held: int
    available: int
    monthly_grant: int | None
    grant_renews_at: datetime | None


# ---------- voices ----------

class VoiceResponse(BaseModel):
    id: str
    name: str
    language: str
    locale: str
    gender: str
    styles: list[str]
    preview_url: str
    is_premium: bool
    supported_features: list[str]


class VoicesListResponse(BaseModel):
    voices: list[VoiceResponse]
    languages: list[str]


# ---------- blocks / projects ----------

class InlinePause(BaseModel):
    position: int = Field(ge=0)
    duration_ms: int = Field(ge=0, le=10_000)


class Pauses(BaseModel):
    before_ms: int = Field(default=0, ge=0, le=10_000)
    after_ms: int = Field(default=0, ge=0, le=10_000)
    inline: list[InlinePause] = []


class VariantResponse(BaseModel):
    id: str
    status: str
    output_asset_id: str | None
    duration: float | None
    settings: dict
    created_at: datetime


class BlockResponse(BaseModel):
    id: str
    order_index: int
    text: str
    voice_id: str
    style_id: str | None
    speed: float
    pitch: int
    pauses: Pauses
    is_stale: bool
    active_variant_id: str | None
    variants: list[VariantResponse] = []


class ProjectSummaryResponse(BaseModel):
    id: str
    type: str
    title: str
    status: str
    is_favorite: bool
    duration: float | None
    output_asset_id: str | None
    created_at: datetime
    updated_at: datetime


class ProjectResponse(ProjectSummaryResponse):
    source_language: str | None
    target_language: str | None
    source_asset_id: str | None
    blocks: list[BlockResponse] = []


class ProjectsPageResponse(BaseModel):
    projects: list[ProjectSummaryResponse]
    next_cursor: str | None


class ProjectCreateRequest(BaseModel):
    type: Literal["tts", "voice_changer", "dubbing"]
    title: str | None = Field(default=None, max_length=255)
    source_language: str | None = None


class ProjectPatchRequest(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    is_favorite: bool | None = None


class ProjectRenderRequest(BaseModel):
    force: bool = False


class BlockCreateRequest(BaseModel):
    text: str
    voice_id: str | None = None
    style_id: str | None = None
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    pitch: int | None = Field(default=None, ge=-12, le=12)
    pauses: Pauses | None = None
    after_block_id: str | None = None


class BlockPatchRequest(BaseModel):
    text: str | None = None
    voice_id: str | None = None
    style_id: str | None = None
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    pitch: int | None = Field(default=None, ge=-12, le=12)
    pauses: Pauses | None = None


class BlocksReorderRequest(BaseModel):
    block_ids: list[str] = Field(min_length=1)


class VariantCreateRequest(BaseModel):
    voice_id: str | None = None
    style_id: str | None = None
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    pitch: int | None = Field(default=None, ge=-12, le=12)


class SelectVariantRequest(BaseModel):
    variant_id: str


# ---------- jobs ----------

class JobErrorResponse(BaseModel):
    code: str
    message: str


class AssetOutputResponse(BaseModel):
    id: str
    kind: str
    mime_type: str
    duration: float | None
    size_bytes: int
    download_url: str
    download_url_expires_at: datetime


class JobResponse(BaseModel):
    id: str
    job_type: str
    status: str
    progress: int | None
    project_id: str | None
    block_id: str | None
    variant_id: str | None
    poll_interval_sec: int
    estimated_duration_sec: int | None
    credits_charged: int | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    error: JobErrorResponse | None
    output_asset: AssetOutputResponse | None


class JobAcceptedResponse(BaseModel):
    job: JobResponse
    credits_held: int = 0


class GenerateAcceptedResponse(JobAcceptedResponse):
    project_id: str
    block_id: str | None = None
    variant_id: str | None = None


class JobsListResponse(BaseModel):
    jobs: list[JobResponse]


# ---------- tts / voice changer / dubbing / translate ----------

class TTSGenerateRequest(BaseModel):
    text: str = Field(min_length=1)
    voice_id: str
    style_id: str | None = None
    language: str | None = None
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch: int = Field(default=0, ge=-12, le=12)
    project_id: str | None = None
    title: str | None = Field(default=None, max_length=255)


class TTSPreviewRequest(BaseModel):
    text: str = Field(min_length=1)
    voice_id: str
    style_id: str | None = None
    language: str | None = None
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch: int = Field(default=0, ge=-12, le=12)


class UploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    mime_type: str
    size_bytes: int = Field(gt=0)


class UploadResponse(BaseModel):
    asset_id: str
    upload_url: str
    expires_at: datetime


class VoiceChangerConvertRequest(BaseModel):
    asset_id: str
    voice_id: str
    title: str | None = Field(default=None, max_length=255)


class DubbingStartRequest(BaseModel):
    asset_id: str
    source_language: str | None = None
    target_language: str
    voice_id: str | None = None
    title: str | None = Field(default=None, max_length=255)


class TranslateRequest(BaseModel):
    text: str = Field(min_length=1)
    source_language: str | None = None
    target_language: str


class TranslateResponse(BaseModel):
    translated_text: str
    detected_source_language: str
    target_language: str


# ---------- pronunciation ----------

RuleType = Literal["word", "brand", "acronym", "number", "date", "currency"]


class RuleResponse(BaseModel):
    id: str
    term: str
    pronunciation: str
    rule_type: str
    locale: str
    project_id: str | None
    created_at: datetime


class RulesListResponse(BaseModel):
    rules: list[RuleResponse]


class RuleCreateRequest(BaseModel):
    term: str = Field(min_length=1, max_length=255)
    pronunciation: str = Field(min_length=1, max_length=255)
    rule_type: RuleType
    locale: str = Field(min_length=2, max_length=8)
    project_id: str | None = None


class RulePatchRequest(BaseModel):
    pronunciation: str | None = Field(default=None, min_length=1, max_length=255)
    rule_type: RuleType | None = None


class RulePreviewRequest(BaseModel):
    term: str = Field(min_length=1, max_length=255)
    pronunciation: str = Field(min_length=1, max_length=255)
    locale: str = Field(min_length=2, max_length=8)
    voice_id: str
    sample_text: str | None = Field(default=None, max_length=300)


# ---------- assets ----------

class AssetExportRequest(BaseModel):
    asset_id: str
    format: Literal["mp3", "wav", "mp4"]


class DirectExportResponse(BaseModel):
    download_url: str
    download_url_expires_at: datetime


# ---------- billing ----------

class AdaptyWebhookResponse(BaseModel):
    """Webhook ack. Adapty retries any non-2xx, so the handler returns 200 with a
    descriptive status for all routine cases (only auth/misconfig are 401/500)."""

    status: str  # applied | duplicate | ignored | user_not_found
    reason: str | None = None
    event_type: str | None = None
    action: str | None = None


# ---------- admin ----------

class AdminGrantCreditsRequest(BaseModel):
    user_id: str
    amount: int = Field(ge=1, le=1_000_000)
    reason: str | None = Field(default=None, max_length=255)


class AdminGrantCreditsResponse(BaseModel):
    user_id: str
    credits: CreditsResponse


class AdminSetSubscriptionRequest(BaseModel):
    user_id: str
    plan: Literal["free", "plus", "pro"]
    duration_days: int = Field(default=30, ge=1, le=3650)  # for plus/pro
    grant_credits: bool = True  # also grant the plan's monthly credits


class AdminSubscriptionResponse(BaseModel):
    user_id: str
    subscription: SubscriptionResponse
    credits: CreditsResponse


class LedgerEntryResponse(BaseModel):
    id: str
    type: str
    amount: int
    source: str
    description: str | None
    created_at: datetime


class BillingHistoryResponse(BaseModel):
    entries: list[LedgerEntryResponse]
    next_cursor: str | None
