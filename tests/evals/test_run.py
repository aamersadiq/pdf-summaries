"""`pdfsum eval run` end to end: scripted models, a throwaway database, a tracer that remembers."""

import signal
import threading
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, Row, func, insert, select, text
from tests.evals import run_helpers as h
from tests.tracing.helpers import Broken, Recorder, hanging

from pdfsum.config import Settings
from pdfsum.db import eval_runs as db_runs
from pdfsum.db.llm_calls import record_case_calls
from pdfsum.db.schema import documents, eval_results, eval_runs, llm_calls
from pdfsum.evals import run as run_module
from pdfsum.evals.baseline import load_baseline
from pdfsum.evals.budget import Budget, BudgetReached
from pdfsum.evals.case_run import CaseToRun
from pdfsum.evals.run import EvalRun, problems_before, run_eval, usual_calls
from pdfsum.llm.base import (
    CallMeta,
    LLMTimeoutError,
    PdfInput,
    PermanentLLMError,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.tracing.langfuse_tracer import LangfuseTracer
from pdfsum.tracing.tracer import NoopTracer, Tracer

pytestmark = pytest.mark.integration


@pytest.fixture
def engine(db: Engine) -> Iterator[Engine]:
    """The migrated test database without any eval runs."""

    def clear() -> None:
        with db.begin() as conn:
            conn.execute(text("TRUNCATE eval_runs CASCADE"))

    clear()
    yield db
    clear()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return h.make_settings(tmp_path)


class Runner:
    """``run_eval`` with the test's folders and limits."""

    def __init__(self, engine: Engine, settings: Settings, folder: Path) -> None:
        self.engine, self.settings, self.reports = engine, settings, folder / "reports"
        self.said: list[str] = []

    def __call__(
        self,
        cases: list[CaseToRun],
        models: h.ScriptedModels,
        *,
        tracer: Tracer | None = None,
        reviewed: int | None = None,
        limit: str = "20",
    ) -> EvalRun:
        return run_eval(
            self.settings,
            self.engine,
            tracer or NoopTracer(),
            models.models,
            cases,
            h.thresholds(reviewed or max(1, sum(c.reviewed for c in cases))),
            max_cost_usd=Decimal(limit),
            reports_dir=self.reports,
            echo=self.said.append,
        )

    def row(self, run_id: UUID) -> Row[Any]:
        with self.engine.connect() as conn:
            return conn.execute(select(eval_runs).where(eval_runs.c.id == run_id)).one()

    def rows(self, table: Any) -> list[Row[Any]]:
        with self.engine.connect() as conn:
            return list(conn.execute(select(table).order_by(table.c.created_at, table.c.id)))

    def rows_of_runs(self) -> list[Row[Any]]:
        with self.engine.connect() as conn:
            return list(conn.execute(select(eval_runs)))

    def accept(self, run_id: UUID, by: str = "Ann") -> db_runs.Acceptance:
        with self.engine.begin() as conn:
            return db_runs.accept_run(conn, run_id, by)


@pytest.fixture
def runner(engine: Engine, settings: Settings, tmp_path: Path) -> Runner:
    return Runner(engine, settings, tmp_path)


def test_run_eval_with_fake_llm_writes_db_report_and_score(runner: Runner) -> None:
    cases = [h.make_case(runner.settings, n) for n in (1, 2, 3)]
    tracer = h.SpyTracer()
    ended = runner(cases, h.good_models(3), tracer=tracer)

    assert ended.gate.passed, ended.gate.reasons
    row = runner.row(ended.run_id)
    assert row.passed is True and row.finished_at is not None and row.reasons == []
    assert (row.kind, row.provider, row.model) == ("offline", "anthropic", h.SONNET)
    assert (row.judge_model, row.prompt_version, row.judge_prompt_version) == (h.OPUS, "v2", "v1")
    assert row.thresholds["avg_faithfulness"] == 4.5
    assert row.cases[0]["pdf_sha256"] == cases[0].case.sha256
    assert row.aggregate_scores["reviewed"]["avg_faithfulness"] == 5
    assert ended.run_name.startswith("v2-claude-sonnet-5-5-20")

    results = runner.rows(eval_results)
    assert len(results) == 3 * 7
    assert {r.check_name for r in results} == {
        "format",
        "numbers",
        "tone",
        "faithfulness",
        "coverage",
        "must_not_include_hits",
        "summary",
    }
    assert all(r.eval_run_id == ended.run_id and r.document_id is None for r in results)

    calls = runner.rows(llm_calls)
    assert ended.budget is not None and len(calls) == 9 == ended.budget.calls
    assert {(c.test_case_id, c.eval_run_id, c.document_id) for c in calls} == {
        (case.case.case_id, ended.run_id, None) for case in cases
    }
    assert sum(c.cost_usd for c in calls) == ended.budget.spent_usd > 0

    (experiment,) = tracer.experiments
    assert (experiment.id, experiment.name) == (str(ended.run_id), ended.run_name)
    assert experiment.dataset_id == "asx-summaries-eval"
    assert [t["item_id"] for t in tracer.traces] == [
        f"asx-summaries-eval-{case.case.case_id}" for case in cases
    ]
    assert tracer.outcomes == ["evaluated"] * 3
    assert len(tracer.scores) == 18
    assert tracer.run_scores == [(str(ended.run_id), "gate_passed", True, "Every limit holds.")]

    assert ended.report_path == runner.reports / f"{ended.run_name}.md"
    assert row.report_path == ended.report_path.as_posix()
    assert ended.report_path.read_text(encoding="utf-8").startswith("# PASSED")
    assert list(runner.reports.iterdir()) == [ended.report_path]


def test_test_summaries_never_reach_documents(runner: Runner) -> None:
    ended = runner(
        [h.make_case(runner.settings, 1)],
        h.ScriptedModels([h.summary(["Revenue was $99m.", "b", "c"])], [h.grade(1), h.cover()]),
    )
    assert not ended.gate.passed
    with runner.engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(documents)).scalar_one() == 0


def test_what_went_wrong_is_in_the_report_and_the_score(runner: Runner) -> None:
    tracer = h.SpyTracer()
    models = h.ScriptedModels(
        [h.summary(["Revenue was $99m.", "Profit was $1m.", "No dividend."])],
        [h.grade(2, ["Revenue was | $99m"]), h.cover(["dividend"], ["trap-1"])],
    )
    ended = runner([h.make_case(runner.settings, 1)], models, tracer=tracer)
    assert not ended.gate.passed
    assert runner.row(ended.run_id).passed is False
    assert runner.row(ended.run_id).reasons == ended.gate.reasons
    assert ended.report_path is not None
    report = ended.report_path.read_text(encoding="utf-8")
    assert report.startswith("# FAILED")
    for words in (
        "Not supported by the PDF: Revenue was \\| $99m",
        "Missing fact: No dividend was declared",
        "Says something it must not: A dividend was paid",
        "Number not found in the PDF: $99m",
    ):
        assert words in report
    ((_, name, passed, comment),) = tracer.run_scores
    assert (name, passed) == ("gate_passed", False)
    assert comment is not None and "Lowest faithfulness is 2" in comment


def test_the_judge_gets_one_more_try(runner: Runner) -> None:
    contradiction = h.cover(["revenue"])
    contradiction.parsed.present_ids.append("revenue")  # both present and missing
    models = h.ScriptedModels([h.summary()], [h.bad_answer(), h.grade(), contradiction, h.cover()])
    ended = runner([h.make_case(runner.settings, 1)], models)
    assert ended.gate.passed, ended.gate.reasons
    calls = runner.rows(llm_calls)
    assert len(calls) == 5
    failed = [c for c in calls if c.outcome == "SchemaError"]
    assert len(failed) == 2 and all(c.cost_usd > 0 and c.kind == "judge" for c in failed)


def test_a_case_that_still_fails_is_an_error_and_the_others_go_on(runner: Runner) -> None:
    models = h.ScriptedModels(
        [h.summary()] * 3,
        [h.bad_answer(), h.bad_answer(), LLMTimeoutError("late"), h.grade(), h.cover()],
    )
    ended = runner([h.make_case(runner.settings, n) for n in (1, 2, 3)], models)
    assert [run.error is None for run in ended.cases] == [False, False, True]
    assert "2 reviewed case(s) ended with an error" in " ".join(ended.gate.reasons)
    errors = [r for r in runner.rows(eval_results) if r.check_name == "error"]
    assert [r.test_case_id for r in errors] == ["results-001", "results-002"]
    assert "not usable twice" in errors[0].details["reason"]
    # The timeout is not asked again, and it is a row too, without a cost.
    assert [c.outcome for c in runner.rows(llm_calls)].count("LLMTimeoutError") == 1


def test_a_failed_summary_keeps_its_calls(runner: Runner) -> None:
    models = h.ScriptedModels([h.bad_answer(h.SONNET), h.bad_answer(h.SONNET)], [])
    ended = runner([h.make_case(runner.settings, 1)], models)
    assert not ended.gate.passed
    assert [c.outcome for c in runner.rows(llm_calls)] == ["SchemaError"] * 2


def test_a_pdf_too_large_for_one_request_costs_nothing(runner: Runner) -> None:
    models = h.ScriptedModels([], [], max_pages=2)
    ended = runner([h.make_case(runner.settings, 1, pages=3)], models)
    (run,) = ended.cases
    assert run.error is not None and "too large for one request" in run.error
    assert models.calls == 0 and not ended.gate.passed


def test_an_unknown_error_never_shows_its_text(runner: Runner) -> None:
    models = h.ScriptedModels([RuntimeError("password=hunter2")], [])
    ended = runner([h.make_case(runner.settings, 1)], models)
    assert ended.report_path is not None
    assert "hunter2" not in ended.report_path.read_text(encoding="utf-8")
    assert "RuntimeError" in str(ended.cases[0].error)


def test_a_pdf_that_changed_after_the_start_is_an_error(runner: Runner) -> None:
    case = h.make_case(runner.settings, 1)
    (runner.settings.eval_dataset_dir / case.case.filename).write_bytes(b"other")
    models = h.ScriptedModels([], [])
    ended = runner([case], models)
    assert "has changed" in str(ended.cases[0].error) and models.calls == 0


def test_unreviewed_cases_are_reported_apart(runner: Runner) -> None:
    cases = [
        h.make_case(runner.settings, 1),
        h.make_case(runner.settings, 2, reviewed=False),
        h.make_case(runner.settings, 3, reviewed=None),
    ]
    models = h.ScriptedModels(
        [h.summary()] * 3, [h.grade(), h.cover(), h.grade(1), h.cover(["revenue"]), h.grade(1)]
    )
    ended = runner(cases, models)
    assert ended.gate.passed, ended.gate.reasons
    assert usual_calls(cases) == 8 == models.calls
    assert ended.report_path is not None
    checked, unchecked = ended.report_path.read_text(encoding="utf-8").split(
        "## Cases whose answer key nobody has checked yet"
    )
    assert "results-001" in checked and "results-002" not in checked
    assert "results-002" in unchecked and "results-003" in unchecked


def test_no_reviewed_case_fails_and_does_not_crash(runner: Runner) -> None:
    ended = runner([h.make_case(runner.settings, 1, reviewed=False)], h.good_models(1))
    assert not ended.gate.passed and ended.report_path is not None


def test_a_trial_run_never_passes_and_does_not_look_broken(runner: Runner) -> None:
    ended = runner([h.make_case(runner.settings, 1)], h.good_models(1, provider="ollama"))
    assert not ended.gate.passed
    assert runner.row(ended.run_id).passed is False
    assert ended.report_path is not None
    report = ended.report_path.read_text(encoding="utf-8")
    assert report.startswith("# TRIAL RUN") and "FAILED" not in report
    assert "nothing is wrong" in report and "| Average faithfulness |" in report


def test_one_trial_client_is_enough_not_to_pass(runner: Runner) -> None:
    models = h.good_models(1)
    models.judge.provider = "ollama"
    assert not runner([h.make_case(runner.settings, 1)], models).gate.passed


# --- money ---


def test_the_limit_stops_the_run(runner: Runner) -> None:
    # One case costs 1000 tokens x ($2 + $4 + $4) per million = $0.01.
    models = h.good_models(3)
    tracer = h.SpyTracer()
    cases = [h.make_case(runner.settings, n) for n in (1, 2, 3)]
    ended = runner(cases, models, limit="0.012", tracer=tracer)
    assert models.calls == 4  # the second summary reaches the limit; its judge is never asked
    assert ended.not_run == ["results-002", "results-003"]
    assert not ended.gate.passed and "spending limit" in ended.gate.reasons[0]
    row = runner.row(ended.run_id)
    assert row.passed is False and row.finished_at is not None
    assert len(runner.rows(llm_calls)) == 4  # the half-done case's call too
    assert {r.test_case_id for r in runner.rows(eval_results)} == {"results-001"}
    assert tracer.outcomes == ["evaluated", "stopped"]


def test_the_limit_holds_inside_a_split_summary(runner: Runner) -> None:
    runner.settings.section_pages = 1
    runner.settings.max_concurrency = 1
    models = h.ScriptedModels([h.summary(tokens=10**6)], [])
    models.summary.max_pages = 1  # the summariser splits; the judge could take it whole
    ended = runner([h.make_case(runner.settings, 1, pages=3)], models, limit="1")
    assert len(models.summary.calls) == 1
    assert "spending limit" in ended.gate.reasons[0]


def test_reaching_the_limit_with_the_last_call_is_no_stop(runner: Runner) -> None:
    ended = runner([h.make_case(runner.settings, 1)], h.good_models(1), limit="0.01")
    assert ended.budget is not None and ended.budget.spent_usd == Decimal("0.01")
    assert ended.gate.passed, ended.gate.reasons


def test_a_cost_that_cannot_be_recorded_stops_the_run(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*args: Any, **kw: Any) -> None:
        raise ConnectionError("secret-word")

    monkeypatch.setattr(run_module, "record_case_calls", gone)
    models = h.good_models(2)
    ended = runner([h.make_case(runner.settings, n) for n in (1, 2)], models)
    said = "\n".join(runner.said)
    assert "COST NOT RECORDED: 3 call(s) for results-001" in said and "secret-word" not in said
    assert models.calls == 3 and not ended.gate.passed
    assert ended.not_run == ["results-001", "results-002"]
    assert runner.row(ended.run_id).passed is False


def test_results_that_cannot_be_saved_stop_the_run(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*args: Any, **kw: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(run_module, "save_case", gone)
    ended = runner([h.make_case(runner.settings, 1)], h.good_models(1))
    assert not ended.gate.passed and len(runner.rows(llm_calls)) == 3


def test_a_result_that_cannot_be_saved_is_no_pass(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*args: Any, **kw: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(run_module, "finish_run", gone)
    tracer = h.SpyTracer()
    ended = runner([h.make_case(runner.settings, 1)], h.good_models(1), tracer=tracer)
    assert not ended.gate.passed and tracer.run_scores[0][2] is False
    row = runner.row(ended.run_id)
    assert row.finished_at is None and row.passed is None
    assert ended.report_path is not None
    assert ended.report_path.read_text(encoding="utf-8").startswith("# FAILED")


def test_an_interrupted_run_shows_as_unfinished(runner: Runner) -> None:
    models = h.ScriptedModels([h.summary()], [])

    def ctrl_c(**kw: Any) -> None:
        raise KeyboardInterrupt

    models.judge.generate = ctrl_c  # type: ignore[method-assign, assignment]
    with pytest.raises(KeyboardInterrupt):
        runner([h.make_case(runner.settings, 1)], models)
    (row,) = runner.rows_of_runs()
    assert row.finished_at is None and row.passed is None
    assert len(runner.rows(llm_calls)) == 1  # what was paid for is still recorded
    assert "did not finish" in str(runner.accept(row.id).problem)


# --- the report, names, Langfuse ---


def test_a_report_that_cannot_be_written_keeps_the_result(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(run_module, "write_report", full)
    ended = runner([h.make_case(runner.settings, 1)], h.good_models(1))
    assert ended.gate.passed and ended.report_path is None
    row = runner.row(ended.run_id)
    assert row.passed is True and row.report_path is None
    assert any("could not be written" in line for line in runner.said)


def test_a_half_written_report_is_not_left_behind(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> None:
        raise OSError("gone")

    monkeypatch.setattr("pdfsum.pipeline.files.os.link", broken)
    ended = runner([h.make_case(runner.settings, 1)], h.good_models(1))
    assert ended.report_path is None and list(runner.reports.iterdir()) == []


def test_runs_in_the_same_minute_do_not_collide(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock:
        @staticmethod
        def now(tz: Any) -> Any:
            from datetime import datetime

            return datetime(2026, 12, 25, 12, 0, tzinfo=tz)

    monkeypatch.setattr(run_module, "datetime", Clock)
    cases = [h.make_case(runner.settings, 1)]
    tracer = h.SpyTracer()
    runs = [runner(cases, h.good_models(1), tracer=tracer) for _ in range(3)]
    base = "v2-claude-sonnet-5-5-20261225-1200"
    assert [r.run_name for r in runs] == [base, f"{base}-2", f"{base}-3"]
    assert len({r.report_path for r in runs}) == 3
    assert len({e.id for e in tracer.experiments}) == 3


def test_a_model_name_with_a_colon_makes_a_plain_file_name(runner: Runner) -> None:
    models = h.good_models(1, provider="ollama")
    named = models.models._replace(summary_model="hf.co/x:2b")
    ended = run_eval(
        runner.settings,
        runner.engine,
        NoopTracer(),
        named,
        [h.make_case(runner.settings, 1)],
        h.THRESHOLDS,
        max_cost_usd=Decimal(1),
        reports_dir=runner.reports,
        echo=runner.said.append,
    )
    assert ended.run_name.startswith("v2-hf.co-x-2b-") and ended.report_path is not None


def test_langfuse_faults_do_not_change_the_result(runner: Runner) -> None:
    cases = [h.make_case(runner.settings, n) for n in (1, 2)]
    client: Any = Broken()
    slow = Recorder(wait_seconds=0.3)
    with hanging() as hang:
        slow_client: Any = slow.client
        slow_client.api.datasets.get = hang
        tracers: list[Tracer] = [
            LangfuseTracer(client, review_queue="q"),
            slow.tracer,
            h.BrokenTracer(),
        ]
        for tracer in tracers:
            started = time.monotonic()
            ended = runner(cases, h.good_models(2), tracer=tracer)
            assert ended.gate.passed, ended.gate.reasons
            assert runner.row(ended.run_id).passed is True
            assert time.monotonic() - started < 5


# --- the baseline ---


def _accepted(runner: Runner, cases: list[CaseToRun], models: h.ScriptedModels) -> EvalRun:
    ended = runner(cases, models)
    assert ended.gate.passed, ended.gate.reasons
    assert runner.accept(ended.run_id).problem is None
    return ended


def test_worse_than_the_baseline_fails(runner: Runner) -> None:
    cases = [h.make_case(runner.settings, n) for n in (1, 2)]
    first = _accepted(runner, cases, h.good_models(2))
    # 4.5 on average: the limit holds, but it was 5.
    models = h.ScriptedModels([h.summary()] * 2, [h.grade(5), h.cover(), h.grade(4), h.cover()])
    ended = runner(cases, models)
    assert not ended.gate.passed
    assert all("last accepted run" in reason for reason in ended.gate.reasons)
    scores = runner.row(ended.run_id).aggregate_scores
    assert scores["baseline"]["run_id"] == str(first.run_id)
    assert scores["baseline"]["before"]["avg_faithfulness"] == 5
    assert scores["baseline"]["now"]["avg_faithfulness"] == 4.5
    assert ended.report_path is not None
    assert "on the 2 case(s)" in ended.report_path.read_text(encoding="utf-8")


def test_the_baseline_is_read_back_as_it_was_measured(runner: Runner) -> None:
    models = h.ScriptedModels([h.summary()] * 2, [h.grade(), h.cover()] * 2)
    cases = [h.make_case(runner.settings, 1), h.make_case(runner.settings, 2, reviewed=False)]
    ended = _accepted(runner, cases, models)
    with runner.engine.connect() as conn:
        stored = load_baseline(conn)
    assert stored is not None
    assert sorted(stored.run.results, key=lambda r: r.case_id) == [r.result for r in ended.cases]


def test_only_unchanged_cases_are_compared(runner: Runner) -> None:
    one, two = (h.make_case(runner.settings, n) for n in (1, 2))
    _accepted(runner, [one, two], h.good_models(2))
    assert two.facts is not None
    changed = two._replace(facts=two.facts.model_copy(update={"must_not_include": ["Other"]}))
    models = h.ScriptedModels([h.summary()] * 2, [h.grade(5), h.cover(), h.grade(4), h.cover()])
    ended = runner([one, changed], models)
    assert ended.gate.passed, ended.gate.reasons  # the case that got worse is another question
    baseline = runner.row(ended.run_id).aggregate_scores["baseline"]
    assert baseline["now"]["cases"] == baseline["before"]["cases"] == 1

    pdf_changed = one._replace(case=one.case.model_copy(update={"sha256": "0" * 64}))
    from pdfsum.evals.baseline import Judged, share_cases

    with runner.engine.connect() as conn:
        stored = load_baseline(conn)
    judged = Judged("anthropic", h.OPUS, "v1", [pdf_changed.key], [ended.cases[0].result])
    nothing = share_cases(judged, stored)
    assert nothing.now is None and "no case" in nothing.note


def test_another_judge_is_not_compared(runner: Runner) -> None:
    cases = [h.make_case(runner.settings, 1), h.make_case(runner.settings, 2)]
    _accepted(runner, cases, h.good_models(2))
    models = h.ScriptedModels([h.summary()] * 2, [h.grade(5), h.cover(), h.grade(4), h.cover()])
    other = models.models._replace(judge_model="claude-opus-6")
    ended = run_eval(
        runner.settings,
        runner.engine,
        NoopTracer(),
        other,
        cases,
        h.thresholds(2),
        max_cost_usd=Decimal(20),
        reports_dir=runner.reports,
        echo=runner.said.append,
    )
    assert ended.gate.passed, ended.gate.reasons
    assert ended.report_path is not None
    assert "the judge was another one" in ended.report_path.read_text(encoding="utf-8")


# --- accepting ---


def test_accept_rejects_failed_run(runner: Runner) -> None:
    ended = runner([h.make_case(runner.settings, 1)], h.ScriptedModels([h.bad_answer()] * 2, []))
    assert "did not pass" in str(runner.accept(ended.run_id).problem)
    assert runner.row(ended.run_id).accepted_at is None


def test_accept_rejects_a_trial_run_even_if_marked_as_passed(runner: Runner) -> None:
    with runner.engine.begin() as conn:
        run_id = conn.execute(
            insert(eval_runs)
            .values(
                kind="offline",
                run_name="x",
                provider="ollama",
                passed=True,
                finished_at=func.now(),
            )
            .returning(eval_runs.c.id)
        ).scalar_one()
    assert "Only Claude" in str(runner.accept(run_id).problem)
    assert "No eval run" in str(runner.accept(uuid4()).problem)


def test_accepting_twice_is_harmless_and_the_latest_is_the_baseline(runner: Runner) -> None:
    cases = [h.make_case(runner.settings, 1)]
    first, second = (_accepted(runner, cases, h.good_models(1)) for _ in range(2))
    before = runner.row(first.run_id)
    again = runner.accept(first.run_id, by="Bob")
    assert again.problem is None and again.already == ("Ann", before.accepted_at)
    assert runner.row(first.run_id) == before
    with runner.engine.connect() as conn:
        current = db_runs.baseline(conn)
    assert current is not None and current.id == second.run_id


# --- before the run ---


def test_what_would_spoil_a_run_is_found_first(runner: Runner) -> None:
    settings = runner.settings
    case = h.make_case(settings, 1)
    prices = load_prices(settings.prices_file)
    models = h.good_models(1).models
    assert problems_before(settings, models, [case], prices) == []

    (settings.eval_dataset_dir / case.case.filename).unlink()
    settings.judge_prompt_version = "v99"
    settings.tone_denylist_file = Path("none.txt")
    found = " ".join(
        problems_before(settings, models._replace(judge_model="new-model"), [case], prices)
    )
    for words in ("missing file", "judge_coverage_v99", "none.txt", "no price for new-model"):
        assert words in found

    bad = settings.eval_dataset_dir / "deny.txt"
    bad.write_text("!\n", encoding="utf-8")
    settings.tone_denylist_file = bad
    assert any("line 1" in p for p in problems_before(settings, models, [case], prices))


def test_a_refused_call_is_an_error(runner: Runner) -> None:
    script: list[h.Step] = [PermanentLLMError("http_401"), TransientLLMError("http 529: busy")]
    ended = runner([h.make_case(runner.settings, n) for n in (1, 2)], h.ScriptedModels(script, []))
    assert ["http_401" in str(ended.cases[0].error), "busy" in str(ended.cases[1].error)] == [
        True,
        True,
    ]


# --- review round 1 ---


class _SplitModel(FakeLLMClient):
    """Sections 1 and 2 run at once, and every answer is unusable (US$0.002 each).

    Section 1 is asked again. While that call is under way, section 2's answer uses up the
    limit, so section 2 may not ask again. Then section 1 fails: its error comes out of the
    summary and hides the refusal. Section 3 never starts.
    """

    def __init__(self, script: list[h.Step], refused: threading.Event) -> None:
        super().__init__([*script, *[h.bad_answer(h.SONNET)] * 3], max_pages=1, max_concurrency=2)
        self.provider = "anthropic"
        self._refused = refused
        self._asked_again = threading.Event()
        self._first_done = False

    def generate(self, *, pdf: PdfInput | None = None, **kw: Any) -> Any:
        if kw["kind"] == "section" and pdf is not None:
            if pdf.first_page == 2:
                assert self._asked_again.wait(5)
            elif self._first_done:
                self._asked_again.set()
                assert self._refused.wait(5)
            self._first_done = True
        return super().generate(pdf=pdf, **kw)


@pytest.fixture
def split_model(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> Callable[[list[h.Step]], _SplitModel]:
    runner.settings.section_pages = 1
    runner.settings.max_concurrency = 2
    refused = threading.Event()
    check = Budget.check

    def spy(budget: Budget) -> None:
        try:
            check(budget)
        except BudgetReached:
            refused.set()
            raise

    monkeypatch.setattr(Budget, "check", spy)
    return lambda script: _SplitModel(script, refused)


def test_a_stop_hidden_behind_another_error_is_still_a_stop(
    runner: Runner, split_model: Callable[[list[h.Step]], _SplitModel]
) -> None:
    """The last case, and unreviewed: nothing else would fail the run."""
    good = h.make_case(runner.settings, 1)
    split = h.make_case(runner.settings, 2, reviewed=False, pages=3)
    models = h.ScriptedModels([], [h.grade(), h.cover()])
    models.summary = split_model([h.summary()])
    tracer = h.SpyTracer()
    ended = runner([good, split], models, limit="0.014", tracer=tracer)
    assert len(models.summary.calls) == 4
    assert not ended.gate.passed and "spending limit" in ended.gate.reasons[0]
    assert ended.not_run == ["results-002"]
    assert tracer.outcomes == ["evaluated", "stopped"]
    assert runner.row(ended.run_id).passed is False
    assert len(runner.rows(llm_calls)) == 6


def test_a_hidden_stop_in_an_earlier_case_ends_the_run_there(
    runner: Runner, split_model: Callable[[list[h.Step]], _SplitModel]
) -> None:
    split = h.make_case(runner.settings, 1, reviewed=False, pages=3)
    models = h.ScriptedModels([], [])
    models.summary = split_model([])
    ended = runner([split, h.make_case(runner.settings, 2)], models, limit="0.004")
    assert ended.not_run == ["results-001", "results-002"] and models.calls == 3
    assert not ended.gate.passed and "spending limit" in ended.gate.reasons[0]


def test_a_split_that_failed_before_a_call_was_refused_is_an_error(runner: Runner) -> None:
    """One section at a time: the first fails, so the second is not even asked. The limit stops
    the run at the next case."""
    runner.settings.section_pages = 1
    runner.settings.max_concurrency = 1
    split = h.make_case(runner.settings, 1, reviewed=False, pages=3)
    models = h.ScriptedModels([h.bad_answer(h.SONNET)] * 2, [])
    models.summary.max_pages = 1
    ended = runner([split, h.make_case(runner.settings, 2)], models, limit="0.004")
    assert models.calls == 2 and ended.not_run == ["results-002"]
    assert "did not fit" in str(ended.cases[0].error)
    assert not ended.gate.passed and "spending limit" in ended.gate.reasons[0]


def test_a_refused_answer_counts_towards_the_limit(runner: Runner) -> None:
    used = CallMeta(Usage(1000, 0, 0), h.SONNET, "anthropic", 5, "req_no")
    models = h.ScriptedModels([PermanentLLMError("refusal", call=used)], [])
    ended = runner([h.make_case(runner.settings, 1)], models)
    assert ended.budget is not None and ended.budget.spent_usd == Decimal("0.002")
    (call,) = runner.rows(llm_calls)
    assert (call.input_tokens, call.cost_usd) == (1000, Decimal("0.002"))
    assert call.outcome == "PermanentLLMError"


def _interrupt_the_judge(models: h.ScriptedModels) -> None:
    def ctrl_c(**kw: Any) -> None:
        raise KeyboardInterrupt

    models.judge.generate = ctrl_c  # type: ignore[method-assign, assignment]


def test_a_cost_lost_during_an_interrupt_is_shown(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*args: Any, **kw: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(run_module, "record_case_calls", gone)
    models = h.ScriptedModels([h.summary()], [])
    _interrupt_the_judge(models)
    with pytest.raises(KeyboardInterrupt):
        runner([h.make_case(runner.settings, 1)], models)
    assert "COST NOT RECORDED: 1 call(s) for results-001" in "\n".join(runner.said)


def test_an_interrupt_during_the_save_waits_for_it(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = record_case_calls

    def interrupted(*args: Any, **kw: Any) -> None:
        signal.raise_signal(signal.SIGINT)
        real(*args, **kw)

    monkeypatch.setattr(run_module, "record_case_calls", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner([h.make_case(runner.settings, 1)], h.good_models(1))
    assert len(runner.rows(llm_calls)) == 3
    (row,) = runner.rows_of_runs()
    assert row.finished_at is None and row.passed is None


def test_cases_the_accepted_run_had_and_this_one_did_not_compare_are_named(
    runner: Runner,
) -> None:
    cases = [h.make_case(runner.settings, n) for n in range(1, 8)]
    accepted = _accepted(runner, cases, h.good_models(7))
    same, removed, pdf, key, unreviewed, lost, broken = cases
    assert key.facts is not None and unreviewed.facts is not None
    new_pdf = h.make_case(runner.settings, 3, pages=2)
    assert new_pdf.case.sha256 != pdf.case.sha256
    now = [
        same,
        new_pdf,
        key._replace(facts=key.facts.model_copy(update={"must_not_include": ["Other"]})),
        unreviewed._replace(facts=unreviewed.facts.model_copy(update={"reviewed": False})),
        lost._replace(facts=None),
        broken,
    ]
    models = h.ScriptedModels(
        [h.summary()] * 5 + [PermanentLLMError("refusal")],
        [h.grade(), h.cover()] * 4 + [h.grade()],
    )
    ended = runner(now, models)
    left_out = dict(ended.left_out)
    assert set(left_out) == {f"results-00{n}" for n in range(2, 8)}
    for number, words in {
        2: "removed from the test set",
        3: "its PDF has changed",
        4: "its answer key has changed",
        5: "no longer marked as reviewed",
        6: "no longer has an answer key",
        7: "not fully measured in this run",
    }.items():
        assert words in left_out[f"results-00{number}"]
    assert ended.report_path is not None
    report = ended.report_path.read_text(encoding="utf-8")
    for case_id, why in left_out.items():
        assert f"- {case_id}: {why}" in report
    stored = runner.row(ended.run_id).aggregate_scores["baseline"]
    assert stored["run_id"] == str(accepted.run_id)
    assert {item["case_id"] for item in stored["left_out"]} == set(left_out)


def test_a_dropped_case_is_named_even_with_another_judge(runner: Runner) -> None:
    from pdfsum.evals.baseline import Judged, share_cases

    cases = [h.make_case(runner.settings, n) for n in (1, 2)]
    ended = _accepted(runner, cases, h.good_models(2))
    with runner.engine.connect() as conn:
        stored = load_baseline(conn)
    judged = Judged("anthropic", "other", "v1", [cases[0].key], [ended.cases[0].result])
    shared = share_cases(judged, stored)
    assert shared.now is None
    assert [item.case_id for item in shared.left_out] == ["results-002"]
