"""`pdfsum eval run`, `rescore`, `runs` and `accept`: the evaluation gate."""

import getpass
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

import typer
from sqlalchemy import Row
from sqlalchemy.exc import SQLAlchemyError

from pdfsum.config import Settings, get_settings
from pdfsum.db.eval_runs import RESCORED_FROM, accept_run, baseline, latest_runs
from pdfsum.db.llm_calls import database_problem
from pdfsum.evals.budget import Budget
from pdfsum.evals.case_run import CaseToRun, Models
from pdfsum.evals.cases import CasesError, load_facts
from pdfsum.evals.commands import (
    Provider,
    eval_app,
    manifest_cases,
    need_key,
    open_books,
    stop,
)
from pdfsum.evals.gate import GATE_PROVIDER
from pdfsum.evals.interrupt import HOW_TO_STOP, sigterm_like_ctrl_c
from pdfsum.evals.report import REPORTS_DIR, verdict
from pdfsum.evals.rescore import CannotRescore
from pdfsum.evals.rescore import rescore as rescore_run
from pdfsum.evals.run import EvalRun, problems_before, run_eval, usual_calls
from pdfsum.evals.thresholds import Thresholds, ThresholdsError, load_thresholds
from pdfsum.llm.factory import make_llm_client
from pdfsum.logging import configure_logging

_RUNS_SHOWN = 20


def _cases_to_run(settings: Settings) -> list[CaseToRun]:
    """Every case with its answer key. One that cannot be read stops the run: it may belong to
    a reviewed case, which would then silently not count."""
    cases, problems = [], []
    for case in manifest_cases():
        try:
            facts = load_facts(case, long_doc_pages=settings.long_doc_pages)
        except CasesError as exc:
            problems.append(str(exc))
        else:
            cases.append(CaseToRun(case, facts))
    if problems:
        raise stop("\n".join([*problems, "Nothing was run. Correct this first."]))
    if not cases:
        raise stop("The test set is empty. Add announcements with `eval add` first.")
    return cases


def _limits(settings: Settings) -> Thresholds:
    try:
        return load_thresholds(settings.eval_thresholds_file)
    except ThresholdsError as exc:
        raise stop(str(exc)) from exc


def _announce(
    settings: Settings,
    models: Models,
    cases: list[CaseToRun],
    thresholds: Thresholds,
    limit: Decimal,
) -> None:
    reviewed = sum(case.reviewed for case in cases)
    paid = models.provider == GATE_PROVIDER
    typer.echo(
        f"Provider {models.provider}{' (paid)' if paid else ' (free)'}.\n"
        f"Summaries: {models.summary_model}, prompts {settings.prompt_version}. "
        f"Judge: {models.judge_model}, prompts {settings.judge_prompt_version}.\n"
        f"{len(cases)} case(s), {reviewed} with a checked answer key. Usually "
        f"{usual_calls(cases)} model calls; more when a long PDF is split or an answer is asked "
        "for again."
    )
    if not paid:
        typer.echo("This is a trial run: only Claude runs count, so it cannot pass.")
        return
    typer.echo(
        f"No more calls are made once US${limit} is spent (--max-cost-usd). Calls "
        "already under way still finish."
    )
    if reviewed < thresholds.min_reviewed_cases:
        typer.echo(
            f"This run cannot pass: it needs {thresholds.min_reviewed_cases} cases with a "
            "checked answer key."
        )


@eval_app.command("run")
def run(
    provider: Annotated[
        Provider,
        typer.Option(
            help="Who summarises and judges. anthropic is paid, and only it can pass. "
            "LLM_PROVIDER is not used here."
        ),
    ] = Provider.ollama,
    max_cost_usd: Annotated[
        float | None,
        typer.Option(
            "--max-cost-usd",
            help="Make no more model calls once this much is spent; the run then fails as "
            "incomplete. Default: max_cost_usd in EVAL_THRESHOLDS_FILE.",
        ),
    ] = None,
) -> None:
    """Summarise and judge every case, then pass or fail the prompt and model."""
    configure_logging()
    settings = get_settings().model_copy(update={"llm_provider": provider.value})
    thresholds = _limits(settings)
    limit = Decimal(str(thresholds.max_cost_usd if max_cost_usd is None else max_cost_usd))
    cases = _cases_to_run(settings)
    need_key(settings)
    prices, engine = open_books(settings)
    try:
        try:
            Budget(limit, prices)
        except ValueError as exc:
            raise stop("--max-cost-usd must be a number above 0.") from exc
        # Every call is written to llm_calls, so none is made without somewhere to write it.
        problem = database_problem(engine)
        if problem is not None:
            raise stop(problem)
        models = Models(*make_llm_client(settings, "summary"), *make_llm_client(settings, "judge"))
        problems = problems_before(settings, models, cases, prices)
        if problems:
            raise stop("\n".join([*problems, "Nothing was run. Correct this first."]))
        _announce(settings, models, cases, thresholds, limit)
        typer.echo(HOW_TO_STOP)

        # Imported here: loading the Langfuse SDK is slow, and the healthcheck runs every 15 s.
        from pdfsum.tracing.langfuse_tracer import make_tracer

        tracer = make_tracer(settings)
        try:
            with sigterm_like_ctrl_c():
                ended = run_eval(
                    settings,
                    engine,
                    tracer,
                    models,
                    cases,
                    thresholds,
                    max_cost_usd=limit,
                    reports_dir=REPORTS_DIR,
                    echo=typer.echo,
                )
        finally:
            tracer.shutdown()
    except SQLAlchemyError as exc:
        raise stop(f"The database could not be used ({type(exc).__name__}).") from exc
    finally:
        engine.dispose()
    _show_end(ended)
    if not ended.gate.passed:
        raise typer.Exit(1)


@eval_app.command("rescore")
def rescore(
    run_id: Annotated[UUID, typer.Argument(help="The run's id (`eval runs` lists them).")],
) -> None:
    """Check a finished run's saved summaries again, free: today's checks and limits, no model."""
    configure_logging()
    settings = get_settings()
    thresholds = _limits(settings)
    cases = _cases_to_run(settings)
    _, engine = open_books(settings)
    try:
        problem = database_problem(engine)
        if problem is not None:
            raise stop(problem)
        ended = rescore_run(
            settings,
            engine,
            run_id,
            cases,
            thresholds,
            reports_dir=REPORTS_DIR,
            echo=typer.echo,
        )
    except CannotRescore as exc:
        raise stop(f"Not re-scored, and nothing was written:\n{exc}") from exc
    except SQLAlchemyError as exc:
        raise stop(f"The database could not be used ({type(exc).__name__}).") from exc
    finally:
        engine.dispose()
    _show_end(ended)
    if not ended.gate.passed:
        raise typer.Exit(1)


def _show_end(ended: EvalRun) -> None:
    typer.echo(f"\n{verdict(ended.provider, ended.gate)}: {ended.run_name}")
    for reason in ended.gate.reasons:
        typer.echo(f"- {reason}")
    if ended.not_run:
        typer.echo(f"Not finished: {', '.join(ended.not_run)}")
    if ended.left_out:
        typer.echo("Cases of the last accepted run that were not compared:")
        for item in ended.left_out:
            typer.echo(f"- {item.case_id}: {item.reason}")
    if ended.report_path is not None:
        typer.echo(f"Report: {ended.report_path}")
    if (budget := ended.budget) is None:
        typer.echo("No model was called, cost US$0.")
    else:
        typer.echo(
            f"{budget.calls} call(s), {budget.input_tokens} input tokens, {budget.output_tokens} "
            f"output tokens, cost US${budget.spent_usd}."
        )
    if ended.gate.passed:
        typer.echo(f"To make it the baseline: pdfsum eval accept {ended.run_id}")


def _state(row: Row[Any]) -> str:
    if row.finished_at is None:
        return "unfinished"
    if row.provider != GATE_PROVIDER:
        return "trial run"
    return "passed" if row.passed else "failed"


@eval_app.command("runs")
def runs() -> None:
    """List the latest runs, newest first, with their ids."""
    configure_logging()
    _, engine = open_books(get_settings())
    try:
        with engine.connect() as conn:
            rows = latest_runs(conn, _RUNS_SHOWN)
            current = baseline(conn)
    except SQLAlchemyError as exc:
        problem = database_problem(engine) or f"The runs cannot be read ({type(exc).__name__})."
        raise stop(problem) from exc
    finally:
        engine.dispose()
    if not rows:
        typer.echo("There are no runs yet.")
    for row in rows:
        accepted = f"  accepted by {row.accepted_by}" if row.accepted_at is not None else ""
        mark = "  (baseline)" if current is not None and current.id == row.id else ""
        old = (row.aggregate_scores or {}).get(RESCORED_FROM)
        again = f"  re-score of {old}" if old is not None else ""
        typer.echo(f"{row.id}  {row.run_name}  {_state(row)}{again}{accepted}{mark}")


@eval_app.command("accept")
def accept(
    run_id: Annotated[UUID, typer.Argument(help="The run's id (`eval runs` lists them).")],
    by: Annotated[
        str | None, typer.Option("--by", help="Who accepts. Default: the OS user.")
    ] = None,
) -> None:
    """Make a passed Claude run the baseline that later runs are compared with."""
    configure_logging()
    try:
        person = by or getpass.getuser()
    except (KeyError, OSError, ImportError) as exc:  # a container user without a name
        raise stop("Say who accepts the run: --by <name>.") from exc
    _, engine = open_books(get_settings())
    try:
        with engine.begin() as conn:
            answer = accept_run(conn, run_id, person)
            current = baseline(conn)
    except SQLAlchemyError as exc:
        raise stop(database_problem(engine) or f"Not accepted ({type(exc).__name__}).") from exc
    finally:
        engine.dispose()
    if answer.problem is not None:
        raise stop(f"Not accepted: {answer.problem}")
    if answer.already is not None:
        who, when = answer.already
        typer.echo(f"Nothing changed: {who} accepted this run on {when:%Y-%m-%d %H:%M}.")
    else:
        typer.echo(f"Accepted by {person}.")
    if current is not None:
        typer.echo(f"The baseline is {current.run_name}.")
