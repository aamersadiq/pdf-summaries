"""Hold summaries for review and apply the reviewer's decision.

Shared by the CLI and the Langfuse decision sync (``sync.py``). Each function works inside the
caller's transaction, so a decision is one atomic change.
"""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import Connection, select, update

from pdfsum.db.schema import DocStatus, ReviewState, documents

log = structlog.get_logger()

Decision = Literal["approve", "reject", "rerun"]

REVIEW_SCORE = "review_decision"
"""The name of the Langfuse score that holds a ``Decision``."""
CLI_SCORE_PREFIX = "pdfsum-cli-"
"""Starts the id of a score that `pdfsum review` posted. The sync never applies those."""
FAKE_MODEL = "fake"
"""``documents.model`` of the fake summariser's output, which is never published."""


def hold_for_review(conn: Connection, doc_id: UUID, reasons: list[dict[str, Any]]) -> None:
    """Mark a document as waiting for a person. It is not published until approved."""
    conn.execute(
        update(documents)
        .where(documents.c.id == doc_id)
        .values(
            review_state=ReviewState.pending_review,
            needs_review=True,
            review_reasons=reasons,
        )
    )


def _already_counted(row: Any, score_id: str, at: datetime) -> bool:
    if score_id == row.review_decision_score_id:
        return row.reviewed_at is None or at <= row.reviewed_at
    return row.reviewed_at is not None and at < row.reviewed_at


def apply_decision(
    conn: Connection,
    doc_id: UUID,
    decision: Decision,
    reviewer: str,
    note: str | None,
    score_id: str | None,
    at: datetime,
    *,
    expected_trace_id: str | None = None,
) -> bool:
    """Apply a decision to a held summary. Returns False (and logs) if it was not applied.

    It is not applied when the document does not exist or is not ``pending_review``, or when:

    - ``expected_trace_id`` (the Langfuse trace the decision was made on) is not the row's
      current trace: the reviewer saw another summary than the one held now;
    - the score was already applied, or is older than the decision taken last (``at`` is when
      the score was made or last edited, and an edit keeps the score's id);
    - it would publish the fake summariser's output (user decision, 2026-12-24).

    The row is locked while it is checked and changed.

    ``rerun`` puts the document back to ``pending`` with no attempts used. Its file is
    read from where it is (``processed/``); the old summary stays until the new one
    replaces it, and the old calls and check results stay in their tables.
    """
    row = conn.execute(
        select(
            documents.c.review_state,
            documents.c.review_decision_score_id,
            documents.c.reviewed_at,
            documents.c.langfuse_trace_id,
            documents.c.model,
        )
        .where(documents.c.id == doc_id)
        .with_for_update()
    ).first()
    if row is None:
        log.warning("review_decision_ignored", document_id=str(doc_id), reason="unknown_document")
        return False
    if row.review_state != ReviewState.pending_review:
        log.warning(
            "review_decision_ignored",
            document_id=str(doc_id),
            reason="not_pending_review",
            review_state=str(row.review_state),
        )
        return False
    if expected_trace_id is not None and expected_trace_id != row.langfuse_trace_id:
        log.warning(
            "review_decision_ignored",
            document_id=str(doc_id),
            reason="trace_not_current",
            trace_id=expected_trace_id,
            score_id=score_id,
        )
        return False
    if score_id is not None and _already_counted(row, score_id, at):
        log.warning(
            "review_decision_ignored",
            document_id=str(doc_id),
            reason="score_already_applied",
            score_id=score_id,
        )
        return False
    if decision == "approve" and row.model == FAKE_MODEL:
        log.warning(
            "review_decision_ignored",
            document_id=str(doc_id),
            reason="fake_summary",
            score_id=score_id,
        )
        return False

    values: dict[str, Any] = {
        "needs_review": False,
        "reviewed_by": reviewer,
        "reviewed_at": at,
        "review_note": note,
        "review_decision_score_id": score_id,
    }
    if decision == "approve":
        values["review_state"] = ReviewState.approved
    elif decision == "reject":
        values["review_state"] = ReviewState.rejected
    else:
        values.update(
            status=DocStatus.pending,
            review_state=ReviewState.not_needed,
            review_reasons=[],
            attempts=0,
            last_error=None,
            locked_until=None,
            started_at=None,
            completed_at=None,
        )
    conn.execute(update(documents).where(documents.c.id == doc_id).values(**values))
    log.info("review_decision_applied", document_id=str(doc_id), decision=decision, by=reviewer)
    return True
