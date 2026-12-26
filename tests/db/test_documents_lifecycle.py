import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, delete, insert, select, text, update

from pdfsum.db import documents as repo
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import documents
from pdfsum.review.service import Decision, apply_decision

pytestmark = pytest.mark.integration

_SUMMARY: dict[str, object] = {"headline": "h", "key_points": ["a", "b", "c"]}


def _add(conn: Connection, **values: object) -> uuid.UUID:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "asx_announcement_id": uuid.uuid4().hex[:8],
        "original_name": "a.pdf",
        "file_path": "input/a.pdf",
        "content_sha256": uuid.uuid4().hex + uuid.uuid4().hex,
        "status": "pending",
    }
    base.update(values)
    conn.execute(insert(documents).values(**base))
    return base["id"]  # type: ignore[return-value]


def _row(conn: Connection, doc_id: uuid.UUID):  # type: ignore[no-untyped-def]
    return conn.execute(select(documents).where(documents.c.id == doc_id)).one()


def _success_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "summary_json": _SUMMARY,
        "summary_markdown": "# h",
        "announcement_type": "other",
        "page_count": 3,
        "model": "fake",
        "prompt_version": "summarise_v1",
        "review_state": "not_needed",
        "review_reasons": [],
    }
    args.update(over)
    return args


def test_claim_takes_pending_and_increments_attempts(conn: Connection) -> None:
    doc_id = _add(conn, asx_announcement_id="02791234", file_path="input/x.pdf", page_count=7)
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None
    assert claimed[:5] == (doc_id, Path("input/x.pdf"), "02791234", 1, 7)
    row = _row(conn, doc_id)
    assert (claimed.original_name, claimed.content_sha256) == ("a.pdf", row.content_sha256)
    assert (claimed.registered_at, claimed.locked_until) == (row.created_at, row.locked_until)
    assert row.status == "processing"
    assert row.attempts == 1
    assert row.started_at is not None
    remaining = conn.execute(
        text("select locked_until - now() from documents where id = :i"), {"i": doc_id}
    ).scalar_one()
    assert 890 < remaining.total_seconds() <= 900


def test_claim_returns_none_when_nothing_claimable(conn: Connection) -> None:
    _add(conn, status="success")
    _add(conn, status="failed")
    _add(conn, status="processing", locked_until=text("now() + interval '1 hour'"))
    assert repo.claim_next(conn, 900, 3) is None


def test_expired_processing_row_is_reclaimed(conn: Connection) -> None:
    doc_id = _add(
        conn, status="processing", attempts=1, locked_until=text("now() - interval '1 s'")
    )
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None
    assert claimed.id == doc_id
    assert claimed.attempts == 2


def test_claim_without_announcement_id_fails_that_row_and_carries_on(conn: Connection) -> None:
    bad = _add(conn, asx_announcement_id=None, created_at=text("now() - interval '1 hour'"))
    good = _add(conn, asx_announcement_id="11111111")
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None
    assert claimed.id == good
    row = _row(conn, bad)
    assert row.status == "failed"
    assert row.last_error == "missing_announcement_id"
    assert row.locked_until is None


@pytest.fixture
def committed_pending(pg_url: str) -> Iterator[list[uuid.UUID]]:
    engine = make_engine(pg_url)
    try:
        with engine.begin() as c:
            ids = [_add(c) for _ in range(2)]
        yield ids
        with engine.begin() as c:
            c.execute(delete(documents).where(documents.c.id.in_(ids)))
    finally:
        engine.dispose()


def test_two_claims_never_return_same_row(pg_url: str, committed_pending: list[uuid.UUID]) -> None:
    engine = make_engine(pg_url)
    try:
        with engine.connect() as a, engine.connect() as b:
            ta, tb = a.begin(), b.begin()
            first = repo.claim_next(a, 900, 3)
            second = repo.claim_next(b, 900, 3)  # a still holds its row lock
            third = repo.claim_next(b, 900, 3)
            ta.rollback()
            tb.rollback()
    finally:
        engine.dispose()
    assert first is not None and second is not None
    assert first.id != second.id
    assert {first.id, second.id} == set(committed_pending)
    assert third is None


def test_transient_failure_returns_to_pending_until_max(conn: Connection) -> None:
    doc_id = _add(conn)
    for attempt in (1, 2, 3):
        claimed = repo.claim_next(conn, 900, 3)
        assert claimed is not None
        assert claimed.attempts == attempt
        outcome = repo.record_failed_attempt(
            conn, doc_id, f"boom {attempt}", 3, False, claimed_attempts=attempt
        )
        assert outcome == ("pending" if attempt < 3 else "failed")
        row = _row(conn, doc_id)
        assert row.status == outcome
        assert row.last_error == f"boom {attempt}"
        assert row.locked_until is None
    assert repo.claim_next(conn, 900, 3) is None


def test_permanent_failure_fails_immediately(conn: Connection) -> None:
    doc_id = _add(conn)
    repo.claim_next(conn, 900, 3)
    assert (
        repo.record_failed_attempt(conn, doc_id, "encrypted", 3, True, claimed_attempts=1)
        == "failed"
    )
    row = _row(conn, doc_id)
    assert row.status == "failed"
    assert row.attempts == 1
    assert row.last_error == "encrypted"


def test_failure_leaves_summary_columns_alone(conn: Connection) -> None:
    doc_id = _add(conn, summary_json=_SUMMARY, model="m")
    repo.claim_next(conn, 900, 3)
    repo.record_failed_attempt(conn, doc_id, "x", 3, False, claimed_attempts=1)
    row = _row(conn, doc_id)
    assert row.summary_json == _SUMMARY
    assert row.model == "m"


def test_failure_on_row_not_processing_raises(conn: Connection) -> None:
    doc_id = _add(conn)  # still pending: nobody holds the claim
    with pytest.raises(repo.LostClaim):
        repo.record_failed_attempt(conn, doc_id, "x", 3, False, claimed_attempts=0)
    assert _row(conn, doc_id).status == "pending"
    assert _row(conn, doc_id).last_error is None


def test_save_success_sets_completed_at_and_review_state(conn: Connection) -> None:
    doc_id = _add(conn, last_error="old")
    repo.claim_next(conn, 900, 3)
    reasons = [{"check": "numbers", "detail": "x"}]
    repo.save_success(
        conn,
        doc_id,
        claimed_attempts=1,
        **_success_args(review_state="pending_review", review_reasons=reasons),
    )
    row = _row(conn, doc_id)
    assert row.status == "success"
    assert row.completed_at is not None
    assert row.locked_until is None
    assert row.last_error is None
    assert row.summary_json == _SUMMARY
    assert row.summary_markdown == "# h"
    assert row.announcement_type == "other"
    assert row.page_count == 3
    assert row.model == "fake"
    assert row.prompt_version == "summarise_v1"
    assert row.review_state == "pending_review"
    assert row.review_reasons == reasons
    assert row.is_published is False


def test_save_success_not_processing_raises(conn: Connection) -> None:
    doc_id = _add(conn)
    with pytest.raises(repo.LostClaim):
        repo.save_success(conn, doc_id, claimed_attempts=1, **_success_args())


def test_save_success_with_existing_success_same_sha_raises_named_error(conn: Connection) -> None:
    sha = "b" * 64
    _add(conn, status="success", content_sha256=sha)
    doc_id = _add(conn, content_sha256=sha)
    repo.claim_next(conn, 900, 3)
    with pytest.raises(repo.DuplicateSuccess):
        repo.save_success(conn, doc_id, claimed_attempts=1, **_success_args())
    # The transaction is still usable and the row is still processing.
    assert _row(conn, doc_id).status == "processing"


def test_reset_failed_to_pending_leaves_a_clean_row(conn: Connection) -> None:
    doc_id = _add(conn, asx_announcement_id="22222222")
    repo.claim_next(conn, 900, 3)
    repo.record_failed_attempt(conn, doc_id, "x", 3, True, claimed_attempts=1)
    # Stale values a failed row might carry.
    conn.execute(
        update(documents)
        .where(documents.c.id == doc_id)
        .values(
            locked_until=text("now() + interval '1 hour'"),
            completed_at=text("now()"),
            review_state="pending_review",
            needs_review=True,
            reviewed_by="someone",
            reviewed_at=text("now()"),
            review_note="n",
            review_reasons=[{"check": "numbers"}],
            review_decision_score_id="s",
        )
    )
    assert repo.reset_failed_to_pending(
        conn, document_id=doc_id, asx_id="22222222", path=Path("input/n.pdf")
    )
    row = _row(conn, doc_id)
    assert row.status == "pending"
    assert row.attempts == 0
    assert row.locked_until is None
    assert row.completed_at is None
    assert row.last_error is None
    assert row.review_state == "not_needed"
    assert row.needs_review is False
    assert row.reviewed_by is None
    assert row.reviewed_at is None
    assert row.review_note is None
    assert row.review_reasons == []
    assert row.review_decision_score_id is None
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None and claimed.attempts == 1


def test_late_writes_from_old_claim_raise_lost_claim_and_change_nothing(conn: Connection) -> None:
    doc_id = _add(conn)
    old = repo.claim_next(conn, 900, 3)
    assert old is not None
    conn.execute(
        update(documents)
        .where(documents.c.id == doc_id)
        .values(locked_until=text("now() - interval '1 s'"))
    )
    new = repo.claim_next(conn, 900, 3)  # worker B reclaims
    assert new is not None and new.attempts == 2
    before = _row(conn, doc_id)
    with pytest.raises(repo.LostClaim):
        repo.save_success(conn, doc_id, claimed_attempts=old.attempts, **_success_args())
    with pytest.raises(repo.LostClaim):
        repo.record_failed_attempt(conn, doc_id, "late", 3, True, claimed_attempts=old.attempts)
    assert _row(conn, doc_id) == before
    assert before.status == "processing"
    # The current claim still works.
    repo.save_success(conn, doc_id, claimed_attempts=new.attempts, **_success_args())
    assert _row(conn, doc_id).status == "success"


def test_expired_lock_reclaim_records_lock_expired(conn: Connection) -> None:
    doc_id = _add(
        conn, status="processing", attempts=1, locked_until=text("now() - interval '1 s'")
    )
    assert repo.claim_next(conn, 900, 3) is not None
    assert _row(conn, doc_id).last_error == "lock_expired"


def test_a_processing_row_without_a_lock_time_is_reclaimed(conn: Connection) -> None:
    """No code writes one, but if it is there it must not stay stuck: as if its lock ran out."""
    doc_id = _add(conn, status="processing", attempts=1)
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None and (claimed.id, claimed.attempts) == (doc_id, 2)
    row = _row(conn, doc_id)
    assert row.last_error == "lock_expired" and row.locked_until is not None


def test_a_processing_row_without_a_lock_time_fails_at_max_attempts(conn: Connection) -> None:
    doc_id = _add(conn, status="processing", attempts=3)
    assert repo.claim_next(conn, 900, 3) is None
    assert (_row(conn, doc_id).status, _row(conn, doc_id).last_error) == ("failed", "lock_expired")


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_a_late_save_never_overwrites_a_person_s_decision(
    conn: Connection, decision: Decision
) -> None:
    """The fence alone does it. Only a held summary can be decided on, and that row is ``success``,
    never ``processing``, so a save that comes again (its first answer was lost) finds no claim."""
    doc_id = _add(conn)
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None
    held = _success_args(review_state="pending_review", model="m")
    repo.save_success(conn, doc_id, claimed_attempts=claimed.attempts, **held)
    assert apply_decision(conn, doc_id, decision, "sam", None, None, datetime.now(UTC))
    before = _row(conn, doc_id)
    assert before.review_state == {"approve": "approved", "reject": "rejected"}[decision]
    for state in ("not_needed", "pending_review"):
        with pytest.raises(repo.LostClaim):
            again = _success_args(review_state=state)
            repo.save_success(conn, doc_id, claimed_attempts=claimed.attempts, **again)
    assert _row(conn, doc_id) == before


def test_a_rerun_has_no_decision_left_to_overwrite(conn: Connection) -> None:
    doc_id = _add(conn)
    repo.claim_next(conn, 900, 3)
    held = _success_args(review_state="pending_review")
    repo.save_success(conn, doc_id, claimed_attempts=1, **held)
    assert apply_decision(conn, doc_id, "rerun", "sam", None, None, datetime.now(UTC))
    assert repo.claim_next(conn, 900, 3) is not None
    assert (_row(conn, doc_id).status, _row(conn, doc_id).review_state) == (
        "processing",
        "not_needed",
    )
    # While it is processing, nobody can decide on it.
    for decision in ("approve", "reject"):
        assert not apply_decision(conn, doc_id, decision, "sam", None, None, datetime.now(UTC))


def test_expired_lock_at_max_attempts_fails_and_is_not_returned(conn: Connection) -> None:
    dead = _add(conn, status="processing", attempts=3, locked_until=text("now() - interval '1 s'"))
    live = _add(conn, asx_announcement_id="33333333")
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None and claimed.id == live
    row = _row(conn, dead)
    assert row.status == "failed"
    assert row.last_error == "lock_expired"
    assert row.locked_until is None
    assert repo.claim_next(conn, 900, 3) is None


def test_set_file_path(conn: Connection) -> None:
    doc_id = _add(conn)
    repo.set_file_path(conn, doc_id, Path("processed/x.pdf"))
    assert _row(conn, doc_id).file_path == str(Path("processed/x.pdf"))


def test_claim_skips_excluded_rows(conn: Connection) -> None:
    first = _add(conn, created_at=text("now() - interval '1 hour'"))
    second = _add(conn)
    claimed = repo.claim_next(conn, 900, 3, exclude={first})
    assert claimed is not None and claimed.id == second
    assert _row(conn, first).status == "pending"
    assert repo.claim_next(conn, 900, 3, exclude={first, second}) is None


def test_claim_only_takes_the_named_row(conn: Connection) -> None:
    _add(conn, created_at=text("now() - interval '1 hour'"))
    wanted = _add(conn)
    claimed = repo.claim_next(conn, 900, 3, only=wanted)
    assert claimed is not None and claimed.id == wanted
    assert repo.claim_next(conn, 900, 3, only=wanted) is None  # now processing, lock live


def test_mark_duplicate_of_success(conn: Connection) -> None:
    sha = "c" * 64
    original = _add(conn, status="success", content_sha256=sha)
    doc_id = _add(conn, content_sha256=sha, asx_announcement_id="44444444")
    claimed = repo.claim_next(conn, 900, 3, only=doc_id)
    assert claimed is not None
    repo.mark_duplicate_of_success(
        conn,
        doc_id,
        claimed_attempts=claimed.attempts,
        duplicate_of=original,
        file_path=Path("processed/d.pdf"),
    )
    row = _row(conn, doc_id)
    assert row.status == "duplicate"
    assert row.duplicate_of == original
    assert row.file_path == str(Path("processed/d.pdf"))
    assert row.locked_until is None
    assert row.completed_at is not None
    assert row.asx_announcement_id == "44444444"  # kept: it names this announcement


def test_mark_duplicate_after_reclaim_raises_lost_claim(conn: Connection) -> None:
    original = _add(conn, status="success")
    doc_id = _add(conn)
    claimed = repo.claim_next(conn, 900, 3, only=doc_id)
    assert claimed is not None
    with pytest.raises(repo.LostClaim):
        repo.mark_duplicate_of_success(
            conn,
            doc_id,
            claimed_attempts=claimed.attempts + 1,
            duplicate_of=original,
            file_path=Path("processed/d.pdf"),
        )
    assert _row(conn, doc_id).status == "processing"


def test_reset_for_retry_keeps_file_where_it_is(conn: Connection) -> None:
    doc_id = _add(
        conn,
        status="failed",
        attempts=3,
        last_error="timeout",
        file_path="failed/x_a.pdf",
        completed_at=text("now()"),
    )
    assert repo.reset_for_retry(conn, doc_id)
    row = _row(conn, doc_id)
    assert row.status == "pending"
    assert row.attempts == 0
    assert row.last_error is None
    assert row.completed_at is None
    assert row.file_path == "failed/x_a.pdf"
    assert not repo.reset_for_retry(conn, doc_id)  # only failed rows


def test_terminal_rows_in_folder(conn: Connection) -> None:
    folder = Path("in")
    stuck = _add(conn, status="failed", file_path=str(folder / "a.pdf"))
    _add(conn, status="pending", file_path=str(folder / "b.pdf"))
    _add(conn, status="failed", file_path=str(Path("failed") / "c.pdf"))
    _add(conn, status="failed", file_path=str(Path("in_other") / "d.pdf"))
    rows = repo.terminal_rows_in_folder(conn, folder)
    assert [r.id for r in rows] == [stuck]


def test_renew_lock_extends_the_lock_of_the_claimed_attempt(conn: Connection) -> None:
    doc_id = _add(conn, asx_announcement_id="02791234")
    claimed = repo.claim_next(conn, 10, 3)
    assert claimed is not None

    assert repo.renew_lock(conn, doc_id, claimed.attempts, 900) is True

    left = conn.execute(
        text("select extract(epoch from locked_until - now()) from documents where id = :i"),
        {"i": doc_id},
    ).scalar_one()
    assert 890 < left <= 900


def test_renew_lock_is_refused_after_the_row_was_reclaimed(conn: Connection) -> None:
    doc_id = _add(conn, asx_announcement_id="02791234")
    first = repo.claim_next(conn, 900, 3)
    assert first is not None
    conn.execute(
        update(documents)
        .where(documents.c.id == doc_id)
        .values(locked_until=text("now() - interval '1 second'"))
    )
    second = repo.claim_next(conn, 900, 3)
    assert second is not None and second.attempts == 2

    assert repo.renew_lock(conn, doc_id, first.attempts, 900) is False
    assert repo.renew_lock(conn, doc_id, second.attempts, 900) is True


def test_renew_lock_is_refused_when_the_row_is_not_processing(conn: Connection) -> None:
    doc_id = _add(conn, asx_announcement_id="02791234")
    claimed = repo.claim_next(conn, 900, 3)
    assert claimed is not None
    repo.record_failed_attempt(conn, doc_id, "x", 3, True, claimed_attempts=claimed.attempts)
    assert repo.renew_lock(conn, doc_id, claimed.attempts, 900) is False
