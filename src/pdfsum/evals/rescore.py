"""`pdfsum eval rescore`: a finished run's saved summaries, judged again by code alone.

The automatic checks run again with today's code, and the gate with today's limits. The judge's
marks are copied. No model is called and nothing goes to Langfuse.

It makes a run of its own and leaves the old one as it was. Everything is looked at first: a run
that cannot be re-scored in full is refused, and then nothing is written. Whatever was not
measured in the old run is not measured in the new one either.
"""

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Engine

from pdfsum.checks.checks import load_denylist, run_checks
from pdfsum.config import Settings
from pdfsum.db.eval_runs import (
    CHECKS,
    ERROR,
    NO_SUCH_RUN,
    RESCORED_FROM,
    SUMMARY,
    ResultRow,
    find_run,
    finish_run,
    save_case,
    saved_rows,
    start_run,
)
from pdfsum.evals.baseline import REMOVED, CaseKey, load_baseline, what_changed
from pdfsum.evals.case_run import CaseRun, CaseToRun, ModelNames
from pdfsum.evals.cases import verify_dataset
from pdfsum.evals.judge import Coverage, Faithfulness
from pdfsum.evals.online import FAITHFULNESS
from pdfsum.evals.report import RescoredFrom, RunReport
from pdfsum.evals.run import STOPPED, EvalRun, decide, file_name, not_finished, save_report
from pdfsum.evals.thresholds import Thresholds
from pdfsum.pdf.tools import PdfUnreadable, page_texts
from pdfsum.summarise.schema import Summary


class CannotRescore(Exception):
    """The run cannot be re-scored. The message says why; nothing was written."""


def rescore(
    settings: Settings,
    engine: Engine,
    run_id: UUID,
    cases: Sequence[CaseToRun],
    thresholds: Thresholds,
    *,
    reports_dir: Path,
    echo: Callable[[str], None],
) -> EvalRun:
    """Make a new run from the saved summaries of ``run_id``. ``cases`` is today's test set."""
    clock, started = time.monotonic(), datetime.now(UTC)
    with engine.connect() as conn:
        old = find_run(conn, run_id)
        if old is None:
            raise CannotRescore(NO_SUCH_RUN)
        if old.finished_at is None:
            raise CannotRescore(f"{old.run_name} did not finish, so it has no full results.")
        saved = saved_rows(conn, run_id)
        baseline = load_baseline(conn)
    keys = [CaseKey.model_validate(case) for case in old.cases]
    if problems := _test_set_changes(keys, [to_run.key for to_run in cases]):
        raise CannotRescore(
            "\n".join([*problems, "The judge's marks only hold for the test set of that run."])
        )
    if problems := verify_dataset([to_run.case for to_run in cases], settings.eval_dataset_dir):
        raise CannotRescore("\n".join(problems))
    try:
        denylist = load_denylist(settings.tone_denylist_file)
    except (OSError, UnicodeDecodeError) as exc:
        raise CannotRescore(
            f"TONE_DENYLIST_FILE {settings.tone_denylist_file} cannot be read."
        ) from exc

    echo(
        f"Re-scoring {old.run_name} (id {run_id}): its saved summaries, with today's checks and "
        "limits. No model is called, so it costs US$0."
    )
    done: list[CaseRun] = []
    for to_run in cases:
        try:
            run = _checked_again(to_run, saved.get(to_run.case.case_id, []), settings, denylist)
        except CannotRescore as exc:
            problems.append(f"{to_run.case.case_id}: {exc}")
        else:
            if run is not None:
                done.append(run)
    if problems:
        raise CannotRescore("\n".join(problems))

    names = ModelNames(old.provider, old.model, old.judge_model)
    decision = decide(
        names,
        old.judge_prompt_version,
        keys,
        done,
        baseline,
        thresholds,
        # A run that ended early stays failed, even if every case happens to have its results.
        stopped=next((reason for reason in old.reasons if reason.startswith(STOPPED)), None),
    )
    with engine.begin() as conn:  # one transaction: the new run is there in full or not at all
        new_id, new_name = start_run(
            conn,
            file_name(f"{old.run_name}-rescored-{started:%Y%m%d-%H%M}"),
            taken=lambda name: (reports_dir / f"{name}.md").exists(),
            provider=old.provider,
            model=old.model,
            prompt_version=old.prompt_version,
            judge_model=old.judge_model,
            judge_prompt_version=old.judge_prompt_version,
            thresholds=thresholds.model_dump(),
            cases=old.cases,
        )
        for run in done:
            fresh = run.rows(thresholds.min_faithfulness)
            save_case(
                conn,
                new_id,
                run.case_id,
                [row for row in fresh if row.check_name in CHECKS]
                + [row for row in saved[run.case_id] if row.check_name not in CHECKS],
            )
        finish_run(
            conn,
            new_id,
            passed=decision.gate.passed,
            reasons=decision.gate.reasons,
            aggregate_scores={**decision.scores, RESCORED_FROM: str(run_id)},
        )
    echo(f"Run {new_name} (id {new_id})")

    not_run = not_finished(cases, done)
    report_path = save_report(
        engine,
        reports_dir,
        RunReport(
            new_id,
            new_name,
            names,
            old.prompt_version,
            old.judge_prompt_version,
            started,
            time.monotonic() - clock,
            thresholds,
            decision.reviewed,
            decision.unreviewed,
            decision.shared,
            decision.gate,
            done,
            not_run,
            budget=None,
            rescored_from=RescoredFrom(run_id, old.run_name),
        ),
        echo,
    )
    return EvalRun(
        new_id,
        new_name,
        names.provider,
        decision.gate,
        report_path,
        None,
        done,
        not_run,
        decision.shared.left_out,
    )


def _test_set_changes(then: Sequence[CaseKey], now: Sequence[CaseKey]) -> list[str]:
    old, new = ({key.case_id: key for key in keys} for keys in (then, now))
    problems = [
        f"{case_id}: {', and '.join(changes)}"
        for case_id, key in old.items()
        if (changes := [REMOVED] if case_id not in new else what_changed(key, new[case_id]))
    ]
    return problems + [f"{case_id}: added to the test set" for case_id in new if case_id not in old]


def _checked_again(
    to_run: CaseToRun, saved: Sequence[ResultRow], settings: Settings, denylist: list[str]
) -> CaseRun | None:
    """The case with its old marks and new checks. None: the old run never got to it."""
    rows = {row.check_name: row for row in saved}
    measured = rows.keys() - {SUMMARY}
    if not measured:
        return None
    if len(rows) < len(saved):
        twice = next(name for name in rows if sum(row.check_name == name for row in saved) > 1)
        raise CannotRescore(f"it has more than one {twice} row, so it is not clear which counts.")
    if SUMMARY not in rows and measured != {ERROR}:
        raise CannotRescore("its summary was not saved, so it cannot be checked again.")

    run = CaseRun(to_run)
    try:
        if ERROR in rows:
            run.error = rows[ERROR].details["reason"]
        if (grade := rows.get(FAITHFULNESS)) is not None:
            run.grade = Faithfulness.model_validate({**grade.details, FAITHFULNESS: grade.score})
        if (coverage := rows.get("coverage")) is not None:
            hits = rows["must_not_include_hits"].details["hits"]
            run.coverage = Coverage(**coverage.details, must_not_include_hits=hits)
        if SUMMARY in rows:
            run.summary = Summary.model_validate(rows[SUMMARY].details)
    except (ValidationError, KeyError, TypeError) as exc:
        raise CannotRescore(f"its saved results cannot be read ({type(exc).__name__}).") from exc
    if run.summary is not None:
        try:
            texts = page_texts(settings.eval_dataset_dir / to_run.case.filename)
        except PdfUnreadable as exc:
            raise CannotRescore(f"its PDF cannot be read: {exc}") from exc
        run.checks = run_checks(run.summary, len(texts), texts, settings, denylist)
    return run
