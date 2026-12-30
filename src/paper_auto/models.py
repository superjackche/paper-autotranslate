"""PostgreSQL schema and constrained V4-compatible state machines."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Integer,
    Text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class SQLiteArray(ARRAY):
    def bind_processor(self, dialect):
        if dialect.name == "sqlite":
            import json
            return lambda value: json.dumps(value)
        return super().bind_processor(dialect)

    def result_processor(self, dialect, coltype):
        if dialect.name == "sqlite":
            import json
            return lambda value: json.loads(value) if value is not None else None
        return super().result_processor(dialect, coltype)


@compiles(ARRAY, "sqlite")
def _sqlite_array(type_, compiler, **kw):
    return "JSON"


def utcnow() -> datetime:
    from datetime import timezone

    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


def _state(values: tuple[str, ...], column: str, name: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IN ({','.join(repr(v) for v in values)})", name=name)


REQUEST_STATES = ("waiting", "queued", "publishing", "redo", "done", "failed", "skipped", "cancelled")
JOB_STATES = ("ready", "running", "translated", "failed")
STAGES = ("intake", "ocr", "translate", "render", "qa", "publish")
OUTPUT_KINDS = ("mono", "dual")
OUTPUT_STATES = ("planned", "verified", "discarded", "replaced")


class Idempotency(Base):
    __tablename__ = "api_idempotency"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    job_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Meta(Base):
    __tablename__ = "meta"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSON, nullable=False)


class Request(Base):
    __tablename__ = "requests"
    __table_args__ = (_state(REQUEST_STATES, "state", "ck_requests_state"),)
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    parent: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, default="", server_default="")
    state: Mapped[str] = mapped_column(Text, default="waiting", nullable=False)
    job_id: Mapped[str | None] = mapped_column(Text)
    source_md5: Mapped[str | None] = mapped_column(Text)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", server_default="")
    retry_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    redo_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    replaces_job: Mapped[str] = mapped_column(Text, default="", server_default="")
    remote_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (_state(JOB_STATES, "state", "ck_jobs_state"), _state(STAGES, "stage", "ck_jobs_stage"))
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[str] = mapped_column(Text, default="intake", server_default="intake", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", server_default="")
    models: Mapped[list] = mapped_column(JSON, default=list, server_default="'[]'::jsonb", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    retry_base_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    source_sha256: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    profile_hash: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    engine: Mapped[str] = mapped_column(Text, default="legacy", server_default="legacy", nullable=False)
    run_dir: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict, server_default="'{}'::jsonb", nullable=False)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    qa_report_sha256: Mapped[str | None] = mapped_column(Text)
    qa_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_pair_sha256: Mapped[str | None] = mapped_column(Text)


class Output(Base):
    __tablename__ = "outputs"
    __table_args__ = (
        CheckConstraint("kind IN ('mono','dual')", name="ck_outputs_kind"),
        _state(OUTPUT_STATES, "state", "ck_outputs_state"),
    )
    parent: Mapped[str] = mapped_column(Text, primary_key=True)
    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    item_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    state: Mapped[str] = mapped_column(Text, default="planned", server_default="planned", nullable=False)
    sha256: Mapped[str | None] = mapped_column(Text)
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    pages: Mapped[int | None] = mapped_column(Integer)
    mtime_ms: Mapped[int | None] = mapped_column(BigInteger)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Segment(Base):
    __tablename__ = "segments"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('body','caption','table_note','figure_note','reference','table_cell','formula','header_footer')",
            name="ck_segments_kind",
        ),
    )
    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    occurrence_id: Mapped[str] = mapped_column(Text, primary_key=True)
    segment_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    pages: Mapped[list[int]] = mapped_column(SQLiteArray(Integer), nullable=False)
    regions: Mapped[list] = mapped_column(JSON, default=list, server_default="'[]'::jsonb", nullable=False)
    protected_objects: Mapped[list] = mapped_column(JSON, default=list, server_default="'[]'::jsonb", nullable=False)
    font_style: Mapped[dict] = mapped_column(JSON, default=dict, server_default="'{}'::jsonb", nullable=False)


class Translation(Base):
    __tablename__ = "translations"
    __table_args__ = (
        CheckConstraint("validation_status IN ('passed','failed','manual_review')", name="ck_translations_validation"),
    )
    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    occurrence_id: Mapped[str] = mapped_column(Text, primary_key=True)
    segment_id: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    requested_model: Mapped[str] = mapped_column(Text, nullable=False)
    actual_model: Mapped[str | None] = mapped_column(Text)
    route_reason: Mapped[str] = mapped_column(Text, nullable=False)
    validation_status: Mapped[str] = mapped_column(Text, nullable=False)
    quality_flags: Mapped[list] = mapped_column(JSON, default=list, server_default="'[]'::jsonb", nullable=False)
    translation_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class GlossaryEntry(Base):
    __tablename__ = "glossary_entries"
    pack_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    note: Mapped[str] = mapped_column(Text, default="")
    content_sha256: Mapped[str] = mapped_column(Text, nullable=False)


class TranslationMemory(Base):
    __tablename__ = "translation_memory"
    source_sha256: Mapped[str] = mapped_column(Text, primary_key=True)
    segment_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_language: Mapped[str] = mapped_column(Text, nullable=False)
    target_language: Mapped[str] = mapped_column(Text, nullable=False)
    domain_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    actual_model: Mapped[str | None] = mapped_column(Text)
    validation_status: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class QAReport(Base):
    __tablename__ = "qa_reports"
    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    report_type: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True, default=utcnow)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    report: Mapped[dict] = mapped_column(JSON, nullable=False)
    artifact_path: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(Text)


class ModelEvent(Base):
    __tablename__ = "model_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str | None] = mapped_column(Text)
    occurrence_id: Mapped[str | None] = mapped_column(Text)
    requested_model: Mapped[str | None] = mapped_column(Text)
    actual_model: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class PublicationEvent(Base):
    __tablename__ = "publication_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    parent: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict] = mapped_column(JSON, default=dict, server_default="'{}'::jsonb", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class DispatchOutbox(Base):
    __tablename__ = "dispatch_outbox"
    __table_args__ = (
        CheckConstraint("target IN ('paper-job','paper-compat')", name="ck_dispatch_target"),
        CheckConstraint("command IN ('start','stop','restart','status')", name="ck_dispatch_command"),
        _state(("pending", "dispatching", "dispatched", "restart_requested"), "state", "ck_dispatch_state"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    target: Mapped[str] = mapped_column(Text, default="paper-job", server_default="paper-job", nullable=False)
    command: Mapped[str] = mapped_column(Text, default="start", server_default="start", nullable=False)
    state: Mapped[str] = mapped_column(Text, default="pending", server_default="pending", nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
