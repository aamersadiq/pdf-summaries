"""`pdfsum eval run`: every case of the test set, then the gate, the report and Langfuse.

The order matters. Each case is saved as soon as it ends. At the end the gate decides, Postgres
gets the result, and only then the report and Langfuse, which can fail without changing it.

A run that stopped early, or whose results could not be saved, is never a pass.
"""

import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

import structlog
from sqlalchemy import Engine

from pdfsum.checks.checks import load_denylist
from pdfsum.config import Settings
from pdfsum.db.eval_runs import finish_run, save_case, save_report_path, start_run
from pdfsum.db.llm_calls import call_row, record_case_calls
from pdfsum.evals.baseline import (
    Baseline,
    CaseKey,
    Judged,
    LeftOut,
    SharedCases,
    load_baseline,
    share_cases,
)
from pdfsum.evals.budget import Budget, BudgetedClient
from pdfsum.evals.case_run import CaseRun, CaseRunner, CaseToRun, ModelNames, Models
from pdfsum.evals.cases import DATASET, verify_dataset
from pdfsum.evals.gate import GATE_PROVIDER, GateResult, RunAggregate, aggregate, evaluate_gate
from pdfsum.evals.interrupt import finish_first
from pdfsum.evals.recording import cost_not_recorded
from pdfsum.evals.report import RunReport, render_report, write_report
from pdfsum.evals.thresholds import Thresholds
from pdfsum.llm.costs import Prices, load_prices
from pdfsum.summarise.prompts import load_prompt
from pdfsum.tracing.tracer import Experiment, Tracer

GATE_SCORE = "gate_passed"
STOPPED = "The run was stopped"
"""How the reason of a run that stopped early begins. A re-score keeps such a reason."""
_MAX_COMMENT = 2000

log = structlog.get_logger(__name__)


class EvalRun(NamedTuple):
    """How a run ended."""

    run_id: UUID
    run_name: str
    provider: str
    gate: GateResult
    report_path: Path | None
    """None when the report could not be written."""
    budget: Budget | None
    """None: no model could be called (a re-score)."""
    cases: list[CaseRun]
    not_run: list[str]
    left_out: list[LeftOut]
    """The cases that counted in the last accepted run and were not compared, and why."""


class Decision(NamedTuple):
    """The gate's answer and everything it was made from."""

    reviewed: RunAggregate
    unreviewed: RunAggregate
    shared: SharedCases
    gate: GateResult
    scores: dict[str, Any]
    """``eval_runs.aggregate_scores``."""


def decide(
    names: ModelNames,
    judge_prompt_version: str,
    keys: Sequence[CaseKey],
    done: Sequence[CaseRun],
    baseline: Baseline | None,
    thresholds: Thresholds,
    *,
    stopped: str | None,
) -> Decision:
    """Hold the cases that were ``done`` to the limits. ``keys`` are all cases of the test set.

    ``stopped`` says why the run ended early; such a run never passes.
    """
    provider, results = names.provider, [run.result for run in done]
    reviewed = aggregate(results, provider=provider, cases_total=len(keys))
    unreviewed = aggregate(results, provider=provider, cases_total=len(keys), reviewed=False)
    shared = share_cases(
        Judged(provider, names.judge_model, judge_prompt_version, keys, results), baseline
    )
    gate = evaluate_gate(reviewed, shared.before, thresholds, current_on_shared=shared.now)
    if stopped is not None:
        gate = GateResult(False, [stopped, *gate.reasons])
    scores = {
        "reviewed": reviewed.model_dump(),
        "unreviewed": unreviewed.model_dump(),
        "baseline": {
            "run_id": None if baseline is None else str(baseline.run_id),
            "note": shared.note,
            "left_out": [item._asdict() for item in shared.left_out],
            "now": None if shared.now is None else shared.now.model_dump(),
            "before": None if shared.before is None else shared.before.model_dump(),
        },
    }
    return Decision(reviewed, unreviewed, shared, gate, scores)


def usual_calls(cases: Sequence[CaseToRun]) -> int:
    """One summary and one faithfulness call per case, and one for coverage if it has a key."""
    return sum(2 if case.facts is None else 3 for case in cases)


def problems_before(
    settings: Settings, models: Models, cases: Sequence[CaseToRun], prices: Prices
) -> list[str]:
    """What would spoil the run, found before any money is spent."""
    problems = verify_dataset([to_run.case for to_run in cases], settings.eval_dataset_dir)
    prompts = [(name, settings.prompt_version) for name in ("summarise", "section", "combine")]
    prompts += [
        (name, settings.judge_prompt_version) for name in ("judge_faithfulness", "judge_coverage")
    ]
    for name, version in prompts:
        try:
            load_prompt(name, version, settings.prompts_dir)
        except (OSError, UnicodeDecodeError):
            problems.append(
                f"The prompt {settings.prompts_dir / f'{name}_{version}.md'} cannot be read."
            )
    try:
        load_denylist(settings.tone_denylist_file)
    except (OSError, ValueError) as exc:
        problems.append(f"TONE_DENYLIST_FILE {settings.tone_denylist_file} cannot be read: {exc}")
    if GATE_PROVIDER in models.provider:
        # An unlisted model would cost 0 in our books, and the spending limit would never stop it.
        problems += [
            f"PRICES_FILE has no price for {model}, so the spending limit could not work."
            for model in dict.fromkeys((models.summary_model, models.judge_model))
            if model not in prices
        ]
    return problems


def run_eval(
    settings: Settings,
    engine: Engine,
    tracer: Tracer,
    models: Models,
    cases: Sequence[CaseToRun],
    thresholds: Thresholds,
    *,
    max_cost_usd: Decimal,
    reports_dir: Path,
    echo: Callable[[str], None],
) -> EvalRun:
    """Run every case and judge the result. Check ``problems_before`` first."""
    prices = load_prices(settings.prices_file)
    denylist = load_denylist(settings.tone_denylist_file)
    budget = Budget(max_cost_usd, prices)
    clock, started = time.monotonic(), datetime.now(UTC)
    provider = models.provider
    keys = [to_run.key for to_run in cases]
    with engine.begin() as conn:
        # Read now: the run is compared with the baseline of the moment it began.
        baseline = load_baseline(conn)
        run_id, run_name = start_run(
            conn,
            file_name(f"{settings.prompt_version}-{models.summary_model}-{started:%Y%m%d-%H%M}"),
            taken=lambda name: (reports_dir / f"{name}.md").exists(),
            provider=provider,
            model=models.summary_model,
            prompt_version=settings.prompt_version,
            judge_model=models.judge_model,
            judge_prompt_version=settings.judge_prompt_version,
            thresholds=thresholds.model_dump(),
            cases=[key.model_dump() for key in keys],
        )
    echo(f"Run {run_name} (id {run_id})")
    experiment = tracer.experiment(
        dataset=DATASET,
        experiment_id=str(run_id),  # so two runs can never be mixed up, whatever their names
        name=run_name,
        metadata={
            "provider": provider,
            "model": models.summary_model,
            "prompt_version": settings.prompt_version,
            "judge_model": models.judge_model,
            "judge_prompt_version": settings.judge_prompt_version,
        },
    )
    runner = CaseRunner(
        settings,
        models._replace(
            summary=BudgetedClient(models.summary, budget),
            judge=BudgetedClient(models.judge, budget),
        ),
        budget,
        prices,
        denylist,
        tracer,
        experiment,
    )

    def save(run: CaseRun) -> bool:
        """Write what the case cost and gave, or say on screen what could not be written."""
        with finish_first():
            problem = _save(engine, run_id, run, settings, thresholds, prices)
            if problem is not None:
                echo(problem)
        return problem is None

    done: list[CaseRun] = []
    stopped: str | None = None
    for number, to_run in enumerate(cases, start=1):
        run = CaseRun(to_run)
        try:
            runner.run(run)
        except BaseException:  # told to stop: keep the record of what was paid for
            run.stopped = True
            save(run)
            raise
        if not save(run):
            stopped = (
                f"{STOPPED}: the results or costs of {run.case_id} could not be written "
                "to the database."
            )
            break
        if run.stopped or budget.refused:
            stopped = (
                f"{STOPPED} at its spending limit of US${max_cost_usd} "
                f"(spent: US${budget.spent_usd:.4f})."
            )
            break
        done.append(run)
        echo(f"[{number}/{len(cases)}] {_progress(run)}")

    decision = decide(
        models.names,
        settings.judge_prompt_version,
        keys,
        done,
        baseline,
        thresholds,
        stopped=stopped,
    )
    gate = decision.gate
    if not _finish(engine, run_id, gate, decision.scores):
        lost = (
            "The result could not be written to the database, so the run counts as unfinished "
            "and cannot be accepted."
        )
        echo(lost)
        gate = GateResult(False, [lost, *gate.reasons])

    not_run = not_finished(cases, done)
    report_path = save_report(
        engine,
        reports_dir,
        RunReport(
            run_id,
            run_name,
            models.names,
            settings.prompt_version,
            settings.judge_prompt_version,
            started,
            time.monotonic() - clock,
            thresholds,
            decision.reviewed,
            decision.unreviewed,
            decision.shared,
            gate,
            done,
            not_run,
            budget,
        ),
        echo,
    )
    _post_gate(tracer, experiment, gate)
    return EvalRun(
        run_id,
        run_name,
        provider,
        gate,
        report_path,
        budget,
        done,
        not_run,
        decision.shared.left_out,
    )


def not_finished(cases: Sequence[CaseToRun], done: Sequence[CaseRun]) -> list[str]:
    finished = {run.case_id for run in done}
    return [to_run.case.case_id for to_run in cases if to_run.case.case_id not in finished]


def file_name(text: str) -> str:
    """The run's name is also a file name, and an Ollama model has a colon in its name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text)


def _progress(run: CaseRun) -> str:
    if run.error is not None:
        return f"{run.case_id}: error: {run.error}"
    result = run.result
    coverage = "-" if result.coverage is None else f"{result.coverage:.2f}"
    return (
        f"{run.case_id}: faithfulness {result.faithfulness}, coverage {coverage}, "
        f"format {result.format}, numbers {result.numbers} ({run.seconds:.0f} s)"
    )


def _save(
    engine: Engine,
    run_id: UUID,
    run: CaseRun,
    settings: Settings,
    thresholds: Thresholds,
    prices: Prices,
) -> str | None:
    """Write a case's calls, then its results. Returns what went wrong, in words.

    Two transactions: what was paid for is kept even if the results cannot be stored.
    """
    calls = (
        (run.summary_calls, settings.prompt_version),
        (run.judge_calls, settings.judge_prompt_version),
    )
    try:
        with engine.begin() as conn:
            for records, version in calls:
                record_case_calls(conn, run.case_id, records, version, prices, eval_run_id=run_id)
    except Exception as exc:
        rows = [call_row(call, version, prices) for records, version in calls for call in records]
        return f"{cost_not_recorded(run.case_id, rows, exc)}."
    if run.stopped:
        return None  # half a case is no result
    try:
        with engine.begin() as conn:
            save_case(conn, run_id, run.case_id, run.rows(thresholds.min_faithfulness))
    except Exception as exc:
        log.error("eval_results_not_saved", case_id=run.case_id, error=type(exc).__name__)
        return f"The results of {run.case_id} could not be saved ({type(exc).__name__})."
    return None


def _finish(engine: Engine, run_id: UUID, gate: GateResult, scores: dict[str, Any]) -> bool:
    """Complete the run's row. Tried twice: the whole run was paid for."""
    for _ in range(2):
        try:
            with engine.begin() as conn:
                finish_run(
                    conn,
                    run_id,
                    passed=gate.passed,
                    reasons=gate.reasons,
                    aggregate_scores=scores,
                )
            return True
        except Exception as exc:
            log.error("eval_run_not_saved", eval_run_id=str(run_id), error=type(exc).__name__)
    return False


def save_report(
    engine: Engine, folder: Path, report: RunReport, echo: Callable[[str], None]
) -> Path | None:
    """Write the report and note where it is. A failure is only said: the result stands."""
    try:
        path = write_report(folder, report.run_name, render_report(report))
    except Exception as exc:
        log.exception("eval_report_not_written")
        echo(
            f"The report could not be written ({type(exc).__name__}). The result is in the "
            "database (eval_runs, eval_results)."
        )
        return None
    try:
        with engine.begin() as conn:
            save_report_path(conn, report.run_id, path.as_posix())
    except Exception as exc:
        log.error("eval_report_path_not_saved", error=type(exc).__name__)
    return path


def _post_gate(tracer: Tracer, experiment: Experiment, gate: GateResult) -> None:
    comment = " ".join(gate.reasons) or "Every limit holds."
    try:
        tracer.score_experiment(
            experiment, name=GATE_SCORE, value=gate.passed, comment=comment[:_MAX_COMMENT]
        )
    except Exception as exc:
        log.warning("scores_not_posted", error=f"{type(exc).__name__}: {exc}")
