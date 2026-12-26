"""The online judge: which summaries are graded, and what a grade changes."""

import random
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import Engine, event, select, text
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_scanned_pdf, make_text_pdf
from tests.pipeline.helpers import all_rows, events
from tests.tracing.helpers import MODEL, ROOT, SOURCE, Broken, Recorder, meta, result
from typer.testing import CliRunner

from pdfsum.cli import app
from pdfsum.config import Settings
from pdfsum.db.evals import save_grade
from pdfsum.db.schema import eval_results, llm_calls
from pdfsum.evals import online
from pdfsum.evals.judge import Faithfulness
from pdfsum.evals.online import (
    RETRY_DELAYS,
    Judge,
    judge_lock_seconds,
    make_judge,
    should_judge,
)
from pdfsum.llm.base import (
    CallMeta,
    CallStopped,
    LLMResult,
    PermanentLLMError,
    SchemaError,
    T,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline.worker import LLMSummariser, Worker, fake_summarise
from pdfsum.review.service import Decision, apply_decision
from pdfsum.tracing.langfuse_tracer import LangfuseTracer
from pdfsum.tracing.tracer import NoopHandle, NoopTracer, ReviewScore, Tracer

integration = pytest.mark.integration

JUDGE = "claude-opus-5-5"
TRACE = "a" * 32
BAD = ["Revenue was $99m.", "Profit was $1m.", "No dividend."]
CLAIM = "The dividend was cut."
type Script = Sequence[BaseModel | LLMResult[Any] | Exception]


# --- which summaries ---


def test_sample_rate_respected() -> None:
    rng = random.Random(7)
    chosen = sum(should_judge(rng, 0.05, "pass") for _ in range(1000))
    assert 40 <= chosen <= 60


def test_unverifiable_always_judged() -> None:
    assert should_judge(random.Random(1), 0.0, "unverifiable") is True


class _Extreme(random.Random):
    """The two ends of what ``random()`` can return."""

    def __init__(self, value: float) -> None:
        super().__init__()
        self.value = value

    def random(self) -> float:
        return self.value


def test_rates_zero_and_one_are_exact() -> None:
    for draw in (0.0, 1 - 2**-53):
        assert should_judge(_Extreme(draw), 0.0, "pass") is False
        assert should_judge(_Extreme(draw), 1.0, "pass") is True


def test_the_lock_covers_the_size_check_and_the_call() -> None:
    """Each of the two requests may take LLM_TIMEOUT_SECONDS plus the 5 s connect timeout."""
    for timeout, ttl in ((600, 900), (864, 900), (10, 900)):
        settings = Settings(_env_file=None, llm_timeout_seconds=timeout, lock_ttl_seconds=ttl)
        assert judge_lock_seconds(settings) > 2 * (timeout + 5)
        assert judge_lock_seconds(settings) >= ttl


def test_the_fake_provider_has_no_judge() -> None:
    assert make_judge(Settings(_env_file=None, llm_provider="fake")) is None
    judge = make_judge(Settings(_env_file=None, llm_provider="ollama", ollama_judge_model="j"))
    assert judge is not None and judge.model == "j"


# --- helpers ---


class JudgeClient(FakeLLMClient):
    """A scripted judge. ``during`` runs while the model is "thinking"."""

    def __init__(self, script: Script, during: Callable[[], None] | None = None, **kw: Any) -> None:
        super().__init__(script, **kw)
        self.during = during

    def generate(self, **kw: Any) -> LLMResult[T]:
        if self.during is not None:
            self.during()
        return super().generate(**kw)


class Spy(NoopTracer):
    """A Langfuse that works. It checks that a score is only sent once Postgres has the grade."""

    enabled = True

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.scores: list[tuple[str, Any, Any]] = []
        self.items: list[str] = []

    def document_trace(self, **_k: Any) -> Any:
        handle = NoopHandle()
        handle.trace_id = TRACE
        return nullcontext(handle)

    def score(self, *, trace_id: str, name: str, value: Any, comment: str | None = None) -> None:
        if name != "faithfulness":
            return
        assert len(_grades(self.engine)) == 1
        self.scores.append((trace_id, value, comment))

    def add_to_review_queue(self, trace_id: str) -> bool:
        self.items.append(trace_id)
        return True

    def queued_traces(self, since: datetime) -> set[str] | None:
        return set(self.items)

    def review_decisions(self, trace_ids: Any) -> Any:
        return []


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    folders.tone_denylist_file = ROOT / "config" / "tone_denylist.txt"
    folders.judge_sample_rate = 1.0
    return folders


def _grade(score: int = 5, claims: list[str] | None = None) -> LLMResult[Faithfulness]:
    parsed = Faithfulness(
        faithfulness=score, unsupported_claims=claims or [], tone_issues=[], notes="checked"
    )
    return LLMResult(
        parsed=parsed,
        raw=parsed.model_dump_json(),
        usage=Usage(2000, 100, 0),
        latency_ms=700,
        model=JUDGE,
        provider="anthropic",
        request_id="req_judge",
    )


LOW = _grade(2, [CLAIM])
COST = Decimal("0.010000")  # 2000 in * $4 + 100 out * $20 per million


def _judge(client: FakeLLMClient) -> Judge:
    prices = load_prices(ROOT / "config" / "prices.yaml")
    return Judge(client, JUDGE, prices, random.Random(1))


def _worker(
    settings: Settings,
    db: Engine,
    judge: FakeLLMClient | None,
    summaries: Script | None = None,
    tracer: Tracer | None = None,
) -> Worker:
    prices = load_prices(ROOT / "config" / "prices.yaml")
    client = FakeLLMClient(summaries if summaries is not None else [result()])
    summariser = LLMSummariser(settings, client, MODEL, prices)
    return Worker(settings, db, summariser, tracer, judge=None if judge is None else _judge(judge))


def _drop(settings: Settings, asx_id: str = "02791234", content: str = SOURCE) -> Path:
    return make_text_pdf(settings.input_dir / f"BHP_{asx_id}.pdf", [content])


def _summarise(worker: Worker) -> None:
    worker.tick()  # the first scan only notes the file
    assert worker.tick() == 1


def _set(db: Engine, values: str) -> None:
    with db.begin() as c:
        c.execute(text(f"update documents set {values}"))


def _judge_now(worker: Worker, db: Engine) -> None:
    """One more turn of the loop, a minute after the save, when the judging is due."""
    _set(
        db,
        "judge_after = now(), completed_at = completed_at - interval '1 minute'"
        " where judge_after is not null",
    )
    worker.tick()


def _grades(db: Engine) -> list[Any]:
    with db.connect() as c:
        return list(
            c.execute(
                select(eval_results)
                .where(eval_results.c.check_name == "faithfulness")
                .order_by(eval_results.c.created_at)
            )
        )


def _judge_calls(db: Engine) -> list[Any]:
    with db.connect() as c:
        return list(
            c.execute(
                select(llm_calls)
                .where(llm_calls.c.kind == "judge")
                .order_by(llm_calls.c.created_at)
            )
        )


def _one(db: Engine) -> Any:
    (row,) = all_rows(db)
    return row


# --- the decision is saved with the summary ---


@integration
@pytest.mark.parametrize("rate", [0.0, 1.0])
def test_the_decision_is_stored_with_the_summary(db: Engine, real: Settings, rate: float) -> None:
    real.judge_sample_rate = rate
    _drop(real)
    _summarise(_worker(real, db, FakeLLMClient([])))
    row = _one(db)
    assert (row["judge_after"] is not None) is (rate == 1.0)
    assert row["judge_attempts"] == 0


@integration
def test_a_scanned_pdf_is_judged_whatever_the_rate(db: Engine, real: Settings) -> None:
    real.judge_sample_rate = 0.0
    make_scanned_pdf(real.input_dir / "BHP_02791234.pdf", 1)
    _summarise(_worker(real, db, FakeLLMClient([])))
    assert _one(db)["judge_after"] is not None


@integration
def test_a_fake_summary_is_never_judged(db: Engine, real: Settings) -> None:
    client = FakeLLMClient([])
    _drop(real)
    worker = _worker(real, db, client)
    worker.summarise = fake_summarise
    _summarise(worker)
    worker.tick()
    assert _one(db)["judge_after"] is None and client.calls == []


@integration
def test_a_summary_just_saved_waits_until_its_file_has_moved(db: Engine, real: Settings) -> None:
    """Another worker could look for the PDF between the save and the move."""
    _drop(real)
    client = FakeLLMClient([_grade()])
    worker = _worker(real, db, client)
    _summarise(worker)
    worker.tick()
    assert client.calls == []


# --- grades ---


@integration
def test_low_score_unpublishes_and_queues(db: Engine, real: Settings) -> None:
    _drop(real)
    tracer = Spy(db)
    worker = _worker(real, db, JudgeClient([LOW]), tracer=tracer)
    _summarise(worker)
    assert _one(db)["is_published"] is True and tracer.items == []
    before = _one(db)["total_cost_usd"]

    _judge_now(worker, db)

    row = _one(db)
    assert (row["status"], row["review_state"]) == ("success", "pending_review")
    assert row["is_published"] is False and row["needs_review"] is True
    (reason,) = row["review_reasons"]
    assert reason["check"] == "faithfulness"
    assert reason["detail"]["score"] == 2
    assert reason["detail"]["unsupported_claims"] == [CLAIM]
    assert (row["judge_after"], row["judge_attempts"]) == (None, 1)

    (grade,) = _grades(db)
    assert (grade.score, grade.passed) == (2, False)
    assert (grade.eval_run_id, grade.test_case_id) == (None, None)
    assert grade.details == {
        "status": "fail",
        "unsupported_claims": [CLAIM],
        "tone_issues": [],
        "notes": "checked",
        "judge_model": JUDGE,
        "judge_prompt_version": "v1",
    }
    (call,) = _judge_calls(db)
    assert (call.document_id, call.model, call.outcome) == (row["id"], JUDGE, "ok")
    assert (call.prompt_version, call.page_range, call.cost_usd) == ("v1", "1-1", COST)
    assert row["total_cost_usd"] == before + COST

    assert tracer.scores == [(TRACE, 2.0, f"Not supported by the PDF: {CLAIM}")]
    assert tracer.items == [TRACE] and row["review_queued_at"] is not None


@integration
@pytest.mark.parametrize(("score", "held"), [(1, True), (3, True), (4, False), (5, False)])
def test_three_or_below_holds(db: Engine, real: Settings, score: int, held: bool) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([_grade(score)]))
    _summarise(worker)
    _judge_now(worker, db)
    assert _one(db)["is_published"] is not held
    assert [(g.score, g.passed) for g in _grades(db)] == [(score, not held)]


@integration
def test_the_judge_prompt_version_is_recorded_apart_from_the_summary_s(
    db: Engine, real: Settings, tmp_path: Path
) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("summarise_v2", "judge_faithfulness_v1"):
        body = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        (prompts / f"{name.replace('faithfulness_v1', 'faithfulness_v9')}.md").write_text(
            body, encoding="utf-8"
        )
    real.prompts_dir, real.judge_prompt_version = prompts, "v9"
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([_grade()]))
    _summarise(worker)
    _judge_now(worker, db)
    assert _judge_calls(db)[0].prompt_version == "v9"
    assert _grades(db)[0].details["judge_prompt_version"] == "v9"
    assert _one(db)["prompt_version"] == "v2"


# --- a person outranks the judge ---


@integration
def test_a_held_summary_keeps_its_reasons_and_gets_the_judge_s(db: Engine, real: Settings) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([LOW]), [result(BAD)])
    _summarise(worker)
    (first,) = _one(db)["review_reasons"]
    _judge_now(worker, db)
    row = _one(db)
    assert row["review_state"] == "pending_review"
    assert row["review_reasons"][0] == first and first["check"] == "numbers"
    assert [r["check"] for r in row["review_reasons"]] == ["numbers", "faithfulness"]


@integration
@pytest.mark.parametrize(("decision", "state"), [("approve", "approved"), ("reject", "rejected")])
def test_a_decision_made_during_the_judge_call_stands(
    db: Engine, real: Settings, decision: Decision, state: str
) -> None:
    def decide() -> None:
        with db.begin() as c:
            assert apply_decision(
                c, _one(db)["id"], decision, "ann", "read it", None, datetime.now(UTC)
            )

    _drop(real)
    worker = _worker(real, db, JudgeClient([LOW], decide), [result(BAD)])
    _summarise(worker)
    with capture_logs() as logs:
        _judge_now(worker, db)
    row = _one(db)
    assert row["review_state"] == state and row["is_published"] is (state == "approved")
    assert row["reviewed_by"] == "ann" and row["needs_review"] is False
    assert [r["check"] for r in row["review_reasons"]] == ["numbers"]
    assert [(g.score, g.passed) for g in _grades(db)] == [(2, False)]
    assert events(logs, "low_grade_after_review") and row["judge_after"] is None


# --- a grade counts only for its own summary ---


@integration
@pytest.mark.parametrize("summarised_again", [False, True])
def test_a_rerun_during_the_judge_call_discards_the_grade(
    db: Engine, real: Settings, summarised_again: bool
) -> None:
    _drop(real)
    tracer = Spy(db)
    other = _worker(real, db, FakeLLMClient([]), [result()])

    def rerun() -> None:
        with db.begin() as c:
            assert apply_decision(c, _one(db)["id"], "rerun", "ann", None, None, datetime.now(UTC))
        if summarised_again:
            assert other.tick() == 1

    worker = _worker(real, db, JudgeClient([LOW], rerun), [result(BAD), result()], tracer)
    _summarise(worker)
    with capture_logs() as logs:
        _judge_now(worker, db)

    row = _one(db)
    assert _grades(db) == [] and tracer.scores == []
    assert events(logs, "judge_grade_discarded")
    assert [c.cost_usd for c in _judge_calls(db)] == [COST]  # it was paid for
    assert row["review_state"] == "not_needed" and row["review_reasons"] == []
    if summarised_again:  # the new summary's own judging still stands
        assert row["is_published"] is True and row["judge_after"] is not None
    else:
        assert row["status"] == "pending"
        assert worker.tick() == 1
        row = _one(db)
        assert row["judge_after"] is not None
    assert row["judge_attempts"] == 0


@integration
def test_a_rerun_clears_the_judging_of_the_old_summary(db: Engine, real: Settings) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([]), [result(BAD), result()])
    _summarise(worker)
    _set(db, "judge_attempts = 2")
    with db.begin() as c:
        assert apply_decision(c, _one(db)["id"], "rerun", "ann", None, None, datetime.now(UTC))
    real.judge_sample_rate = 0.0
    assert worker.tick() == 1
    row = _one(db)
    assert (row["judge_after"], row["judge_attempts"]) == (None, 0)


# --- failures ---


@integration
def test_judge_failure_leaves_document_untouched(db: Engine, real: Settings) -> None:
    _drop(real)
    errors = [TransientLLMError("the judge timed out")] * 3
    client = JudgeClient(errors)
    worker = _worker(real, db, client)
    _summarise(worker)
    before = _one(db)
    for attempt in (1, 2, 3):
        assert len(client.calls) == attempt - 1  # one try for each turn of the loop
        assert _grades(db) == []
        _judge_now(worker, db)
        assert _one(db)["judge_attempts"] == attempt
    worker.tick()
    row = _one(db)
    assert len(client.calls) == 3 and row["judge_after"] is None
    (grade,) = _grades(db)
    assert (grade.passed, grade.score) == (None, None)
    assert grade.details["status"] == "not_graded"
    assert "the judge timed out" in grade.details["reason"]
    assert len(_judge_calls(db)) == 3
    same = ("status", "review_state", "is_published", "review_reasons", "attempts", "last_error")
    assert {k: row[k] for k in same} == {k: before[k] for k in same}


@integration
def test_a_paid_answer_that_does_not_fit_is_recorded_and_tried_again(
    db: Engine, real: Settings
) -> None:
    _drop(real)
    call = CallMeta(Usage(2000, 100, 0), JUDGE, "anthropic", 700, "req_bad")
    worker = _worker(real, db, FakeLLMClient([SchemaError("{", "cut off", call=call), _grade()]))
    _summarise(worker)
    _judge_now(worker, db)
    assert _grades(db) == []
    _judge_now(worker, db)
    assert [g.passed for g in _grades(db)] == [True]
    calls = _judge_calls(db)
    assert [(c.outcome, c.cost_usd) for c in calls] == [("SchemaError", COST), ("ok", COST)]


def _too_long(db: Engine, client: JudgeClient) -> None:
    client.max_pages = 0


def _refused(db: Engine, client: JudgeClient) -> None:
    client._script[:] = [PermanentLLMError("refusal")]


def _file_gone(db: Engine, client: JudgeClient) -> None:
    Path(_one(db)["file_path"]).unlink()


@integration
@pytest.mark.parametrize(
    ("spoil", "reason", "calls"),
    [(_too_long, "too_large", 0), (_refused, "refusal", 1), (_file_gone, "file_missing", 0)],
)
def test_what_cannot_be_graded_is_recorded_at_once(
    db: Engine, real: Settings, spoil: Callable[..., None], reason: str, calls: int
) -> None:
    _drop(real)
    client = JudgeClient([_grade()])
    worker = _worker(real, db, client)
    _summarise(worker)
    spoil(db, client)
    with capture_logs() as logs:
        _judge_now(worker, db)
    (grade,) = _grades(db)
    assert grade.passed is None and grade.details["reason"] == reason
    row = _one(db)
    assert (row["judge_after"], row["is_published"]) == (None, True)
    assert len(_judge_calls(db)) == calls
    assert events(logs, "judge_not_graded")[0]["reason"] == reason


@integration
def test_a_grade_that_cannot_be_saved_is_not_a_pass(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([LOW, LOW]))
    _summarise(worker)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(online, "save_grade", boom)
        _judge_now(worker, db)
    row = _one(db)
    assert _grades(db) == [] and row["review_state"] == "not_needed"
    assert row["judge_after"] is not None and row["judge_attempts"] == 1
    assert len(_judge_calls(db)) == 1  # paid for, so on record

    _judge_now(worker, db)
    assert _one(db)["review_state"] == "pending_review"
    assert [g.passed for g in _grades(db)] == [False] and len(_judge_calls(db)) == 2


@integration
def test_a_grade_that_can_never_be_saved_ends_as_not_graded(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([LOW] * 3))
    _summarise(worker)

    def boom(conn: Any, doc_id: Any, score: int | None, *a: Any) -> None:
        if score is not None:
            raise RuntimeError("disk full")
        save_grade(conn, doc_id, score, *a)

    monkeypatch.setattr(online, "save_grade", boom)
    with capture_logs() as logs:
        for _ in range(4):
            _judge_now(worker, db)
    (grade,) = _grades(db)
    # Short, with the score: the database's own message may hold SQL and its parameters.
    assert grade.passed is None
    assert grade.details["reason"] == "not_saved: RuntimeError (the judge's score was 2)"
    assert {e["score"] for e in events(logs, "judge_result_not_saved")} == {2}
    assert _one(db)["judge_after"] is None and len(_judge_calls(db)) == 3


@integration
def test_a_database_fault_never_stops_the_loop(db: Engine, real: Settings) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([_grade()]))
    _summarise(worker)
    _set(db, "judge_after = now()")
    with db.begin() as c:
        c.execute(text("alter table documents rename column judge_attempts to hidden"))
    try:
        with capture_logs() as logs:
            worker._judge_one()
    finally:
        with db.begin() as c:
            c.execute(text("alter table documents rename column hidden to judge_attempts"))
    assert events(logs, "judge_failed")
    worker.tick()
    assert [g.passed for g in _grades(db)] == [True]


# --- restarts and several workers ---


@integration
def test_a_restart_between_save_and_judging_loses_nothing(db: Engine, real: Settings) -> None:
    _drop(real)
    _summarise(_worker(real, db, FakeLLMClient([])))
    _judge_now(_worker(real, db, FakeLLMClient([_grade()])), db)
    assert [g.passed for g in _grades(db)] == [True]


@integration
def test_a_grade_is_saved_again_before_it_is_given_up(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the last attempt too: a low grade in hand must not leave the summary published."""
    _drop(real)
    client = FakeLLMClient([LOW])
    worker = _worker(real, db, client)
    _summarise(worker)
    _set(db, "judge_attempts = 2")
    failures = [RuntimeError("connection lost")]

    def once(*a: Any) -> None:
        if failures:
            raise failures.pop()
        save_grade(*a)

    monkeypatch.setattr(online, "save_grade", once)
    _judge_now(worker, db)
    row = _one(db)
    assert (row["review_state"], row["judge_after"]) == ("pending_review", None)
    assert [g.score for g in _grades(db)] == [2]
    assert len(client.calls) == len(_judge_calls(db)) == 1


@integration
def test_a_long_reason_is_cut(db: Engine, real: Settings) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([PermanentLLMError("line one\n" + "x" * 5000)]))
    _summarise(worker)
    _judge_now(worker, db)
    reason = _grades(db)[0].details["reason"]
    assert len(reason) <= 200 and "\n" not in reason and reason.startswith("line one x")


@integration
def test_failed_attempts_are_spaced_out(db: Engine, real: Settings) -> None:
    """A few minutes of provider trouble must not use up every attempt."""
    assert RETRY_DELAYS == (timedelta(minutes=5), timedelta(minutes=30))
    _drop(real)
    client = FakeLLMClient([TransientLLMError("overloaded")] * 4)
    worker = _worker(real, db, client)
    real.max_attempts = 4
    _summarise(worker)
    for calls, minutes in ((1, 5), (2, 30), (3, 30)):  # more attempts than delays: the last
        _judge_now(worker, db)
        with db.connect() as c:
            wait = c.execute(text("select judge_after - now() from documents")).scalar_one()
        assert timedelta(0) <= timedelta(minutes=minutes) - wait < timedelta(seconds=30)
        _set(db, "judge_after = judge_after - interval '4 minutes'")
        worker.tick()
        assert len(client.calls) == calls  # not due yet
    _judge_now(worker, db)
    assert _one(db)["judge_after"] is None and len(_grades(db)) == 1


class _Killed(BaseException):
    """The process dies: nothing after the model call runs."""


@integration
def test_a_crash_counts_as_an_attempt_and_the_third_is_the_last(db: Engine, real: Settings) -> None:
    def die() -> None:
        raise _Killed

    _drop(real)
    client = JudgeClient([_grade()], die)
    worker = _worker(real, db, client)
    _summarise(worker)
    for attempt in (1, 2, 3):
        with pytest.raises(_Killed):
            _judge_now(worker, db)
        row = _one(db)
        assert row["judge_attempts"] == attempt
        assert row["judge_after"] > datetime.now(UTC)
        worker.tick()  # locked: not tried again yet
    client.during = None
    _judge_now(worker, db)
    assert client.calls == []
    (grade,) = _grades(db)
    assert grade.passed is None and grade.details["reason"] == "attempts_used_up"
    assert _one(db)["judge_after"] is None and _one(db)["is_published"] is True


@integration
def test_two_workers_never_grade_the_same_summary(db: Engine, real: Settings) -> None:
    second_client = FakeLLMClient([_grade()])
    second = _worker(real, db, second_client)
    in_call, may_go_on = threading.Event(), threading.Event()

    def wait() -> None:
        in_call.set()
        assert may_go_on.wait(20)

    _drop(real)
    first = _worker(real, db, JudgeClient([_grade()], wait))
    _summarise(first)
    _set(db, "judge_after = now()")
    thread = threading.Thread(target=first.tick)
    thread.start()
    try:
        assert in_call.wait(20)
        second.tick()
        assert second_client.calls == []
    finally:
        may_go_on.set()
        thread.join(20)
    assert len(_grades(db)) == 1


@integration
def test_a_row_another_worker_is_claiming_is_skipped(db: Engine, real: Settings) -> None:
    _drop(real)
    client = FakeLLMClient([_grade()])
    worker = _worker(real, db, client)
    _summarise(worker)
    _set(db, "judge_after = now()")
    with db.begin() as c:
        c.execute(text("select id from documents for update"))
        worker._judge_one()  # does not wait for the lock
    assert client.calls == []


# --- when it runs ---


@integration
def test_new_pdfs_come_first_and_one_summary_is_judged_per_turn(db: Engine, real: Settings) -> None:
    for n in range(2):
        _drop(real, f"0279123{n}", f"{SOURCE} Note {n}.")
    waiting: list[int] = []

    def look() -> None:
        waiting.append(sum(r["status"] != "success" for r in all_rows(db)))

    client = JudgeClient([_grade()] * 3, look)
    worker = _worker(real, db, client, [result()] * 3)
    worker.tick()
    assert worker.tick() == 2
    _drop(real, "02791239", f"{SOURCE} Note 9.")
    worker.tick()  # seen for the first time
    client.calls.clear()
    _set(db, "judge_after = now() where judge_after is not null")
    assert worker.tick() == 1
    assert len(client.calls) == 1 and waiting[-1] == 0
    worker.tick()
    assert len(client.calls) == 2


@integration
def test_no_judging_starts_once_stop_is_set(db: Engine, real: Settings) -> None:
    _drop(real)
    client = FakeLLMClient([_grade()])
    worker = _worker(real, db, client)
    _summarise(worker)
    _set(db, "judge_after = now()")
    worker.stop.set()
    worker.tick()
    worker._judge_one()
    assert client.calls == [] and _one(db)["judge_attempts"] == 0


@integration
@pytest.mark.parametrize("tried", [True, False])
def test_a_cut_judge_call_is_recorded_even_when_the_give_back_fails(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch, tried: bool
) -> None:
    """It may have been paid for. One that never reached the model has no row."""
    _drop(real)

    class Cut(FakeLLMClient):
        def generate(self, **_kw: Any) -> LLMResult[T]:
            raise CallStopped("stopped: x", tried=tried)

    worker = _worker(real, db, Cut([]))
    _summarise(worker)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("database blip")

    monkeypatch.setattr(online, "give_back", boom)
    _judge_now(worker, db)
    assert [c.outcome for c in _judge_calls(db)] == (["CallStopped"] if tried else [])
    row = _one(db)
    assert row["judge_after"] is not None and row["is_published"] is True


@integration
@pytest.mark.parametrize("stop_during", ["page count", "size check"])
def test_a_stop_before_a_request_gives_the_attempt_back(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch, stop_during: str
) -> None:
    requests: list[str] = []

    class Client(FakeLLMClient):
        def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
            requests.append("size check")
            if stop_during == "size check":
                worker.stop.set()
            return True

    def count(path: Path) -> int:
        if stop_during == "page count":
            worker.stop.set()
        return 1

    _drop(real)
    client = Client([_grade()])
    worker = _worker(real, db, client)
    _summarise(worker)
    monkeypatch.setattr(online, "page_count", count)
    _judge_now(worker, db)

    assert client.calls == [] and _judge_calls(db) == [] and _grades(db) == []
    assert requests == ([] if stop_during == "page count" else ["size check"])
    row = _one(db)
    assert row["judge_attempts"] == 0 and row["is_published"] is True
    with db.connect() as c:
        assert c.execute(text("select judge_after <= now() from documents")).scalar_one()

    stop_during = "never"
    worker.stop.clear()
    worker.tick()  # the next start
    assert [g.passed for g in _grades(db)] == [True] and _one(db)["judge_attempts"] == 1


@integration
def test_the_loop_stops_from_idle_without_judging(db: Engine, real: Settings) -> None:
    real.poll_interval_seconds = 60
    _drop(real)
    client = FakeLLMClient([_grade()])
    worker = _worker(real, db, client)
    _summarise(worker)  # judging is due in half a minute
    stop = threading.Event()
    thread = threading.Thread(target=worker.run_forever, args=(stop,))
    thread.start()
    stop.wait(1.0)
    _set(db, "judge_after = now()")
    stop.set()
    thread.join(10)
    assert not thread.is_alive() and client.calls == []
    assert _one(db)["judge_after"] is not None  # the next start does it


@integration
def test_the_heartbeat_beats_before_each_request(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size check and the grading may each take as long as one model call."""
    beats: list[str] = []

    class Client(FakeLLMClient):
        def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
            beats.append("size check")
            return True

        def generate(self, **kw: Any) -> LLMResult[T]:
            beats.append("grade")
            return super().generate(**kw)

    _drop(real)
    worker = _worker(real, db, Client([_grade()]))
    _summarise(worker)
    _set(db, "judge_after = now()")
    monkeypatch.setattr(worker, "_beat", lambda: beats.append("beat"))
    worker._judge_one()
    for request in ("size check", "grade"):
        assert beats[beats.index(request) - 1] == "beat"
    assert beats[-1] == "beat"


# --- Langfuse ---


@integration
def test_the_judge_has_its_own_trace_in_the_document_s_session(db: Engine, real: Settings) -> None:
    _drop(real)
    rec = Recorder(wait_seconds=0.2)
    worker = _worker(real, db, FakeLLMClient([LOW]), tracer=rec.tracer)
    _summarise(worker)
    _judge_now(worker, db)
    row = _one(db)
    root, generation = rec.one("judge-summary"), rec.one("judge")
    assert root.attributes and root.attributes["session.id"] == str(row["id"])
    assert meta(root, "document_trace_id") == row["langfuse_trace_id"]
    assert meta(root, "outcome") == "graded"
    assert generation.parent and generation.parent.span_id == root.context.span_id
    (call,) = _judge_calls(db)
    assert call.langfuse_trace_id == f"{root.context.trace_id:032x}" != row["langfuse_trace_id"]
    assert call.langfuse_observation_id == f"{generation.context.span_id:016x}"
    (score,) = [s for s in rec.scores if s["name"] == "faithfulness"]
    assert (score["trace_id"], score["value"]) == (row["langfuse_trace_id"], 2.0)
    assert score["data_type"] == "NUMERIC" and CLAIM in score["comment"]


@integration
def test_an_approve_from_before_the_hold_does_not_publish_it_again(
    db: Engine, real: Settings
) -> None:
    class Approved(Spy):
        def review_decisions(self, trace_ids: Any) -> Any:
            at = _one(db)["completed_at"] + timedelta(seconds=5)
            kind = ("ANNOTATION", "CATEGORICAL", "trace")
            return [ReviewScore("s", TRACE, "review_decision", "approve", "u", None, at, *kind)]

    _drop(real)
    tracer = Approved(db)
    worker = _worker(real, db, FakeLLMClient([LOW]), tracer=tracer)
    _summarise(worker)
    assert _one(db)["held_at"] is None
    _judge_now(worker, db)
    row = _one(db)
    assert row["review_state"] == "pending_review" and row["held_at"] is not None
    assert tracer.items == [TRACE]


@integration
def test_a_judge_reason_on_a_held_summary_keeps_the_hold_time(db: Engine, real: Settings) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([LOW]), [result(BAD), result()])
    _summarise(worker)
    held_at = _one(db)["held_at"]
    assert held_at is not None
    _judge_now(worker, db)
    assert len(_one(db)["review_reasons"]) == 2 and _one(db)["held_at"] == held_at
    with db.begin() as c:
        assert apply_decision(c, _one(db)["id"], "rerun", "ann", None, None, datetime.now(UTC))
    assert worker.tick() == 1
    assert _one(db)["held_at"] is None  # the claim cleared it, and the new summary is published


@integration
def test_a_broken_langfuse_changes_nothing(db: Engine, real: Settings) -> None:
    _drop(real)
    client: Any = Broken()
    tracer = LangfuseTracer(client, review_queue="q", wait_seconds=0.2)
    worker = _worker(real, db, FakeLLMClient([LOW]), tracer=tracer)
    _summarise(worker)
    _judge_now(worker, db)
    assert _one(db)["review_state"] == "pending_review"
    assert len(_grades(db)) == 1 and len(_judge_calls(db)) == 1


@integration
def test_a_tracer_that_raises_on_the_score_changes_nothing(db: Engine, real: Settings) -> None:
    class Raises(Spy):
        def score(self, **_k: Any) -> None:
            raise RuntimeError("langfuse is broken")

    _drop(real)
    tracer = Raises(db)
    worker = _worker(real, db, FakeLLMClient([LOW]), tracer=tracer)
    _summarise(worker)
    _judge_now(worker, db)
    assert _one(db)["judge_after"] is None and len(_grades(db)) == 1
    assert tracer.items == [TRACE]


# --- pdfsum review show ---


@integration
def test_review_show_prints_the_grade_in_words(
    pg_url: str, db: Engine, real: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", pg_url)
    _drop(real)
    refused = PermanentLLMError("refusal")
    worker = _worker(real, db, FakeLLMClient([LOW, refused]), [result(), result(BAD), result(BAD)])
    _summarise(worker)
    _judge_now(worker, db)
    command = ["review", "show", str(_one(db)["id"])]

    held, checks = CliRunner().invoke(app, command).output.split("Latest checks:")
    for part in (held, checks):
        assert f"2 out of 5 (judge {JUDGE}, prompt v1)" in part
        assert f"Not supported by the PDF: {CLAIM}" in part
        assert "Judge's notes: checked" in part
        assert "{" not in part.split("faithfulness")[1].split("\n")[0]

    # A new summary does not inherit the old one's grade.
    def rerun() -> None:
        with db.begin() as c:
            assert apply_decision(c, _one(db)["id"], "rerun", "ann", None, None, datetime.now(UTC))
        assert worker.tick() == 1

    rerun()
    out = CliRunner().invoke(app, command).output
    assert "faithfulness" not in out and "numbers: fail" in out

    _judge_now(worker, db)
    out = CliRunner().invoke(app, command).output
    assert "faithfulness: not graded: refusal" in out


# --- a save whose answer was lost ---


@contextmanager
def _lost_answers(engine: Engine, applied: list[bool]) -> Iterator[None]:
    """The next commits that hold a new judge call fail for us. ``applied`` says, for each, if
    the database made it all the same."""
    calls_before = len(_judge_calls(engine))

    def commit(conn: Any) -> None:
        found = conn.exec_driver_sql("select count(*) from llm_calls where kind = 'judge'")
        if applied and found.scalar_one() > calls_before:
            conn.exec_driver_sql("commit" if applied.pop(0) else "rollback")
            raise RuntimeError("the answer was lost")

    event.listen(engine, "commit", commit)
    try:
        yield
    finally:
        event.remove(engine, "commit", commit)


@integration
@pytest.mark.parametrize("applied", [[True], [False], [False, True]])
def test_a_grade_whose_save_was_applied_is_not_saved_twice(
    db: Engine, real: Settings, applied: list[bool]
) -> None:
    _drop(real)
    spy = Spy(db)
    client = FakeLLMClient([LOW])
    worker = _worker(real, db, client, tracer=spy)
    _summarise(worker)
    before = _one(db)["total_cost_usd"]
    with _lost_answers(db, list(applied)), capture_logs() as logs:
        _judge_now(worker, db)

    row = _one(db)
    assert (row["review_state"], row["judge_after"]) == ("pending_review", None)
    assert [g.score for g in _grades(db)] == [2]
    assert len(client.calls) == len(_judge_calls(db)) == 1
    assert row["total_cost_usd"] - before == COST
    assert [value for _, value, _ in spy.scores] == [2.0]
    assert spy.items == [TRACE]  # taken down, so into the review queue at once
    assert not events(logs, "judge_grade_discarded")
    assert [e["taken_down"] for e in events(logs, "summary_judged")] == [True]


@integration
def test_a_failed_judge_call_whose_save_was_applied_is_recorded_once(
    db: Engine, real: Settings
) -> None:
    _drop(real)
    used = CallMeta(Usage(2000, 100, 0), JUDGE, "anthropic", 5)
    worker = _worker(real, db, FakeLLMClient([SchemaError("x", "bad", call=used)]))
    _summarise(worker)
    with _lost_answers(db, [True]), capture_logs() as logs:
        _judge_now(worker, db)
    assert [c.outcome for c in _judge_calls(db)] == ["SchemaError"]
    row = _one(db)
    assert row["judge_after"] is not None and row["judge_attempts"] == 1
    assert len(events(logs, "judge_attempt_failed")) == 1


@integration
def test_a_judge_call_that_cannot_be_recorded_leaves_its_spend_in_the_log(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([LOW]))
    _summarise(worker)

    def refused(*_a: Any) -> None:
        raise RuntimeError("refused")

    monkeypatch.setattr(online, "record_calls", refused)
    with capture_logs() as logs:
        _judge_now(worker, db)
    (line,) = events(logs, "llm_calls_not_recorded")
    assert (line["calls"], line["input_tokens"], line["output_tokens"]) == (1, 2000, 100)
    assert line["cost_usd"] == str(COST)
