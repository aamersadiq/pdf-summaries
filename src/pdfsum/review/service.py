"""Hold summaries for review and apply the reviewer's decision.

Shared by the CLI and (Phase 4) the Langfuse decision sync. Each function works inside the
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


def apply_decision(
    conn: Connection,
    doc_id: UUID,
    decision: Decision,
    reviewer: str,
    note: str | None,
    score_id: str | None,
    at: datetime,
) -> bool:
    """Apply a decision to a held summary. Returns False (and logs) if it was not applied.

    It is not applied when the document does not exist, is not ``pending_review``, or when
    ``score_id`` is the one already stored (the same decision arriving twice). The row is
    locked while it is checked and changed.

    ``rerun`` puts the document back to ``pending`` with no attempts used. Its file is
    read from where it is (``processed/``); the old summary stays until the new one
    replaces it, and the old calls and check results stay in their tables.
    """
    row = conn.execute(
        select(documents.c.review_state, documents.c.review_decision_score_id)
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
    if score_id is not None and score_id == row.review_decision_score_id:
        log.warning(
            "review_decision_ignored",
            document_id=str(doc_id),
            reason="score_already_applied",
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
