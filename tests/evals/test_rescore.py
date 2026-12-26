"""`pdfsum eval rescore`: a saved run judged again by code alone, on a throwaway database."""

import re
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, Row, delete, insert, select, text, update
from tests.evals import run_helpers as h

from pdfsum.checks import checks
from pdfsum.config import Settings
from pdfsum.db import eval_runs as db_runs
from pdfsum.db.schema import eval_results, eval_runs, llm_calls
from pdfsum.evals import rescore as rescore_module
from pdfsum.evals.baseline import load_baseline
from pdfsum.evals.case_run import CaseToRun
from pdfsum.evals.rescore import CannotRescore, rescore
from pdfsum.evals.run import EvalRun, run_eval
from pdfsum.evals.thresholds import Thresholds
from pdfsum.tracing.tracer import NoopTracer

pytestmark = pytest.mark.integration

LONG = "x" * 121
COPIED = {"summary", "faithfulness", "coverage", "must_not_include_hits", "error"}


@pytest.fixture
def engine(db: Engine) -> Iterator[Engine]:
    def clear() -> None:
        with db.begin() as conn:
            conn.execute(text("TRUNCATE eval_runs CASCADE"))

    clear()
    yield db
    clear()


class Desk:
    """Runs and re-scores with the test's folders."""

    def __init__(self, engine: Engine, folder: Path) -> None:
        self.engine = engine
        self.settings: Settings = h.make_settings(folder)
        self.reports = folder / "reports"
        self.said: list[str] = []

    def cases(self, *numbers: int, **kw: Any) -> list[CaseToRun]:
        return [h.make_case(self.settings, n, **kw) for n in numbers]

    def run(
        self, cases: list[CaseToRun], models: h.ScriptedModels, limit: str = "20", reviewed: int = 1
    ) -> EvalRun:
        return run_eval(
            self.settings,
            self.engine,
            NoopTracer(),
            models.models,
            cases,
            h.thresholds(reviewed),
            max_cost_usd=Decimal(limit),
            reports_dir=self.reports,
            echo=self.said.append,
        )

    def again(
        self, run_id: UUID, cases: list[CaseToRun], limits: Thresholds | None = None
    ) -> EvalRun:
        return rescore(
            self.settings,
            self.engine,
            run_id,
            cases,
            limits or h.thresholds(1),
            reports_dir=self.reports,
            echo=self.said.append,
        )

    def refused(self, run_id: UUID, cases: list[CaseToRun]) -> str:
        """Why it was refused, after checking that nothing was written."""
        before, files = self.everything(), sorted(self.reports.glob("*"))
        with pytest.raises(CannotRescore) as info:
            self.again(run_id, cases)
        assert self.everything() == before and sorted(self.reports.glob("*")) == files
        return str(info.value)

    def everything(self) -> list[Row[Any]]:
        with self.engine.connect() as conn:
            return [
                row
                for table in (eval_runs, eval_results, llm_calls)
                for row in conn.execute(select(table).order_by(table.c.id))
            ]

    def row(self, run_id: UUID) -> Row[Any]:
        with self.engine.connect() as conn:
            return conn.execute(select(eval_runs).where(eval_runs.c.id == run_id)).one()

    def results(self, run_id: UUID) -> dict[tuple[str, str], tuple[Any, ...]]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(eval_results).where(eval_results.c.eval_run_id == run_id))
            return {(r.test_case_id, r.check_name): (r.score, r.passed, r.details) for r in rows}

    def change(self, statement: Any) -> None:
        with self.engine.begin() as conn:
            conn.execute(statement)


@pytest.fixture
def desk(engine: Engine, tmp_path: Path) -> Desk:
    return Desk(engine, tmp_path)


def _wrong_number() -> Any:
    return h.summary(["Revenue was $99m.", "Profit was $1m.", "No dividend."])


def _believe_every_number(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stands in for a number check that was mended since the run."""
    monkeypatch.setattr(
        checks, "check_numbers", lambda *_: checks.CheckResult("numbers", "pass", {"missing": []})
    )


# --- the summary is saved, and nobody trips over it ---


def test_a_run_saves_each_summary_and_its_readers_ignore_it(desk: Desk) -> None:
    cases = desk.cases(1, 2)
    models = h.ScriptedModels(
        [h.summary()] * 2, [h.grade(), h.cover(), h.bad_answer(), h.bad_answer()]
    )
    ended = desk.run(cases, models)
    for case_id in ("results-001", "results-002"):  # the second one could not be judged
        assert desk.results(ended.run_id)[case_id, "summary"] == (
            None,
            None,
            h.summary().parsed.model_dump(),
        )
    with desk.engine.connect() as conn:
        read_back = db_runs.case_results(conn, desk.row(ended.run_id))
    assert sorted(read_back, key=lambda r: r.case_id) == [run.result for run in ended.cases]


def test_a_case_with_only_a_summary_row_was_not_run(desk: Desk) -> None:
    """Only such a row added by hand can do this; it must not count as a case that was run."""
    cases = [*desk.cases(3), *desk.cases(1, 2, reviewed=None)]
    ended = desk.run(cases, h.good_models(3), limit="0.012")
    assert len(ended.not_run) == 2
    summary = h.summary().parsed.model_dump()
    for case_id in ended.not_run:
        desk.change(
            insert(eval_results).values(
                eval_run_id=ended.run_id,
                test_case_id=case_id,
                check_name="summary",
                details=summary,
            )
        )
    with desk.engine.connect() as conn:
        read_back = db_runs.case_results(conn, desk.row(ended.run_id))
    assert [r.case_id for r in read_back] == ["results-003"]
    again = desk.again(ended.run_id, cases)
    assert again.not_run == ended.not_run and not again.gate.passed
    assert "Only 1 of 3 cases were run." in again.gate.reasons


# --- a re-score ---


def test_a_mended_check_turns_a_failed_run_into_a_pass(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = desk.cases(1, 2)
    models = h.ScriptedModels(
        [_wrong_number(), h.summary()],
        [h.grade(4, ["a claim"]), h.cover(["dividend"]), h.grade(), h.cover()],
    )
    # 0.75 is the average coverage, so that limit is lowered here.
    limits = h.thresholds(1).model_copy(update={"avg_coverage": 0.7})
    old = desk.run(cases, models)
    assert not old.gate.passed and "Numbers check is 50%" in " ".join(old.gate.reasons)
    old_row, old_results = desk.row(old.run_id), desk.results(old.run_id)
    before = desk.everything()

    _believe_every_number(monkeypatch)
    new = desk.again(old.run_id, cases, limits)
    assert new.gate.passed, new.gate.reasons
    assert new.budget is None and new.not_run == []

    # The old run is as it was, and no call was made.
    assert (desk.row(old.run_id), desk.results(old.run_id)) == (old_row, old_results)
    after = desk.everything()
    assert all(row in after for row in before)
    with desk.engine.connect() as conn:
        assert len(conn.execute(select(llm_calls)).all()) == 6

    row = desk.row(new.run_id)
    assert re.fullmatch(re.escape(old.run_name) + r"-rescored-\d{8}-\d{4}", row.run_name)
    for name in ("kind", "provider", "model", "prompt_version", "cases"):
        assert getattr(row, name) == getattr(old_row, name)
    assert (row.judge_model, row.judge_prompt_version) == (h.OPUS, "v1")
    assert row.thresholds == limits.model_dump()
    assert row.aggregate_scores["rescored_from"] == str(old.run_id)
    assert row.passed is True and row.finished_at is not None and row.reasons == []
    assert "rescored_from" not in old_row.aggregate_scores

    results = desk.results(new.run_id)
    assert results.keys() == old_results.keys()
    for key, values in results.items():
        if key[1] in COPIED:
            assert values == old_results[key]
    assert old_results["results-001", "numbers"][1] is False
    assert results["results-001", "numbers"] == (None, True, {"status": "pass", "missing": []})


def test_the_report_and_the_screen_say_what_it_is(desk: Desk) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.ScriptedModels([h.summary()], [h.grade(4, ["odd claim"]), h.cover()]))
    desk.said.clear()
    new = desk.again(old.run_id, cases, h.thresholds(1).model_copy(update={"avg_faithfulness": 4}))
    said = "\n".join(desk.said)
    assert old.run_name in said and "No model is called" in said and "US$0" in said
    assert new.report_path == desk.reports / f"{new.run_name}.md"
    assert desk.row(new.run_id).report_path == new.report_path.as_posix()
    report = new.report_path.read_text(encoding="utf-8")
    assert report.startswith(f"# PASSED: {new.run_name}")
    top = report.split("## Measures")[0]
    assert f"re-score of {old.run_name}" in top and str(old.run_id) in top
    assert "No model was called" in top
    assert "Not supported by the PDF: odd claim" in report
    cost = report.split("## Cost and time")[1]
    assert "- Cost: US$0" in cost and "limit" not in cost and "tokens" not in cost
    assert f"eval accept {new.run_id}" in report


def test_today_s_limits_decide(desk: Desk) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1))
    assert old.gate.passed
    new = desk.again(old.run_id, cases, h.thresholds(2))
    assert not new.gate.passed and "at least 2 are needed" in " ".join(new.gate.reasons)


def test_today_s_settings_and_format_check_are_used(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    long = h.summary()
    long.parsed.headline = LONG
    cases = desk.cases(1)
    old = desk.run(cases, h.ScriptedModels([long], [h.grade(), h.cover()]))
    assert not old.gate.passed
    monkeypatch.setattr(checks, "MAX_HEADLINE_CHARS", 121)
    assert desk.again(old.run_id, cases).gate.passed


def test_a_re_score_can_be_re_scored_accepted_and_compared_with(desk: Desk) -> None:
    cases = desk.cases(1, 2)
    old = desk.run(cases, h.good_models(2))
    first = desk.again(old.run_id, cases)
    second = desk.again(first.run_id, cases)
    assert desk.row(second.run_id).aggregate_scores["rescored_from"] == str(first.run_id)
    assert desk.results(second.run_id) == desk.results(old.run_id)
    assert second.run_name.startswith(f"{first.run_name}-rescored-")

    with desk.engine.begin() as conn:
        assert db_runs.accept_run(conn, second.run_id, "Ann").problem is None
        stored = load_baseline(conn)
    assert stored is not None and stored.run_id == second.run_id
    assert sorted(stored.run.results, key=lambda r: r.case_id) == [r.result for r in old.cases]
    worse = desk.run(
        cases, h.ScriptedModels([h.summary()] * 2, [h.grade(4), h.cover(), h.grade(), h.cover()])
    )
    assert "last accepted run" in " ".join(worse.gate.reasons)
    again = desk.again(worse.run_id, cases)
    assert again.gate.reasons == worse.gate.reasons
    baseline = desk.row(again.run_id).aggregate_scores["baseline"]
    assert baseline["run_id"] == str(second.run_id)


def test_two_re_scores_in_a_minute_get_two_names(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock:
        @staticmethod
        def now(tz: Any) -> Any:
            from datetime import datetime

            return datetime(2026, 12, 26, 9, 5, tzinfo=tz)

    monkeypatch.setattr(rescore_module, "datetime", Clock)
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1))
    names = [desk.again(old.run_id, cases).run_name for _ in range(2)]
    base = f"{old.run_name}-rescored-20261226-0905"
    assert names == [base, f"{base}-2"]


def test_a_trial_run_stays_a_trial_run(desk: Desk) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1, provider="ollama"))
    new = desk.again(old.run_id, cases)
    assert not new.gate.passed and new.report_path is not None
    assert new.report_path.read_text(encoding="utf-8").startswith("# TRIAL RUN")


# --- a gap stays a gap ---


def test_an_error_stays_an_error(desk: Desk) -> None:
    cases = desk.cases(1, 2)
    models = h.ScriptedModels(
        [h.summary(), h.bad_answer(h.SONNET), h.bad_answer(h.SONNET)], [h.grade(), h.cover()]
    )
    old = desk.run(cases, models)
    new = desk.again(old.run_id, cases)  # the second case never had a summary to save
    assert new.gate.reasons == old.gate.reasons and not new.gate.passed
    assert desk.results(new.run_id) == desk.results(old.run_id)


def test_a_run_stopped_at_its_limit_stays_failed(desk: Desk) -> None:
    cases = desk.cases(1, 2, 3)
    old = desk.run(cases, h.good_models(3), limit="0.012")
    new = desk.again(old.run_id, cases)
    assert not new.gate.passed and new.gate.reasons == old.gate.reasons
    assert "spending limit" in new.gate.reasons[0]
    assert new.not_run == ["results-002", "results-003"]
    assert desk.row(new.run_id).passed is False


def test_a_stop_is_kept_even_if_every_case_has_results(desk: Desk) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1))
    reason = "The run was stopped at its spending limit of US$1 (spent: US$1.0000)."
    desk.change(update(eval_runs).values(passed=False, reasons=[reason]))
    first = desk.again(old.run_id, cases)
    assert first.gate.reasons == [reason]
    assert desk.again(first.run_id, cases).gate.reasons == [reason]


# --- refused ---


def test_an_unknown_or_unfinished_run_is_refused(desk: Desk) -> None:
    cases = desk.cases(1)
    assert "No eval run has that id" in desk.refused(uuid4(), cases)
    old = desk.run(cases, h.good_models(1))
    desk.change(update(eval_runs).values(finished_at=None, passed=None))
    assert "did not finish" in desk.refused(old.run_id, cases)


def test_a_measured_case_without_a_saved_summary_is_refused(desk: Desk) -> None:
    cases = desk.cases(1, 2)
    old = desk.run(cases, h.good_models(2))
    of_two = (eval_results.c.check_name == "summary") & (
        eval_results.c.test_case_id == "results-002"
    )
    desk.change(update(eval_results).where(of_two).values(details={"headline": "half"}))
    assert "results-002: its saved results cannot be read" in desk.refused(old.run_id, cases)
    desk.change(delete(eval_results).where(of_two))
    why = desk.refused(old.run_id, cases)
    assert "results-002: its summary was not saved" in why and "results-001" not in why


def test_two_saved_summaries_of_one_case_are_refused(desk: Desk) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1))
    desk.change(
        insert(eval_results).values(
            eval_run_id=old.run_id,
            test_case_id="results-001",
            check_name="summary",
            details=h.summary().parsed.model_dump(),
        )
    )
    assert "more than one summary row" in desk.refused(old.run_id, cases)


def test_a_test_set_that_differs_is_refused(desk: Desk) -> None:
    one, two, three = desk.cases(1, 2, 3)
    old = desk.run([one, two], h.good_models(2))
    assert two.facts is not None
    other_key = two.facts.model_copy(update={"must_not_include": ["Other"]})
    unchecked = two.facts.model_copy(update={"reviewed": False})
    for cases, words in (
        ([one], "results-002: removed from the test set"),
        ([one, two, three], "results-003: added to the test set"),
        ([one, two._replace(facts=other_key)], "results-002: its answer key has changed"),
        ([one, two._replace(facts=None)], "results-002: it no longer has an answer key"),
        ([one, two._replace(facts=unchecked)], "results-002: it is no longer marked as reviewed"),
    ):
        why = desk.refused(old.run_id, cases)
        assert words in why and "results-001" not in why
    new_pdf = h.make_case(desk.settings, 2, pages=2)
    assert "results-002: its PDF has changed" in desk.refused(old.run_id, [one, new_pdf])


def test_a_key_that_came_or_was_checked_since_is_refused(desk: Desk) -> None:
    one, checked = desk.cases(1, 2)
    assert checked.facts is not None
    bare = checked._replace(facts=None)
    unchecked = checked._replace(facts=checked.facts.model_copy(update={"reviewed": False}))
    models = h.ScriptedModels([h.summary()] * 2, [h.grade(), h.cover(), h.grade()])
    old = desk.run([one, bare], models)
    assert "results-002: it has an answer key now" in desk.refused(old.run_id, [one, checked])
    old = desk.run([one, unchecked], h.good_models(2))
    assert "results-002: it is marked as reviewed now" in desk.refused(old.run_id, [one, checked])


def test_a_pdf_that_is_missing_or_changed_on_disk_is_refused(desk: Desk) -> None:
    cases = desk.cases(1, 2)
    old = desk.run(cases, h.good_models(2))
    path = desk.settings.eval_dataset_dir / "results-002.pdf"
    path.write_bytes(b"other")
    assert "results-002" in (why := desk.refused(old.run_id, cases)) and "has changed" in why
    path.unlink()
    assert "missing file" in desk.refused(old.run_id, cases)


def test_a_deny_list_that_cannot_be_read_is_refused(desk: Desk) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1))
    desk.settings.tone_denylist_file = Path("none.txt")
    assert "none.txt" in desk.refused(old.run_id, cases)

    bad = desk.settings.eval_dataset_dir / "deny.txt"
    bad.write_text("!\n", encoding="utf-8")
    desk.settings.tone_denylist_file = bad
    assert "line 1" in desk.refused(old.run_id, cases)


def test_a_save_that_fails_halfway_leaves_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = desk.cases(1)
    old = desk.run(cases, h.good_models(1))
    before = desk.everything()

    def gone(*args: Any, **kw: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(rescore_module, "finish_run", gone)
    with pytest.raises(ConnectionError):
        desk.again(old.run_id, cases)
    assert desk.everything() == before
