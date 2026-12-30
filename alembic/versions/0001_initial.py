"""Initial V5 schema. Alembic owns the version table; no SQLite tables remain."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB
TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "api_idempotency",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("request_sha256", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("created_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
    )
    op.create_table("meta", sa.Column("key", sa.Text(), primary_key=True), sa.Column("value", JSONB, nullable=False))
    op.create_table(
        "requests",
        sa.Column("source", sa.Text(), primary_key=True),
        sa.Column("parent", sa.Text()),
        sa.Column("title", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "state", sa.Text(), nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('waiting','queued','publishing','redo','done','failed','skipped','cancelled')",
            name="ck_requests_state",
        ),
        sa.Column("job_id", sa.Text()),
        sa.Column("source_md5", sa.Text()),
        sa.Column("next_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
        sa.Column("error", sa.Text(), server_default="", nullable=False),
        sa.Column("retry_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("redo_generation", sa.Integer(), server_default="0", nullable=False),
        sa.Column("replaces_job", sa.Text(), server_default="", nullable=False),
        sa.Column("remote_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
    )
    op.create_table(
        "jobs",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("state", sa.Text(), nullable=False),
        sa.CheckConstraint("state IN ('ready','running','translated','failed')", name="ck_jobs_state"),
        sa.Column("stage", sa.Text(), server_default="intake", nullable=False),
        sa.CheckConstraint(
            "stage IN ('intake','ocr','translate','render','qa','publish')", name="ck_jobs_stage"
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error", sa.Text(), server_default="", nullable=False),
        sa.Column("models", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("created_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
        sa.Column("next_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
        sa.Column("retry_base_attempt", sa.Integer(), server_default="0", nullable=False),
        sa.Column("source_sha256", sa.Text(), server_default="", nullable=False),
        sa.Column("profile_hash", sa.Text(), server_default="", nullable=False),
        sa.Column("engine", sa.Text(), server_default="legacy", nullable=False),
        sa.Column("run_dir", sa.Text(), server_default="", nullable=False),
        sa.Column("manifest", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("heartbeat_at", TIMESTAMP),
        sa.Column("lease_expires_at", TIMESTAMP),
        sa.Column("qa_report_sha256", sa.Text()),
        sa.Column("qa_approved_at", TIMESTAMP),
        sa.Column("published_pair_sha256", sa.Text()),
    )
    op.create_table(
        "outputs",
        sa.Column("parent", sa.Text(), primary_key=True),
        sa.Column("job_id", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.CheckConstraint("kind IN ('mono','dual')", name="ck_outputs_kind"),
        sa.Column("item_key", sa.Text(), nullable=False, unique=True),
        sa.Column("state", sa.Text(), server_default="planned", nullable=False),
        sa.CheckConstraint("state IN ('planned','verified','discarded','replaced')", name="ck_outputs_state"),
        sa.Column("sha256", sa.Text()),
        sa.Column("bytes", sa.BigInteger()),
        sa.Column("pages", sa.Integer()),
        sa.Column("mtime_ms", sa.BigInteger()),
        sa.Column("published_at", TIMESTAMP),
    )
    op.create_table(
        "segments",
        sa.Column("job_id", sa.Text(), primary_key=True),
        sa.Column("occurrence_id", sa.Text(), primary_key=True),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column(
            "kind", sa.Text(), nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('body','caption','table_note','figure_note','reference','table_cell','formula','header_footer')",
            name="ck_segments_kind",
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_sha256", sa.Text(), nullable=False),
        sa.Column("pages", postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column("regions", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("protected_objects", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("font_style", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
    )
    op.create_table(
        "translations",
        sa.Column("job_id", sa.Text(), primary_key=True),
        sa.Column("occurrence_id", sa.Text(), primary_key=True),
        sa.Column("segment_id", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("requested_model", sa.Text(), nullable=False),
        sa.Column("actual_model", sa.Text()),
        sa.Column("route_reason", sa.Text(), nullable=False),
        sa.Column("validation_status", sa.Text(), nullable=False),
        sa.CheckConstraint("validation_status IN ('passed','failed','manual_review')", name="ck_translations_validation"),
        sa.Column("quality_flags", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("translation_sha256", sa.Text(), nullable=False),
        sa.Column("updated_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
    )
    op.create_table(
        "glossary_entries",
        sa.Column("pack_id", sa.Text(), primary_key=True),
        sa.Column("version", sa.Text(), primary_key=True),
        sa.Column("source", sa.Text(), primary_key=True),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.Text(), nullable=False),
    )
    op.create_table(
        "translation_memory",
        sa.Column("source_sha256", sa.Text(), primary_key=True),
        sa.Column("segment_id", sa.Text(), primary_key=True),
        sa.Column("source_language", sa.Text(), nullable=False),
        sa.Column("target_language", sa.Text(), nullable=False),
        sa.Column("domain_sha256", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("actual_model", sa.Text()),
        sa.Column("validation_status", sa.Text(), nullable=False),
        sa.Column("updated_at", TIMESTAMP, nullable=False),
    )
    op.create_table(
        "qa_reports",
        sa.Column("job_id", sa.Text(), primary_key=True),
        sa.Column("report_type", sa.Text(), primary_key=True),
        sa.Column("created_at", TIMESTAMP, primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("report", JSONB, nullable=False),
        sa.Column("artifact_path", sa.Text()),
        sa.Column("sha256", sa.Text()),
    )
    op.create_table(
        "model_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.Text()),
        sa.Column("occurrence_id", sa.Text()),
        sa.Column("requested_model", sa.Text()),
        sa.Column("actual_model", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("created_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
    )
    op.create_table(
        "publication_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("parent", sa.Text()),
        sa.Column("job_id", sa.Text()),
        sa.Column("kind", sa.Text()),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("detail", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", TIMESTAMP, server_default=sa.text("now()"), nullable=False),
    )
    op.create_table(
        "dispatch_outbox",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.Text(), nullable=False, unique=True),
        sa.Column("target", sa.Text(), server_default="paper-job", nullable=False),
        sa.CheckConstraint("target IN ('paper-job','paper-compat')", name="ck_dispatch_target"),
        sa.Column("command", sa.Text(), server_default="start", nullable=False),
        sa.CheckConstraint("command IN ('start','stop','restart','status')", name="ck_dispatch_command"),
        sa.Column("state", sa.Text(), server_default="pending", nullable=False),
        sa.CheckConstraint(
            "state IN ('pending','dispatching','dispatched','restart_requested')", name="ck_dispatch_state"
        ),
        sa.Column("created_at", TIMESTAMP),
        sa.Column("dispatched_at", TIMESTAMP),
    )


def downgrade() -> None:
    for table in (
        "dispatch_outbox", "publication_events", "model_events", "qa_reports",
        "translation_memory", "glossary_entries", "translations", "segments",
        "outputs", "jobs", "requests", "meta", "api_idempotency",
    ):
        op.drop_table(table)
