"""Hold summaries for review and apply the reviewer's decision.

Shared by the CLI and the Langfuse decision sync (``sync.py``). Each function works inside the
caller's transaction, so a decision is one atomic change.
"""

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import Connection, case, func, select, update

from pdfsum.db.evals import save_takedown
from pdfsum.db.schema import DocStatus, ReviewState, documents

log = structlog.get_logger()

Decision = Literal["approve", "reject", "rerun"]

REVIEW_SCORE = "review_decision"
"""The name of the Langfuse score that holds a ``Decision``."""
FAKE_MODEL = "fake"
"""``documents.model`` of the fake summariser's output, which is never published."""
TAKEN_DOWN = "taken_down"
"""The reason, the kept record and the Langfuse score of a takedown by a person."""


def hold_for_review(conn: Connection, doc_id: UUID, reasons: list[dict[str, Any]]) -> None:
    """Mark a document as waiting for a person. It is not published until approved.

    ``held_at`` is set only when the document was not held yet: a reason added to a held one
    does not undo a decision that was made meanwhile. ``review_queued_at`` is cleared then too: a
    summary that was reviewed before must join the review queue again.
    """
    already_held = documents.c.review_state == ReviewState.pending_review
    conn.execute(
        update(documents)
        .where(documents.c.id == doc_id)
        .values(
            review_state=ReviewState.pending_review,
            needs_review=True,
            review_reasons=reasons,
            held_at=case((already_held, documents.c.held_at), else_=func.clock_timestamp()),
            review_queued_at=case((already_held, documents.c.review_queued_at), else_=None),
        )
    )


def take_down(conn: Connection, doc_id: UUID, by: str, reason: str) -> bool:
    """A person takes a published summary down. Returns False (and logs) if it is not published.

    It is then held like any other: a person approves, rejects or reruns it. ``held_at`` keeps an
    earlier approval in Langfuse from publishing it again. A rerun clears the reasons, so who did
    it and why is also kept in ``eval_results``.
    """
    row = conn.execute(
        select(
            documents.c.is_published,
            documents.c.review_state,
            documents.c.review_reasons,
            documents.c.reviewed_by,
        )
        .where(documents.c.id == doc_id)
        .with_for_update()
    ).first()
    if row is None or not row.is_published:
        log.warning(
            "takedown_ignored",
            document_id=str(doc_id),
            reason="unknown_document" if row is None else "not_published",
        )
        return False
    held = {"check": TAKEN_DOWN, "detail": f"{by}: {reason}"}
    hold_for_review(conn, doc_id, [*row.review_reasons, held])
    save_takedown(
        conn,
        doc_id,
        TAKEN_DOWN,
        {
            "status": "fail",
            "by": by,
            "reason": reason,
            "review_state": str(row.review_state),
            "reviewed_by": row.reviewed_by,
        },
    )
    log.warning("summary_taken_down", document_id=str(doc_id), by=by, reason=reason)
    return True


def summary_code(row: Any) -> str:
    """Eight characters that name one summary of one document (a ``documents`` row).

    ``completed_at`` is set anew by every save, so the code changes with every re-summarise,
    even if the text comes out the same.
    """
    completed = row.completed_at.astimezone(UTC).isoformat() if row.completed_at else ""
    text = "\n".join((str(row.id), completed, row.summary_markdown or ""))
    return hashlib.sha256(text.encode()).hexdigest()[:8]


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
    expected_code: str | None = None,
) -> bool:
    """Apply a decision to a held summary. Returns False (and logs) if it was not applied.

    It is not applied when the document does not exist or is not ``pending_review``, or when:

    - ``expected_trace_id`` (the Langfuse trace the decision was made on) is not the row's
      current trace: the reviewer saw another summary than the one held now;
    - ``expected_code`` (``summary_code`` of the summary the reviewer read) is not the code of
      the summary held now;
    - a Langfuse decision (one with a ``score_id``) was made before the summary was held
      (``held_at``): it was about a summary nobody had doubts on yet. No ``held_at``, no limit;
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
            documents.c.held_at,
            documents.c.langfuse_trace_id,
            documents.c.model,
            documents.c.id,
            documents.c.completed_at,
            documents.c.summary_markdown,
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
    if expected_code is not None and expected_code != summary_code(row):
        log.warning(
            "review_decision_ignored", document_id=str(doc_id), reason="code_does_not_match"
        )
        return False
    if score_id is not None and row.held_at is not None and at < row.held_at:
        log.warning(
            "review_decision_ignored",
            document_id=str(doc_id),
            reason="decided_before_hold",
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
