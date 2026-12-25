"""Table definitions (SQLAlchemy Core). See build_docs/ARCHITECTURE.md section 4."""

import enum
import uuid

from sqlalchemy import (
    CHAR,
    Boolean,
    Column,
    Computed,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

metadata = MetaData()


class DocStatus(enum.StrEnum):
    pending = "pending"
    processing = "processing"
    success = "success"
    failed = "failed"
    duplicate = "duplicate"


class ReviewState(enum.StrEnum):
    not_needed = "not_needed"
    pending_review = "pending_review"
    approved = "approved"
    rejected = "rejected"


def _pg_enum(cls: type[enum.StrEnum], name: str) -> Enum:
    return Enum(cls, name=name, values_callable=lambda e: [m.value for m in e])


doc_status = _pg_enum(DocStatus, "doc_status")
review_state = _pg_enum(ReviewState, "review_state")


def _id() -> Column[uuid.UUID]:
    return Column(
        "id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )


_NOW = text("now()")

documents = Table(
    "documents",
    metadata,
    _id(),
    # Null when the filename has no ID or an ambiguous one. Unique where not null.
    Column("asx_announcement_id", Text),
    Column("original_name", Text, nullable=False),
    Column("file_path", Text, nullable=False),
    Column("content_sha256", CHAR(64), nullable=False),
    Column("page_count", Integer),
    Column("status", doc_status, nullable=False, server_default=DocStatus.pending.value),
    Column("duplicate_of", UUID(as_uuid=True), ForeignKey("documents.id")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("locked_until", DateTime(timezone=True)),
    Column("last_error", Text),
    Column("summary_json", JSONB),
    Column("summary_markdown", Text),
    Column("announcement_type", Text),
    Column("needs_review", Boolean, nullable=False, server_default=text("false")),
    Column("review_reasons", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column(
        "review_state",
        review_state,
        nullable=False,
        server_default=ReviewState.not_needed.value,
    ),
    Column("reviewed_by", Text),
    Column("reviewed_at", DateTime(timezone=True)),
    Column("review_note", Text),
    Column("langfuse_trace_id", Text),
    # When this summary's trace was put in the Langfuse review queue. Null: not (yet) there.
    Column("review_queued_at", DateTime(timezone=True)),
    Column("review_decision_score_id", Text),
    # When the summary last went into pending_review. A decision made before it does not count.
    Column("held_at", DateTime(timezone=True)),
    # The online judge's queue (db/judging.py). Null: this summary has nothing to be graded.
    Column("judge_after", DateTime(timezone=True)),
    Column("judge_attempts", Integer, nullable=False, server_default=text("0")),
    Column(
        "is_published",
        Boolean,
        Computed(
            "status = 'success' AND review_state IN ('not_needed', 'approved')",
            persisted=True,
        ),
    ),
    Column("model", Text),
    Column("prompt_version", Text),
    Column("total_input_tokens", Integer, nullable=False, server_default=text("0")),
    Column("total_output_tokens", Integer, nullable=False, server_default=text("0")),
    Column("total_cost_usd", Numeric(10, 4), nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=_NOW),
    Column("started_at", DateTime(timezone=True)),
    Column("completed_at", DateTime(timezone=True)),
    Index("uq_documents_asx_announcement_id", "asx_announcement_id", unique=True),
    Index("ix_documents_content_sha256", "content_sha256"),
    Index(
        "uq_documents_content_sha256_success",
        "content_sha256",
        unique=True,
        postgresql_where=text("status = 'success'"),
    ),
    # Serves the claim query: only rows that can still be claimed are indexed.
    Index(
        "ix_documents_claimable",
        "status",
        "locked_until",
        postgresql_where=text("status IN ('pending', 'processing')"),
    ),
    # Serves the judge's claim query: only the few summaries waiting to be graded are indexed.
    Index(
        "ix_documents_judge_after",
        "judge_after",
        postgresql_where=text("judge_after IS NOT NULL"),
    ),
)

llm_calls = Table(
    "llm_calls",
    metadata,
    _id(),
    Column("document_id", UUID(as_uuid=True), ForeignKey("documents.id")),
    Column("kind", Text, nullable=False),  # single, section, combine, judge, draft_facts
    Column("section_index", Integer),
    Column("page_range", Text),
    Column("model", Text, nullable=False),
    Column("prompt_version", Text),
    Column("input_tokens", Integer, nullable=False, server_default=text("0")),
    Column("output_tokens", Integer, nullable=False, server_default=text("0")),
    Column("cache_read_tokens", Integer, nullable=False, server_default=text("0")),
    Column("cost_usd", Numeric(10, 6), nullable=False, server_default=text("0")),
    Column("latency_ms", Integer),
    Column("outcome", Text, nullable=False),  # ok, or the error type
    Column("error", Text),
    Column("provider_request_id", Text),
    # The generation in Langfuse for this call. Null when nothing was traced.
    Column("langfuse_trace_id", Text),
    Column("langfuse_observation_id", Text),
    # The case of the offline test set a call was made for; such a call has no document.
    Column("test_case_id", Text),
    # The eval run a call was made in, if any.
    Column("eval_run_id", UUID(as_uuid=True), ForeignKey("eval_runs.id")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=_NOW),
    Index("ix_llm_calls_document_id", "document_id"),
    Index("ix_llm_calls_eval_run_id", "eval_run_id"),
)

eval_runs = Table(
    "eval_runs",
    metadata,
    _id(),
    Column("kind", Text, nullable=False),  # offline, online_sample
    Column("dataset_version", Text),
    Column("model", Text),
    Column("prompt_version", Text),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=_NOW),
    Column("finished_at", DateTime(timezone=True)),
    Column("aggregate_scores", JSONB),
    # Null until the run has ended: an interrupted run never shows as passed or failed.
    Column("passed", Boolean),
    Column("run_name", Text),
    Column("provider", Text),
    Column("judge_model", Text),
    Column("judge_prompt_version", Text),
    Column("report_path", Text),
    Column("thresholds", JSONB),  # the limits this run was held to
    Column("cases", JSONB),  # per case: case_id, reviewed, pdf_sha256, facts_sha256
    Column("reasons", JSONB),  # why it did not pass; [] when it did
    # Set by `pdfsum eval accept`. The run accepted last is the baseline.
    Column("accepted_by", Text),
    Column("accepted_at", DateTime(timezone=True)),
    Index("uq_eval_runs_run_name", "run_name", unique=True),
)

eval_results = Table(
    "eval_results",
    metadata,
    _id(),
    Column("eval_run_id", UUID(as_uuid=True), ForeignKey("eval_runs.id")),
    Column("document_id", UUID(as_uuid=True), ForeignKey("documents.id")),
    Column("test_case_id", Text),
    Column("check_name", Text, nullable=False),
    Column("score", Numeric),
    Column("passed", Boolean),
    Column("details", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=_NOW),
    Index("ix_eval_results_eval_run_id", "eval_run_id"),
)
