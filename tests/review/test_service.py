"""The review service: decisions on held summaries, and the check results rows."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, select, text
from structlog.testing import capture_logs

from pdfsum.checks.checks import CheckResult
from pdfsum.db import documents as repo
from pdfsum.db.evals import save_check_results
from pdfsum.db.schema import DocStatus, documents, eval_results
from pdfsum.review.service import (
    Decision,
    apply_decision,
    hold_for_review,
    summary_code,
    take_down,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
REASONS = [{"check": "numbers", "detail": {"missing": ["$99m"]}}]


def _held(engine: Engine, state: str = "pending_review") -> UUID:
    doc_id = uuid4()
    with engine.begin() as c:
        repo.insert_document(
            c,
            document_id=doc_id,
            asx_id=None,
            path=Path("BHP.pdf"),
            file_path=Path("/processed/BHP.pdf"),
            sha=doc_id.hex * 2,
            status=DocStatus.success,
        )
        c.execute(
            text(
                "update documents set review_state = cast(:s as review_state),"
                " needs_review = (:s = 'pending_review'),"
                " review_reasons = cast(:r as jsonb), attempts = 2 where id = :i"
            ),
            {"s": state, "r": '[{"check": "numbers"}]', "i": doc_id},
        )
    return doc_id


def _row(engine: Engine, doc_id: UUID):  # type: ignore[no-untyped-def]
    with engine.connect() as c:
        return c.execute(select(documents).where(documents.c.id == doc_id)).mappings().one()


def test_approve_publishes(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "approve", "ann", "looks right", "s1", NOW)
    row = _row(db, doc_id)
    assert row["review_state"] == "approved" and row["is_published"] is True
    assert (row["reviewed_by"], row["review_note"], row["reviewed_at"]) == (
        "ann",
        "looks right",
        NOW,
    )
    assert row["review_decision_score_id"] == "s1" and row["needs_review"] is False


def test_reject_stays_unpublished(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "reject", "ann", None, None, NOW)
    row = _row(db, doc_id)
    assert row["review_state"] == "rejected" and row["is_published"] is False


def test_rerun_resets_to_pending(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "rerun", "ann", "try again", None, NOW)
    row = _row(db, doc_id)
    assert (row["status"], row["review_state"], row["attempts"]) == ("pending", "not_needed", 0)
    assert row["file_path"] == str(Path("/processed/BHP.pdf"))
    assert row["is_published"] is False and row["needs_review"] is False


@pytest.mark.parametrize("state", ["not_needed", "approved", "rejected"])
def test_decision_on_not_pending_review_ignored(db: Engine, state: str) -> None:
    doc_id = _held(db, state)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "approve", "ann", None, "s1", NOW) is False
    assert _row(db, doc_id)["review_state"] == state


def test_decision_on_unknown_document_ignored(db: Engine) -> None:
    with db.begin() as c:
        assert apply_decision(c, uuid4(), "approve", "ann", None, None, NOW) is False


def test_same_score_id_applied_once(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "reject", "ann", None, "s1", NOW)
    with db.begin() as c:  # held again, but the same decision arrives
        c.execute(text("update documents set review_state = 'pending_review'"))
        assert apply_decision(c, doc_id, "approve", "bob", None, "s1", NOW) is False
        assert apply_decision(c, doc_id, "approve", "bob", None, "s2", NOW) is True
    assert _row(db, doc_id)["review_state"] == "approved"


def test_a_decision_for_another_trace_is_refused(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        c.execute(text("update documents set langfuse_trace_id = 'new'"))
        for trace in ("old", ""):
            assert not apply_decision(
                c, doc_id, "approve", "ann", None, "s1", NOW, expected_trace_id=trace
            )
    assert _row(db, doc_id)["is_published"] is False
    with db.begin() as c:
        assert apply_decision(c, doc_id, "approve", "ann", None, "s1", NOW, expected_trace_id="new")
    assert _row(db, doc_id)["is_published"] is True


def test_the_code_names_one_summary(db: Engine) -> None:
    doc_id = _held(db)
    code = summary_code(_row(db, doc_id))
    assert len(code) == 8 and summary_code(_row(db, doc_id)) == code
    with db.begin() as c:  # summarised again, with the very same words
        c.execute(text("update documents set completed_at = now()"))
    new = summary_code(_row(db, doc_id))
    assert new != code
    with db.begin() as c:
        decisions: tuple[Decision, ...] = ("approve", "reject", "rerun")
        for decision in decisions:
            assert not apply_decision(
                c, doc_id, decision, "ann", None, None, NOW, expected_code=code
            )
        assert apply_decision(c, doc_id, "approve", "ann", None, None, NOW, expected_code=new)


def test_fake_output_can_be_rejected_but_never_approved(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        c.execute(text("update documents set model = 'fake'"))
        assert apply_decision(c, doc_id, "approve", "ann", None, None, NOW) is False
    assert _row(db, doc_id)["review_state"] == "pending_review"
    with db.begin() as c:
        assert apply_decision(c, doc_id, "reject", "ann", None, None, NOW) is True


def test_the_same_score_edited_after_it_was_applied_counts_again_if_held_again(db: Engine) -> None:
    """Langfuse keeps a score's id when it is edited, so the id alone is not enough."""
    doc_id = _held(db)
    later = NOW + timedelta(minutes=1)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "reject", "ann", None, "s1", NOW)
        hold_for_review(c, doc_id, REASONS)
        c.execute(text("update documents set held_at = null"))  # this test is on the score only
        assert apply_decision(c, doc_id, "reject", "ann", None, "s1", NOW) is False
        # Older than the decision already taken: made before this hold.
        before = NOW - timedelta(minutes=1)
        assert apply_decision(c, doc_id, "approve", "ann", None, "s0", before) is False
        assert apply_decision(c, doc_id, "approve", "ann", None, "s1", later) is True
    assert _row(db, doc_id)["review_state"] == "approved"


def test_hold_for_review(db: Engine) -> None:
    doc_id = _held(db, "not_needed")
    with db.begin() as c:
        hold_for_review(c, doc_id, REASONS)
    row = _row(db, doc_id)
    assert row["review_state"] == "pending_review" and row["needs_review"] is True
    assert row["review_reasons"] == REASONS and row["is_published"] is False


def test_save_check_results_writes_one_row_each(db: Engine) -> None:
    doc_id = _held(db)
    results = [
        CheckResult("format", "pass", {"problems": []}),
        CheckResult("numbers", "fail", {"missing": ["$99m"]}),
        CheckResult("tone", "unverifiable", {}),
    ]
    with db.begin() as c:
        save_check_results(c, doc_id, results)
    with db.connect() as c:
        rows = c.execute(select(eval_results).order_by(eval_results.c.check_name)).mappings().all()
    by_name = {r["check_name"]: r for r in rows}
    assert [by_name[n]["passed"] for n in ("format", "numbers", "tone")] == [True, False, None]
    assert by_name["numbers"]["details"] == {"status": "fail", "missing": ["$99m"]}
    assert all(r["document_id"] == doc_id for r in rows)
    assert all(r["eval_run_id"] is None and r["test_case_id"] is None for r in rows)


# --- when the summary was held ---


def _held_at(engine: Engine, doc_id: UUID, at: datetime | None) -> None:
    with engine.begin() as c:
        c.execute(text("update documents set held_at = :t where id = :i"), {"t": at, "i": doc_id})


@pytest.mark.parametrize("decision", ["approve", "reject", "rerun"])
def test_a_langfuse_decision_older_than_the_hold_is_refused(db: Engine, decision: Decision) -> None:
    doc_id = _held(db)
    _held_at(db, doc_id, NOW)
    before = _row(db, doc_id)
    early = NOW - timedelta(microseconds=1)
    with capture_logs() as logs, db.begin() as c:
        assert not apply_decision(c, doc_id, decision, "ann", None, "s1", early)
    assert _row(db, doc_id) == before
    assert [e["reason"] for e in logs] == ["decided_before_hold"]
    with db.begin() as c:
        assert apply_decision(c, doc_id, decision, "ann", None, "s1", NOW)


def test_a_cli_decision_and_a_row_without_a_hold_time_have_no_limit(db: Engine) -> None:
    by_cli, no_time = _held(db), _held(db)
    _held_at(db, by_cli, NOW + timedelta(hours=1))  # clocks may differ
    with db.begin() as c:
        assert apply_decision(c, by_cli, "approve", "ann", None, None, NOW)
        assert apply_decision(c, no_time, "approve", "ann", None, "s1", NOW)


def test_the_hold_time_is_set_once_per_hold(db: Engine) -> None:
    doc_id = _held(db, "not_needed")
    assert _row(db, doc_id)["held_at"] is None
    with db.begin() as c:
        hold_for_review(c, doc_id, REASONS)
    first = _row(db, doc_id)["held_at"]
    assert first is not None
    with db.begin() as c:  # a reason is added to a row that is held already
        hold_for_review(c, doc_id, REASONS * 2)
    row = _row(db, doc_id)
    assert row["held_at"] == first and row["review_reasons"] == REASONS * 2


# --- a person takes a published summary down ---


@pytest.mark.parametrize("state", ["not_needed", "approved"])
def test_a_person_takes_a_published_summary_down(db: Engine, state: str) -> None:
    doc_id = _held(db, state)
    with db.begin() as c:
        c.execute(text("update documents set review_queued_at = now()"))
        assert _row(db, doc_id)["is_published"] is True
        assert take_down(c, doc_id, "ann", "The dividend is wrong")
    row = _row(db, doc_id)
    assert row["is_published"] is False and row["needs_review"] is True
    assert row["review_state"] == "pending_review" and row["held_at"] is not None
    assert row["review_queued_at"] is None  # so that it joins the review queue again
    assert row["review_reasons"] == [
        {"check": "numbers"},
        {"check": "taken_down", "detail": "ann: The dividend is wrong"},
    ]


def test_the_takedown_is_still_on_record_after_a_rerun(db: Engine) -> None:
    """A rerun clears the reasons, and the next decision replaces the reviewer."""
    doc_id = _held(db)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "approve", "bob", "fine", None, NOW)
        assert take_down(c, doc_id, "ann", "The dividend is wrong")
        assert apply_decision(c, doc_id, "rerun", "cat", None, None, NOW)
    assert _row(db, doc_id)["review_reasons"] == []
    with db.connect() as c:
        kept = c.execute(select(eval_results)).mappings().one()
    assert (kept["document_id"], kept["check_name"], kept["passed"]) == (
        doc_id,
        "taken_down",
        False,
    )
    assert kept["details"] == {
        "status": "fail",
        "by": "ann",
        "reason": "The dividend is wrong",
        "review_state": "approved",
        "reviewed_by": "bob",
    }


@pytest.mark.parametrize("state", ["pending_review", "rejected"])
def test_what_is_not_published_cannot_be_taken_down(db: Engine, state: str) -> None:
    doc_id = _held(db, state)
    before = _row(db, doc_id)
    with capture_logs() as logs, db.begin() as c:
        assert not take_down(c, doc_id, "ann", "wrong")
        assert not take_down(c, uuid4(), "ann", "wrong")
    assert _row(db, doc_id) == before
    assert [e["reason"] for e in logs] == ["not_published", "unknown_document"]


def test_an_old_langfuse_approval_does_not_undo_a_takedown(db: Engine) -> None:
    doc_id = _held(db)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "approve", "ann", None, "s1", NOW)
        assert take_down(c, doc_id, "ann", "wrong")
        assert not apply_decision(c, doc_id, "approve", "ann", None, "s1", NOW)
        assert not apply_decision(c, doc_id, "approve", "bob", None, "s2", NOW)
    assert _row(db, doc_id)["is_published"] is False
