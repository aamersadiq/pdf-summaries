"""initial schema

Written out in full on purpose: a migration must not change when
`pdfsum.db.schema` changes later.

Revision ID: 0001
Revises:
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOC_STATUS = ("pending", "processing", "success", "failed", "duplicate")
REVIEW_STATE = ("not_needed", "pending_review", "approved", "rejected")


def _id() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )


def _created_at(name: str = "created_at") -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def upgrade() -> None:
    doc_status = pg.ENUM(*DOC_STATUS, name="doc_status", create_type=False)
    review_state = pg.ENUM(*REVIEW_STATE, name="review_state", create_type=False)
    doc_status.create(op.get_bind(), checkfirst=False)
    review_state.create(op.get_bind(), checkfirst=False)

    op.create_table(
        "documents",
        _id(),
        sa.Column("asx_announcement_id", sa.Text()),
        sa.Column("original_name", sa.Text(), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.CHAR(64), nullable=False),
        sa.Column("page_count", sa.Integer()),
        sa.Column("status", doc_status, nullable=False, server_default="pending"),
        sa.Column("duplicate_of", pg.UUID(as_uuid=True), sa.ForeignKey("documents.id")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column("summary_json", pg.JSONB()),
        sa.Column("summary_markdown", sa.Text()),
        sa.Column("announcement_type", sa.Text()),
        sa.Column("needs_review", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "review_reasons", pg.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("review_state", review_state, nullable=False, server_default="not_needed"),
        sa.Column("reviewed_by", sa.Text()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("review_note", sa.Text()),
        sa.Column("langfuse_trace_id", sa.Text()),
        sa.Column("review_decision_score_id", sa.Text()),
        sa.Column(
            "is_published",
            sa.Boolean(),
            sa.Computed(
                "status = 'success' AND review_state IN ('not_needed', 'approved')",
                persisted=True,
            ),
        ),
        sa.Column("model", sa.Text()),
        sa.Column("prompt_version", sa.Text()),
        sa.Column("total_input_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_output_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_cost_usd", sa.Numeric(10, 4), nullable=False, server_default=sa.text("0")),
        _created_at(),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "uq_documents_asx_announcement_id", "documents", ["asx_announcement_id"], unique=True
    )
    op.create_index("ix_documents_content_sha256", "documents", ["content_sha256"])
    op.create_index(
        "uq_documents_content_sha256_success",
        "documents",
        ["content_sha256"],
        unique=True,
        postgresql_where=sa.text("status = 'success'"),
    )

    op.create_table(
        "llm_calls",
        _id(),
        sa.Column("document_id", pg.UUID(as_uuid=True), sa.ForeignKey("documents.id")),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("section_index", sa.Integer()),
        sa.Column("page_range", sa.Text()),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text()),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("cost_usd", sa.Numeric(10, 6), nullable=False, server_default=sa.text("0")),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("provider_request_id", sa.Text()),
        _created_at(),
    )
    op.create_index("ix_llm_calls_document_id", "llm_calls", ["document_id"])

    op.create_table(
        "eval_runs",
        _id(),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("dataset_version", sa.Text()),
        sa.Column("model", sa.Text()),
        sa.Column("prompt_version", sa.Text()),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("aggregate_scores", pg.JSONB()),
        sa.Column("passed", sa.Boolean()),
    )

    op.create_table(
        "eval_results",
        _id(),
        sa.Column("eval_run_id", pg.UUID(as_uuid=True), sa.ForeignKey("eval_runs.id")),
        sa.Column("document_id", pg.UUID(as_uuid=True), sa.ForeignKey("documents.id")),
        sa.Column("test_case_id", sa.Text()),
        sa.Column("check_name", sa.Text(), nullable=False),
        sa.Column("score", sa.Numeric()),
        sa.Column("passed", sa.Boolean()),
        sa.Column("details", pg.JSONB()),
        _created_at(),
    )
    op.create_index("ix_eval_results_eval_run_id", "eval_results", ["eval_run_id"])


def downgrade() -> None:
    op.drop_table("eval_results")
    op.drop_table("eval_runs")
    op.drop_table("llm_calls")
    op.drop_table("documents")
    op.execute("DROP TYPE review_state")
    op.execute("DROP TYPE doc_status")
