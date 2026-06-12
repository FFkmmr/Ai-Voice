import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def new_uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    # for device-registered users the id is the client-generated user_id (UUID);
    # the same value is used as customer_user_id in Adapty
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, index=True, nullable=True)
    auth_provider: Mapped[str] = mapped_column(String(16))  # device | email
    password_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RefreshSession(Base):
    """Opaque refresh tokens with rotation. family_id chains a session: reuse of an
    already-rotated token revokes the whole family."""

    __tablename__ = "refresh_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    family_id: Mapped[str] = mapped_column(String(36), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    rotated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), unique=True, index=True)
    plan: Mapped[str] = mapped_column(String(16), default="free")  # free | plus | pro
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | expired | grace_period | canceled
    original_transaction_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    renew_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    @property
    def is_paid(self) -> bool:
        return self.plan in ("plus", "pro") and self.status in ("active", "grace_period")


class CreditLedger(Base):
    """Append-only credit journal.
    balance = sum(amount) for type != 'hold'; held = -sum(amount) for type == 'hold'.
    On job success the hold row is converted to a debit with the actual amount.
    On job failure the hold row is converted to a debit and a compensating refund is added.
    """

    __tablename__ = "credit_ledger"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(16))  # grant | purchase | hold | debit | refund | expire
    amount: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    render_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProcessedTransaction(Base):
    """Idempotency for Adapty webhook events (dedup by event_id)."""

    __tablename__ = "processed_transactions"

    transaction_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    product_id: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Voice(Base):
    __tablename__ = "voices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    provider_voice_id: Mapped[str] = mapped_column(String(128))  # minimax voice id for TTS
    vc_voice_id: Mapped[str | None] = mapped_column(String(128), nullable=True)  # ElevenLabs voice name for voice changer
    name: Mapped[str] = mapped_column(String(64))
    language: Mapped[str] = mapped_column(String(8), index=True)
    locale: Mapped[str] = mapped_column(String(16))
    gender: Mapped[str] = mapped_column(String(8))  # male | female | neutral
    styles: Mapped[list] = mapped_column(JSON, default=list)
    preview_url: Mapped[str] = mapped_column(String(512), default="")
    is_premium: Mapped[bool] = mapped_column(Boolean, default=False)
    supported_features: Mapped[list] = mapped_column(JSON, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(16))  # tts | voice_changer | dubbing
    title: Mapped[str] = mapped_column(String(255), default="Untitled")
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | processing | ready | failed
    source_language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    target_language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    source_asset_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    output_asset_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ProjectBlock(Base):
    __tablename__ = "project_blocks"
    __table_args__ = (Index("ix_blocks_project_order", "project_id", "order_index"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), index=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")
    voice_id: Mapped[str] = mapped_column(String(36), ForeignKey("voices.id"))
    style_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    speed: Mapped[float] = mapped_column(Float, default=1.0)
    pitch: Mapped[int] = mapped_column(Integer, default=0)
    pauses_json: Mapped[dict] = mapped_column(JSON, default=dict)
    active_variant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # bumped whenever an audio-affecting field changes; is_stale = this > active variant created_at
    audio_settings_updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BlockVariant(Base):
    __tablename__ = "block_variants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    block_id: Mapped[str] = mapped_column(String(36), ForeignKey("project_blocks.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | ready | failed
    provider_job_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    output_asset_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    duration: Mapped[float | None] = mapped_column(Float, nullable=True)
    settings_json: Mapped[dict] = mapped_column(JSON, default=dict)  # immutable generation snapshot
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PronunciationRule(Base):
    __tablename__ = "pronunciation_rules"
    __table_args__ = (Index("ix_rules_user_scope", "user_id", "project_id", "locale"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"), nullable=True)
    term: Mapped[str] = mapped_column(String(255))
    pronunciation: Mapped[str] = mapped_column(String(255))
    rule_type: Mapped[str] = mapped_column(String(16))  # word | brand | acronym | number | date | currency
    locale: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class RenderJob(Base):
    __tablename__ = "render_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"), nullable=True, index=True)
    block_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    variant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    provider_job_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    job_type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued | processing | completed | failed
    progress: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    output_asset_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    credits_held: Mapped[int] = mapped_column(Integer, default=0)
    credits_charged: Mapped[int | None] = mapped_column(Integer, nullable=True)
    params_json: Mapped[dict] = mapped_column(JSON, default=dict)  # worker input
    estimated_duration_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def poll_interval_sec(self) -> int:
        return 10 if self.job_type == "dubbing" else 2

    @property
    def is_active(self) -> bool:
        return self.status in ("queued", "processing")


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # source_audio | source_video | output_audio | output_video | preview | export
    mime_type: Mapped[str] = mapped_column(String(64))
    storage_path: Mapped[str] = mapped_column(String(512))  # internal, never exposed
    duration: Mapped[float | None] = mapped_column(Float, nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="ready")  # awaiting_upload | ready
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # previews: +24h
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
