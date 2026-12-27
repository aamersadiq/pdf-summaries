"""Decisions from Langfuse to Postgres, and held summaries into the queue (a spy tracer)."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, text
from structlog.testing import capture_logs
from tests.pipeline.helpers import doc_row, events

from pdfsum.db import documents as repo
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import DocStatus
from pdfsum.review import sync as sync_module
from pdfsum.review.service import REVIEW_SCORE, apply_decision, take_down
from pdfsum.review.sync import ReviewSync
from pdfsum.tracing.tracer import NoopTracer, ReviewScore

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
A, B = "a" * 32, "b" * 32


class Spy(NoopTracer):
    """A Langfuse that holds ``stored`` scores and ``items`` in its queue."""

    enabled = True

    def __init__(self, *stored: ReviewScore) -> None:
        self.stored = list(stored)
        self.items: list[str] = []
        self.calls: list[str] = []
        self.since: list[datetime] = []
        self.reads: list[list[str]] = []
        self.down = False
        self.failing: set[str] = set()
        self.lose_answers = False
        self.on_read: Callable[[], None] = lambda: None

    def review_decisions(self, trace_ids: Sequence[str]) -> list[ReviewScore] | None:
        self.calls.append("decisions")
        self.reads.append(list(trace_ids))
        if self.down or self.failing & set(trace_ids):
            return None
        found = [s for s in self.stored if s.trace_id in trace_ids]
        self.on_read()
        return found

    def review_decisions_since(self, since: datetime) -> list[ReviewScore]:
        self.calls.append("since")
        self.since.append(since)
        return [] if self.down else [s for s in self.stored if s.updated_at >= since]

    def queued_traces(self, since: datetime) -> set[str] | None:
        self.calls.append("queued")
        return None if self.down else set(self.items)

    def add_to_review_queue(self, trace_id: str) -> bool:
        self.calls.append("add")
        if self.down:
            return False
        self.items.append(trace_id)
        return not self.lose_answers


def _score(trace: str, value: str, minutes: float = 0, **kw: Any) -> ReviewScore:
    at = NOW + timedelta(minutes=minutes)
    return ReviewScore(
        score_id=kw.get("score_id", uuid4().hex),
        trace_id=trace,
        name=kw.get("name", REVIEW_SCORE),
        value=value,
        author=kw.get("author", "u1"),
        comment=kw.get("comment"),
        updated_at=at,
        source=kw.get("source", "ANNOTATION"),
        data_type=kw.get("data_type", "CATEGORICAL"),
        subject=kw.get("subject", "trace"),
    )


def _held(
    engine: Engine, trace: str | None = A, *, model: str = "m", age: str = "1 hour", queued: bool
) -> UUID:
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
                "update documents set review_state = 'pending_review', needs_review = true,"
                " langfuse_trace_id = :t, model = :m, started_at = now() - cast(:a as interval),"
                " completed_at = now() - cast(:a as interval),"
                " review_queued_at = case when :q then now() end where id = :i"
            ),
            {"t": trace, "m": model, "a": age, "q": queued, "i": doc_id},
        )
    return doc_id


def _state(engine: Engine, doc_id: UUID) -> tuple[str, bool]:
    row = doc_row(engine, doc_id)
    return str(row["review_state"]), row["is_published"]


HELD = ("pending_review", False)


# --- decisions ---


def test_sync_applies_approve(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    score = _score(A, "approve", comment="fine")
    assert ReviewSync(db, Spy(score)).run() == 1
    row = doc_row(db, doc_id)
    assert row["is_published"] is True and row["review_state"] == "approved"
    assert (row["reviewed_by"], row["review_note"]) == ("Langfuse user u1", "fine")
    assert row["review_decision_score_id"] == score.score_id
    assert row["reviewed_at"] == score.updated_at


@pytest.mark.parametrize(
    ("value", "status", "state"),
    [("reject", "success", "rejected"), ("rerun", "pending", "not_needed")],
)
def test_sync_applies_reject_and_rerun(db: Engine, value: str, status: str, state: str) -> None:
    doc_id = _held(db, queued=True)
    assert ReviewSync(db, Spy(_score(A, value))).run() == 1
    row = doc_row(db, doc_id)
    assert (row["status"], row["review_state"]) == (status, state)
    assert row["is_published"] is False and row["reviewed_by"] == "Langfuse user u1"


@pytest.mark.parametrize("newest_first", [True, False])
@pytest.mark.parametrize(
    ("older", "newer", "state"),
    [("reject", "rerun", "not_needed"), ("rerun", "reject", "rejected")],
)
def test_the_newest_of_reject_and_rerun_wins(
    db: Engine, older: str, newer: str, state: str, newest_first: bool
) -> None:
    doc_id = _held(db, queued=True)
    scores = [_score(A, older, 0), _score(A, newer, 1)]
    if newest_first:
        scores.reverse()
    with capture_logs() as logs:
        assert ReviewSync(db, Spy(*scores)).run() == 1
    assert _state(db, doc_id) == (state, False)
    (ignored,) = events(logs, "review_score_ignored")
    assert (ignored["reason"], ignored["value"]) == ("superseded", older)


@pytest.mark.parametrize("ids", [("a", "z"), ("z", "a")])
def test_a_tie_prefers_reject(db: Engine, ids: tuple[str, str]) -> None:
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "rerun", score_id=ids[0]), _score(A, "reject", score_id=ids[1]))
    assert ReviewSync(db, spy).run() == 1
    assert _state(db, doc_id) == ("rejected", False)


@pytest.mark.parametrize("minutes", [(0, 1), (1, 0), (0, 0)])
@pytest.mark.parametrize("other", ["reject", "rerun", "maybe", ""])
def test_an_approve_that_another_score_contradicts_holds_the_summary(
    db: Engine, other: str, minutes: tuple[int, int]
) -> None:
    """R66: nothing is applied, neither the approve nor the other, and it is logged once."""
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "approve", minutes[0]), _score(A, other, minutes[1], author="u2"))
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == HELD
    (entry,) = events(logs, "review_decisions_conflict")
    assert entry["document_id"] == str(doc_id)
    assert sorted(entry["values"]) == sorted(["approve", other])

    spy.stored.pop()  # the other one is taken back
    assert sync.run() == 1
    assert _state(db, doc_id) == ("approved", True)


def test_two_approves_publish(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "approve", 0), _score(A, "approve", 1, author="u2"))
    assert ReviewSync(db, spy).run() == 1
    row = doc_row(db, doc_id)
    assert row["is_published"] is True and row["reviewed_by"] == "Langfuse user u2"


@pytest.mark.parametrize(
    ("first", "then", "state"),
    [("approve", "reject", ("rejected", False)), ("reject", "approve", ("approved", True))],
)
def test_one_edited_score_is_one_decision(
    db: Engine, first: str, then: str, state: tuple[str, bool]
) -> None:
    """Langfuse keeps the id of an edited score: only its last value exists."""
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, first, 0, score_id="s"))
    spy.stored = [_score(A, then, 1, score_id="s")]
    assert ReviewSync(db, spy).run() == 1
    assert _state(db, doc_id) == state


@pytest.mark.parametrize("newest_first", [True, False])
def test_two_versions_of_one_score_are_still_one_decision(db: Engine, newest_first: bool) -> None:
    """A Langfuse set to skip its de-duplication can list an edited score twice."""
    doc_id = _held(db, queued=True)
    versions = [_score(A, "approve", 0, score_id="s"), _score(A, "reject", 1, score_id="s")]
    if newest_first:
        versions.reverse()
    assert ReviewSync(db, Spy(*versions)).run() == 1
    assert _state(db, doc_id) == ("rejected", False)


@pytest.mark.parametrize(
    "kind",
    [
        {"source": "API"},
        {"source": "EVAL"},
        {"data_type": "TEXT"},
        {"data_type": "NUMERIC"},
        {"subject": "observation"},
        {"subject": "session"},
        {"subject": ""},
    ],
)
def test_only_a_reviewers_own_score_on_the_trace_counts(db: Engine, kind: dict[str, str]) -> None:
    """R67: a script, a judge or a score on one step can neither publish nor block."""
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "approve", 1, **kind))
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == HELD
    assert [e["reason"] for e in events(logs, "review_score_ignored")] == ["not_a_reviewers_score"]
    spy.stored.append(_score(A, "reject", 0))
    assert sync.run() == 1
    assert _state(db, doc_id) == ("rejected", False)


def test_api_scores_count_only_when_the_constructor_says_so(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "approve", source="API", author=""))
    assert ReviewSync(db, spy, accept_api_scores=True).run() == 1
    assert doc_row(db, doc_id)["reviewed_by"] == "Langfuse API"


def test_an_edit_after_a_refusal_is_a_new_decision(db: Engine) -> None:
    """Langfuse keeps the id of an edited score."""
    doc_id = _held(db, model="fake", queued=True)
    spy = Spy(_score(A, "approve", 0, score_id="s"))
    sync = ReviewSync(db, spy)
    assert sync.run() == 0
    spy.stored = [_score(A, "reject", 5, score_id="s")]
    assert sync.run() == 1
    assert _state(db, doc_id) == ("rejected", False)


def test_a_later_decision_after_one_was_applied_is_logged_once_and_ignored(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    _held(db, B, queued=True)  # something else is still held
    spy = Spy(_score(A, "approve", 0))
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        assert sync.run() == 1
        assert sync.run() == 0
    assert events(logs, "review_score_ignored") == []  # the applied one is not "ignored"
    spy.stored.append(_score(A, "reject", 1))
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == ("approved", True)
    assert [e["reason"] for e in events(logs, "review_score_ignored")] == ["already_decided"]


def test_sync_ignores_unknown_trace(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    sync = ReviewSync(db, Spy(_score("c" * 32, "approve"), _score("", "approve")))
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == HELD
    assert [e["reason"] for e in events(logs, "review_score_ignored")] == ["unknown_trace"] * 2


@pytest.mark.parametrize("value", ["", " ", "maybe", "Approve", "approve ", "1.0", "True"])
def test_only_valid_values_decide(db: Engine, value: str) -> None:
    doc_id = _held(db, queued=True)
    sync = ReviewSync(db, Spy(_score(A, value)))
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == HELD
    assert [e["reason"] for e in events(logs, "review_score_ignored")] == ["invalid_value"]


def test_a_score_with_another_name_is_ignored(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    with capture_logs() as logs:
        assert ReviewSync(db, Spy(_score(A, "approve", name="opinion"))).run() == 0
    assert _state(db, doc_id) == HELD
    assert [e["reason"] for e in events(logs, "review_score_ignored")] == ["other_name"]


def test_a_rerun_between_lookup_and_apply_publishes_nothing(db: Engine) -> None:
    """R60: the reviewer approved the old summary; the row now holds one nobody has seen."""
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "approve"))

    def rerun_lands() -> None:
        with db.begin() as c:
            c.execute(text("update documents set langfuse_trace_id = :t"), {"t": B})

    spy.on_read = rerun_lands
    with capture_logs() as logs:
        assert ReviewSync(db, spy).run() == 0
    assert _state(db, doc_id) == HELD
    assert [e["reason"] for e in events(logs, "review_decision_ignored")] == ["trace_not_current"]


def test_decisions_made_while_the_worker_was_down_are_applied(db: Engine) -> None:
    """R61: nothing depends on when this process started, or on Langfuse's clock."""
    doc_id = _held(db, age="40 days", queued=True)
    _held(db, B, age="1 hour", queued=True)
    old = _score(A, "approve", -60 * 24 * 45)  # a clock that is five days behind
    spy = Spy(old)
    assert ReviewSync(db, spy).run() == 1
    assert _state(db, doc_id) == ("approved", True)
    (since,) = spy.since  # from the oldest held row, with a margin for clocks
    assert NOW - timedelta(days=42) < since < NOW - timedelta(days=40, hours=1)


def test_nothing_held_means_no_api_call(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    with db.begin() as c:
        assert apply_decision(c, doc_id, "reject", "ann", None, None, NOW)
    spy = Spy(_score(A, "approve"))
    assert ReviewSync(db, spy).run() == 0
    assert spy.calls == []


def test_every_held_row_gets_its_turn(db: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_module, "TRACES_PER_READ", 1)
    monkeypatch.setattr(sync_module, "READS_PER_PASS", 2)
    traces = [f"{n:032x}" for n in range(1, 6)]
    for trace in traces:
        _held(db, trace, queued=True)
    spy = Spy()
    sync = ReviewSync(db, spy)
    for _ in range(3):
        sync.run()
    assert len(spy.reads) == 6  # two per pass
    assert {t for read in spy.reads for t in read} == set(traces)


def _groups(db: Engine, monkeypatch: pytest.MonkeyPatch, count: int) -> list[str]:
    """``count`` held rows, each its own read. The first is the oldest."""
    monkeypatch.setattr(sync_module, "TRACES_PER_READ", 1)
    traces = [f"{n:032x}" for n in range(1, count + 1)]
    for n, trace in enumerate(traces):
        _held(db, trace, age=f"{count - n} hours", queued=True)
    return traces


def test_a_group_that_always_fails_does_not_block_the_others(
    db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    traces = _groups(db, monkeypatch, 3)
    unqueued = _held(db, B, age="1 minute", queued=False)
    spy = Spy(*(_score(t, "approve") for t in traces))
    spy.failing = {traces[0]}
    sync = ReviewSync(db, spy)
    sync.run()
    assert spy.items == [B]  # one failed read does not keep rows out of the queue
    assert doc_row(db, unqueued)["review_queued_at"] is not None
    assert sync.run() + sync.run() == 2


def test_slow_reads_still_reach_every_group(db: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    traces = _groups(db, monkeypatch, 4)
    spy = Spy(*(_score(t, "approve") for t in traces[1:]))
    now = [0.0]
    monkeypatch.setattr("pdfsum.review.sync.time.monotonic", lambda: now[0])

    def slow() -> None:
        now[0] += sync_module.HALF_PASS_SECONDS + 1

    spy.on_read = slow
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        applied = [sync.run() for _ in range(5)]
    assert sum(applied) == 3
    out_of_time = events(logs, "review_sync_out_of_time")
    assert out_of_time and out_of_time[0]["step"] == "decisions"


def test_adds_that_fail_go_to_the_back(db: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    _held(db, A, age="2 hours", queued=False)
    good = _held(db, B, queued=False)
    now = [0.0]
    monkeypatch.setattr("pdfsum.review.sync.time.monotonic", lambda: now[0])

    class Hangs(Spy):
        def add_to_review_queue(self, trace_id: str) -> bool:
            if trace_id == A:
                now[0] += sync_module.HALF_PASS_SECONDS + 1
                return False
            return super().add_to_review_queue(trace_id)

    sync = ReviewSync(db, Hangs())
    sync.run()
    assert doc_row(db, good)["review_queued_at"] is None
    sync.run()
    assert doc_row(db, good)["review_queued_at"] is not None


def test_a_pass_makes_no_call_once_the_worker_stops(db: Engine) -> None:
    _held(db, queued=True)
    _held(db, B, queued=False)
    spy = Spy()
    with capture_logs() as logs:
        assert ReviewSync(db, spy, keep_going=lambda: False).run() == 0
    assert spy.calls == [] and logs == []


def test_sync_survives_tracer_error(db: Engine) -> None:
    doc_id = _held(db, queued=False)

    class Raising(Spy):
        def review_decisions(self, trace_ids: Sequence[str]) -> list[ReviewScore] | None:
            raise RuntimeError("bug")

        def queued_traces(self, since: datetime) -> set[str] | None:
            raise RuntimeError("bug")

        def add_to_review_queue(self, trace_id: str) -> bool:
            raise RuntimeError("bug")

    sync = ReviewSync(db, Raising(_score(A, "approve")))
    with capture_logs() as logs:
        assert sync.run() == 0
        sync.queue(doc_id)
    assert _state(db, doc_id) == HELD
    assert len(events(logs, "review_sync_failed")) == 3
    assert all(e["log_level"] == "warning" for e in logs)


def test_an_outage_costs_one_call_in_each_half(db: Engine) -> None:
    doc_id = _held(db, queued=False)
    spy = Spy(_score(A, "approve"))
    spy.down = True
    assert ReviewSync(db, spy).run() == 0
    assert spy.calls == ["decisions", "queued"]
    assert _state(db, doc_id) == HELD


def test_one_bad_decision_does_not_stop_the_others(
    db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _held(db, age="2 hours", queued=True), _held(db, B, queued=True)

    def apply(conn: Any, doc_id: UUID, *a: Any, **k: Any) -> bool:
        if doc_id == first:
            raise RuntimeError("database blip")
        return apply_decision(conn, doc_id, *a, **k)

    monkeypatch.setattr(sync_module, "apply_decision", apply)
    sync = ReviewSync(db, Spy(_score(A, "approve"), _score(B, "approve")))
    with capture_logs() as logs:
        assert sync.run() == 1
    assert _state(db, second) == ("approved", True) and _state(db, first) == HELD
    assert events(logs, "review_sync_failed")
    monkeypatch.undo()
    assert sync.run() == 1  # not lost: tried again
    assert _state(db, first) == ("approved", True)


def test_fake_output_is_not_published_from_langfuse(db: Engine) -> None:
    doc_id = _held(db, model="fake", queued=True)
    spy = Spy(_score(A, "approve"))
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == HELD
    assert [e["reason"] for e in events(logs, "review_decision_ignored")] == ["fake_summary"]
    spy.stored = [_score(A, "reject", 1)]
    assert sync.run() == 1
    assert _state(db, doc_id) == ("rejected", False)


def test_only_one_worker_syncs_at_a_time(db: Engine) -> None:
    doc_id = _held(db, queued=False)
    other = Spy(_score(A, "approve"))
    spy = Spy()
    spy.on_read = lambda: applied.append(ReviewSync(db, other).run())
    applied: list[int] = []
    ReviewSync(db, spy).run()
    assert applied == [0] and other.calls == []
    assert _state(db, doc_id) == HELD


def _lock_is_free(engine: Engine) -> bool:
    with engine.begin() as c:
        return bool(
            c.execute(
                text("select pg_try_advisory_xact_lock(:k)"), {"k": sync_module.ADVISORY_LOCK}
            ).scalar_one()
        )


def test_no_transaction_is_open_during_a_call_and_the_lock_is_given_back(
    db: Engine, pg_url: str
) -> None:
    _held(db, queued=True)
    other = make_engine(pg_url)
    seen: list[tuple[int, bool]] = []

    def look() -> None:
        with other.connect() as c:
            open_ones = c.execute(
                text("select count(*) from pg_stat_activity where state = 'idle in transaction'")
            ).scalar_one()
        seen.append((open_ones, _lock_is_free(other)))
        if len(seen) == 2:
            raise KeyboardInterrupt  # not caught by the sync: the lock must still go

    spy = Spy()
    spy.on_read = look
    sync = ReviewSync(db, spy)
    try:
        sync.run()
        assert _lock_is_free(other)
        with pytest.raises(KeyboardInterrupt):
            sync.run()
        assert seen == [(0, False)] * 2
        assert _lock_is_free(other)
    finally:
        other.dispose()


# --- the queue ---


def test_a_held_row_is_queued_and_recorded(db: Engine) -> None:
    doc_id = _held(db, age="0 seconds", queued=False)
    spy = Spy()
    sync = ReviewSync(db, spy)
    sync.queue(doc_id)
    sync.queue(doc_id)
    assert spy.items == [A]
    assert doc_row(db, doc_id)["review_queued_at"] is not None


def test_held_rows_not_queued_are_retried(db: Engine) -> None:
    doc_id = _held(db, queued=False)
    spy = Spy()
    spy.down = True
    sync = ReviewSync(db, spy)
    sync.queue(doc_id)
    sync.run()
    assert doc_row(db, doc_id)["review_queued_at"] is None
    spy.down = False
    sync.run()
    sync.run()
    assert spy.items == [A] and doc_row(db, doc_id)["review_queued_at"] is not None


def test_an_add_whose_answer_was_lost_is_not_repeated(db: Engine) -> None:
    doc_id = _held(db, queued=False)
    spy = Spy()
    spy.lose_answers = True
    sync = ReviewSync(db, spy)
    sync.queue(doc_id)
    assert doc_row(db, doc_id)["review_queued_at"] is None
    sync.run()
    assert spy.items == [A] and doc_row(db, doc_id)["review_queued_at"] is not None


def test_a_row_just_saved_is_left_to_the_first_add(db: Engine) -> None:
    """That add may still be on its way (here or in `pdfsum process`)."""
    _held(db, age="5 seconds", queued=False)
    spy = Spy()
    ReviewSync(db, spy).run()
    assert spy.items == []


def test_one_row_that_cannot_be_added_does_not_block_the_next(db: Engine) -> None:
    _held(db, A, age="2 hours", queued=False)
    good = _held(db, B, queued=False)

    class Picky(Spy):
        def add_to_review_queue(self, trace_id: str) -> bool:
            return trace_id != A and super().add_to_review_queue(trace_id)

    ReviewSync(db, Picky()).run()
    assert doc_row(db, good)["review_queued_at"] is not None


def test_a_held_row_without_a_trace_is_logged_once(db: Engine) -> None:
    doc_id = _held(db, None, queued=False)
    spy = Spy()
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        sync.queue(doc_id)
        sync.run()
        sync.run()
    assert spy.calls == []
    (entry,) = events(logs, "review_not_queued")
    assert entry["document_id"] == str(doc_id) and entry["reason"] == "no_trace"


def test_a_claim_clears_the_queued_time(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    with db.begin() as c:
        c.execute(text("update documents set asx_announcement_id = '02791234'"))
        assert apply_decision(c, doc_id, "rerun", "ann", None, None, NOW)
        assert repo.claim_next(c, 60, 3) is not None
    assert doc_row(db, doc_id)["review_queued_at"] is None


def test_marking_is_tied_to_the_trace(db: Engine) -> None:
    doc_id = _held(db, B, queued=False)
    with db.begin() as c:
        repo.mark_review_queued(c, doc_id, A)
    assert doc_row(db, doc_id)["review_queued_at"] is None


def test_tracing_off_does_nothing(db: Engine) -> None:
    doc_id = _held(db, queued=False)
    with capture_logs() as logs:
        sync = ReviewSync(db, NoopTracer())
        sync.queue(doc_id)
        assert sync.run() == 0
    assert logs == []


# --- decisions made before the hold ---


def _held_now(engine: Engine) -> UUID:
    """A summary held at NOW, after it had been published for a while."""
    doc_id = _held(engine, queued=False)
    with engine.begin() as c:
        c.execute(text("update documents set held_at = :t where id = :i"), {"t": NOW, "i": doc_id})
    return doc_id


@pytest.mark.parametrize("value", ["approve", "reject", "rerun"])
def test_a_decision_made_before_the_hold_is_ignored_and_logged_once(db: Engine, value: str) -> None:
    doc_id = _held_now(db)
    spy = Spy(_score(A, value, -1))
    sync = ReviewSync(db, spy)
    with capture_logs() as logs:
        assert sync.run() == sync.run() == 0
    assert _state(db, doc_id) == HELD and spy.items == [A]
    assert [e["reason"] for e in logs if "ignored" in e["event"]] == ["decided_before_hold"]


def test_it_is_logged_even_if_it_was_logged_before_the_hold(db: Engine) -> None:
    doc_id = _held_now(db)
    _held(db, B, queued=True)  # something is held, so recent scores are read
    with db.begin() as c:
        c.execute(
            text("update documents set review_state = 'not_needed' where id = :i"), {"i": doc_id}
        )
    sync = ReviewSync(db, Spy(_score(A, "approve", -1)))
    with capture_logs() as logs:
        sync.run()
        with db.begin() as c:
            c.execute(
                text("update documents set review_state = 'pending_review' where id = :i"),
                {"i": doc_id},
            )
        sync.run()
    reasons = [e["reason"] for e in events(logs, "review_score_ignored")]
    assert reasons == ["already_decided", "decided_before_hold"]


@pytest.mark.parametrize(
    ("old", "new", "state"),
    [
        ("approve", "approve", ("approved", True)),
        ("approve", "reject", ("rejected", False)),
        ("approve", "rerun", ("not_needed", False)),
        ("reject", "rerun", ("not_needed", False)),
        # An approve publishes, so any score that disagrees keeps the summary held.
        ("reject", "approve", HELD),
        ("rerun", "approve", HELD),
        ("maybe", "approve", HELD),
    ],
)
def test_an_old_score_does_not_stop_a_new_decision_unless_it_contradicts_an_approve(
    db: Engine, old: str, new: str, state: tuple[str, bool]
) -> None:
    doc_id = _held_now(db)
    spy = Spy(_score(A, old, -1), _score(A, new, 1, author="u2"))
    with capture_logs() as logs:
        assert ReviewSync(db, spy).run() == (state != HELD)
    assert _state(db, doc_id) == state
    assert bool(events(logs, "review_decisions_conflict")) is (state == HELD)
    if state != HELD:
        assert doc_row(db, doc_id)["reviewed_by"] == "Langfuse user u2"


def test_an_old_score_that_is_edited_after_the_hold_counts(db: Engine) -> None:
    doc_id = _held_now(db)
    spy = Spy(_score(A, "approve", -1, score_id="s"))
    sync = ReviewSync(db, spy)
    assert sync.run() == 0
    spy.stored = [_score(A, "approve", 1, score_id="s")]
    assert sync.run() == 1
    assert _state(db, doc_id) == ("approved", True)


def test_a_summary_reviewed_before_joins_the_queue_again_when_taken_down(db: Engine) -> None:
    doc_id = _held(db, queued=True)
    spy = Spy(_score(A, "approve", -30))
    sync = ReviewSync(db, spy)
    assert sync.run() == 1
    with db.begin() as c:
        assert take_down(c, doc_id, "ann", "wrong")
    assert sync.run() == 0  # the old approval does not publish it again
    assert spy.items == [A]
    row = doc_row(db, doc_id)
    assert row["is_published"] is False and row["review_queued_at"] is not None
