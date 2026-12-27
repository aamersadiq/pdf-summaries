import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as package_version
from pathlib import Path
from types import FrameType
from typing import Annotated, Any
from uuid import UUID

import psycopg
import structlog
import typer
from psycopg import errors
from pydantic import ValidationError
from sqlalchemy import ColumnElement, Connection, Engine, Row, select
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError

from pdfsum.config import Settings, get_settings
from pdfsum.db import documents as repo
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import DocStatus, ReviewState, documents, eval_results
from pdfsum.db.spending import LiveSpend
from pdfsum.db.status import Status, read_status
from pdfsum.evals import gate_commands  # noqa: F401 - adds run, rescore, runs and accept to eval_app
from pdfsum.evals.commands import eval_app
from pdfsum.evals.interrupt import signal_handlers
from pdfsum.evals.online import FAITHFULNESS, describe_grade, make_judge
from pdfsum.init_env import EnvChanged
from pdfsum.init_env import init_env as write_env
from pdfsum.llm.costs import is_paid
from pdfsum.logging import configure_logging
from pdfsum.person import person_deciding
from pdfsum.pipeline.worker import ProviderNotReady, Worker, clear_heartbeat, make_summarise
from pdfsum.review.service import (
    FAKE_MODEL,
    REVIEW_SCORE,
    TAKEN_DOWN,
    Decision,
    apply_decision,
    summary_code,
    take_down,
)
from pdfsum.text import shorten
from pdfsum.tracing.tracer import Tracer

app = typer.Typer(help="Summarise ASX announcement PDFs.", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Summarise ASX announcement PDFs."""


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(package_version("pdfsum"))


@app.command("init-env")
def init_env(
    path: Annotated[
        Path, typer.Option(help="The file to write. `.env.example` sits beside it.")
    ] = Path(".env"),
) -> None:
    """Write .env from .env.example with random secrets. Safe to run again."""
    example = path.with_name(".env.example")
    if not example.exists():
        typer.echo(f"Cannot find {example}.", err=True)
        raise typer.Exit(1)
    try:
        result = write_env(path, example)
    except EnvChanged as exc:
        typer.echo(f"{exc} Run the command again.", err=True)
        raise typer.Exit(1) from exc
    values = result.values
    typer.echo(f"Wrote {path}.")
    typer.echo(f"Langfuse: http://localhost:{values.get('LANGFUSE_WEB_PORT', '3000')}")
    typer.echo(f"Admin email: {values.get('LANGFUSE_INIT_USER_EMAIL', '')}")
    if "LANGFUSE_INIT_USER_PASSWORD" in result.generated:
        typer.echo(f"Admin password: {values['LANGFUSE_INIT_USER_PASSWORD']} (shown once)")
    else:
        typer.echo("Admin password: unchanged, see LANGFUSE_INIT_USER_PASSWORD in .env")


def _engine(settings: Settings) -> Engine:
    return make_engine(
        settings.database_url.get_secret_value(),
        timeout_seconds=settings.database_timeout_seconds,
    )


def _worker() -> tuple[Tracer, Engine, Worker]:
    """Logging, settings, database, summariser and tracer, as every worker command needs them."""
    # Imported here: loading the Langfuse SDK is slow, and the healthcheck runs every 15 s.
    from pdfsum.tracing.langfuse_tracer import make_tracer

    configure_logging()
    settings = get_settings()
    try:
        summarise = make_summarise(settings)
    except ProviderNotReady as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    engine = _engine(settings)
    tracer = make_tracer(settings)
    return tracer, engine, Worker(settings, engine, summarise, tracer, judge=make_judge(settings))


# Slack on top of the longest gap between beats (see ``healthcheck``).
_HEARTBEAT_MARGIN_SECONDS = 60


@app.command()
def healthcheck() -> None:
    """Exit 0 while the worker's heartbeat is fresh, else 1 (the compose healthcheck)."""
    settings = get_settings()
    path = settings.heartbeat_file
    # The worker beats at every model call, so the longest silence is one call (it may take
    # up to LLM_TIMEOUT_SECONDS) or one idle poll wait. "Stale" means longer than that.
    limit = (
        max(2 * settings.poll_interval_seconds, settings.llm_timeout_seconds)
        + _HEARTBEAT_MARGIN_SECONDS
    )
    try:
        age = time.time() - path.stat().st_mtime
    except FileNotFoundError:
        typer.echo(f"No heartbeat yet at {path}: the worker has not started its loop.")
        raise typer.Exit(1) from None
    if age > limit:
        typer.echo(f"Heartbeat is stale: {age:.0f}s old (limit {limit:.0f}s). The loop is stuck.")
        raise typer.Exit(1)
    typer.echo(f"Healthy: heartbeat {age:.0f}s old.")


@contextmanager
def _stop_on_signal() -> Iterator[threading.Event]:
    """Ctrl+C and SIGTERM (``docker compose stop``) set the event; the worker does the rest."""
    stop = threading.Event()

    def request_stop(signum: int, _frame: FrameType | None) -> None:
        stop.set()  # first: writing a log line can block
        structlog.get_logger().info("stop_requested", signal=signal.Signals(signum).name)

    with signal_handlers(request_stop, signal.SIGINT, signal.SIGTERM):
        yield stop


@app.command()
def run() -> None:
    """Run the worker: repair interrupted moves, then scan input/ every POLL_INTERVAL_SECONDS."""
    # First, before anything can fail: a restarted container keeps its /tmp, and an old
    # heartbeat would make a worker that cannot start look healthy.
    clear_heartbeat(get_settings())
    with _stop_on_signal() as stop:
        tracer, engine, worker = _worker()
        try:
            worker.run_forever(stop)
        finally:
            tracer.shutdown()
            engine.dispose()


@app.command()
def process(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="The PDF.")],
) -> None:
    """Summarise one file now, then file it in processed/ or failed/ like any other.

    Ctrl+C gives it STOP_GRACE_SECONDS to finish, then cuts the call and gives it back.
    """
    with _stop_on_signal() as stop:
        tracer, engine, worker = _worker()
        try:
            result = worker.process_file(file, stop)
        finally:
            tracer.shutdown()
            engine.dispose()
    typer.echo(f"{result.document_id}: {result.status}")
    if result.last_error:
        typer.echo(f"Reason: {result.last_error}")
    typer.echo(f"File: {result.file_path}")
    stopped = stop.is_set() and result.status == DocStatus.pending
    if stopped:
        typer.echo("Stopped before it was done. It is pending again, and the worker picks it up.")
    elif result.status == DocStatus.pending and worker.spending_stopped:
        typer.echo(f"{worker.spending_stopped}. It is pending, and the worker picks it up later.")
    elif result.status == DocStatus.pending:
        typer.echo("It is pending, and the worker tries it again.")
    if result.status in (DocStatus.pending, DocStatus.failed):
        raise typer.Exit(1)


@app.command()
def retry(document_id: Annotated[UUID, typer.Argument(help="The document's id.")]) -> None:
    """Try a failed document again. Its file is read from where it is (usually failed/)."""
    configure_logging()
    engine = _engine(get_settings())
    try:
        with engine.begin() as conn:
            row = repo.find_by_id(conn, document_id)
            damaged_id = repo.damaged_id(row) if row is not None else None
            holder = repo.find_by_asx_id(conn, damaged_id) if damaged_id is not None else None
            problem = _cannot_retry(row, holder)
            if problem is None:
                repo.reset_for_retry(conn, document_id, asx_id=damaged_id)
    except IntegrityError:  # the worker registered a PDF with that ID this very moment
        problem = f"announcement_id_conflict: {damaged_id} now belongs to another document."
    finally:
        engine.dispose()
    if problem is not None:
        typer.echo(problem, err=True)
        raise typer.Exit(1)
    typer.echo(f"{document_id}: pending. The worker picks it up on its next scan.")


def _cannot_retry(row: Row[Any] | None, holder: Row[Any] | None = None) -> str | None:
    """Why not, or None. ``holder`` has the announcement ID that this row gave up."""
    if row is None:
        return "No document has that id."
    if row.status != DocStatus.failed:
        return f"The document is {row.status}. Only failed documents can be retried."
    if repo.waits_for_drop(row) and (
        row.asx_announcement_id is None or not Path(row.file_path).exists()
    ):
        return (
            f"Its own PDF is gone ({row.last_error}). "
            f"Drop the PDF into input/ as {row.original_name}."
        )
    if holder is not None:
        return (
            f"announcement_id_conflict: {holder.asx_announcement_id} now belongs to document "
            f"{holder.id} ({holder.status}). This PDF could not be opened ({row.last_error})."
        )
    if row.asx_announcement_id is None and repo.damaged_id(row) is None:
        return (
            f"The document has no announcement ID ({row.last_error}). "
            "Rename the file so it holds the ID and drop it into input/ again."
        )
    if not Path(row.file_path).exists():
        return f"Its file is missing: {row.file_path}."
    return None


_MAX_REASON = 200


@app.command()
def status(
    exit_code: Annotated[
        bool,
        typer.Option(
            "--exit-code",
            help="Exit 1 if a document failed in the last 24 hours, a review waits longer, "
            "the model provider cannot be used, or a spending limit is reached.",
        ),
    ] = False,
) -> None:
    """Show how many documents there are, what failed and what waits for a person.

    Exits 2 if the database cannot be read.
    """
    configure_logging()
    # No message holds the error's own text: that may have the address or the password in it.
    try:
        settings = get_settings()
        engine = _engine(settings)
    except ValidationError as exc:
        names = ", ".join(sorted({str(e["loc"][0]).upper() for e in exc.errors() if e["loc"]}))
        typer.echo(f"The settings are not valid: {names or 'see .env.example'}.", err=True)
        raise typer.Exit(2) from exc
    except (SQLAlchemyError, ValueError) as exc:
        typer.echo("DATABASE_URL is not a usable address.", err=True)
        raise typer.Exit(2) from exc
    try:
        with engine.connect() as conn:
            found = read_status(conn)
    except SQLAlchemyError as exc:
        typer.echo(_why_no_status(exc), err=True)
        raise typer.Exit(2) from exc
    finally:
        engine.dispose()
    _show_status(found)
    limit_reached = _show_spend(found.spend, settings)
    if exit_code and (found.needs_attention or limit_reached):
        raise typer.Exit(1)


def _why_no_status(exc: SQLAlchemyError) -> str:
    driver_error = exc.orig if isinstance(exc, DBAPIError) else exc
    name = type(driver_error).__name__
    match driver_error:
        case errors.UndefinedTable() | errors.UndefinedColumn():
            return "The database is not migrated. Run `docker compose run --rm migrate`."
        case errors.QueryCanceled() | errors.LockNotAvailable():
            return f"The database did not answer in time ({name}). Try again later."
        case psycopg.OperationalError():
            return (
                f"The database cannot be reached ({name}). Check that it is running and that "
                "DATABASE_URL is right."
            )
    return f"The database refused to answer ({name})."  # say, no permission to read


def _show_status(found: Status) -> None:
    typer.echo("Documents:")
    for name, count in found.counts.items():
        typer.echo(f"  {name:<11}{count}")
    oldest = "" if found.oldest_wait is None else f" (the oldest for {_age(found.oldest_wait)})"
    typer.echo(f"Waiting for review: {found.waiting}{oldest}")
    typer.echo(f"Failed in the last 24 hours: {found.failed_recently}")
    for failure in found.failures:
        reason = shorten(failure.reason or "no reason recorded", _MAX_REASON)
        typer.echo(f"  {failure.id}  {failure.name}  {reason}")
    _show_more(found.failed_recently - len(found.failures))
    typer.echo(f"Stuck in processing (the lock has run out): {found.stuck}")
    for stuck in found.stuck_documents:
        since = "no lock time" if stuck.expired_for is None else f"{_age(stuck.expired_for)} ago"
        typer.echo(f"  {stuck.id}  {stuck.name}  {since}")
    _show_more(found.stuck - len(found.stuck_documents))
    typer.echo(f"Waiting for the model provider: {found.held_up}")
    for held in found.held_up_documents:
        typer.echo(f"  {held.id}  {held.name}  {shorten(held.reason, _MAX_REASON)}")
    _show_more(found.held_up - len(found.held_up_documents))
    if found.provider_unavailable:
        typer.echo(
            "  The provider cannot be used, so no document is summarised. Put that right in .env "
            'or in the account (see "The worker" in the README). Nothing is lost.'
        )


def _show_spend(spend: LiveSpend, settings: Settings) -> bool:
    """Returns whether a spending limit holds up the documents."""
    daily, monthly = settings.live_daily_limit_usd, settings.live_monthly_limit_usd
    typer.echo(
        f"Spent on live work: US${spend.today_usd:.2f} of US${daily:.2f} today, "
        f"US${spend.month_usd:.2f} of US${monthly:.2f} this month (Sydney time)"
    )
    reached = spend.reached(daily, monthly) if is_paid(settings.llm_provider) else None
    if reached is None:
        return False
    typer.echo(
        f"  The {reached} spending limit is reached, so no document is summarised until "
        f"{'tomorrow' if reached == 'daily' else 'next month'}. Pending documents wait, and "
        f"nothing is lost. To go on sooner, raise LIVE_{reached.upper()}_LIMIT_USD in .env "
        "and restart the worker."
    )
    return True


def _show_more(count: int) -> None:
    if count > 0:
        typer.echo(f"  and {count} more")


def _age(age: timedelta) -> str:
    """``12 min``, ``3 h 20 min`` or ``2 days 5 h``."""
    hours, rest = divmod(max(0, int(age.total_seconds())), 3600)
    days, hours = divmod(hours, 24)
    minutes = rest // 60
    if days:
        return f"{days} day{'s' if days > 1 else ''} {hours} h"
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


app.add_typer(eval_app, name="eval")

review_app = typer.Typer(help="Review summaries held back by the checks.", no_args_is_help=True)
app.add_typer(review_app, name="review")

_DocId = Annotated[UUID, typer.Argument(help="The document's id.")]
_Note = Annotated[str | None, typer.Option(help="Why (kept with the decision).")]
_Code = Annotated[
    str | None,
    typer.Option(
        "--code", help="The code that `review show` printed: decide on that summary only."
    ),
]
_By = Annotated[
    str | None,
    typer.Option("--by", help="Who decides. Default: the OS user (in the container: pdfsum)."),
]


def _since(row: Row[Any] | None) -> list[ColumnElement[bool]]:
    """Only results of the summary the row holds now: written with its save, or later.

    A failed row has no summary of its own, and its ``completed_at`` is the time it failed.
    """
    if row is None or row.completed_at is None or row.status == DocStatus.failed:
        return []
    return [eval_results.c.created_at >= row.completed_at]


def _failed_checks(reasons: list[dict[str, Any]]) -> str:
    return ", ".join(str(r.get("check", "?")) for r in reasons) or "-"


@review_app.command("list")
def review_list() -> None:
    """List the summaries waiting for a decision."""
    configure_logging()
    engine = _engine(get_settings())
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    documents.c.id,
                    documents.c.original_name,
                    documents.c.completed_at,
                    documents.c.review_reasons,
                )
                .where(
                    documents.c.status == DocStatus.success,
                    documents.c.review_state == ReviewState.pending_review,
                )
                .order_by(documents.c.completed_at)
            ).all()
    finally:
        engine.dispose()
    if not rows:
        typer.echo("Nothing is waiting for review.")
        return
    for row in rows:
        done = row.completed_at.strftime("%Y-%m-%d %H:%M") if row.completed_at else "-"
        typer.echo(f"{row.id}  {row.original_name}  {done}  {_failed_checks(row.review_reasons)}")


@review_app.command("show")
def review_show(document_id: _DocId) -> None:
    """Show a summary, why it was held and the latest result of each check."""
    configure_logging()
    engine = _engine(get_settings())
    try:
        with engine.connect() as conn:
            row = repo.find_by_id(conn, document_id)
            checks = (
                conn.execute(
                    select(eval_results)
                    .where(
                        eval_results.c.document_id == document_id,
                        # Older rows belong to an earlier summary: most are never graded, so
                        # an old grade would otherwise show up under a new summary.
                        *_since(row),
                    )
                    .order_by(eval_results.c.created_at.desc(), eval_results.c.check_name)
                )
                .mappings()
                .all()
            )
    finally:
        engine.dispose()
    if row is None:
        typer.echo("No document has that id.", err=True)
        raise typer.Exit(1)
    typer.echo(f"{row.original_name}  [{row.status} / {row.review_state}]")
    headline = (row.summary_json or {}).get("headline", "-")
    typer.echo(f"\nHeadline: {headline}\n")
    typer.echo(row.summary_markdown or "(no summary)")
    typer.echo("\nReasons held:")
    for reason in row.review_reasons:
        if reason.get("check") == FAITHFULNESS:
            _show_grade(describe_grade(reason["detail"], reason["detail"]["score"]))
        else:
            typer.echo(f"  {reason.get('check')}: {reason.get('detail')}")
    if not row.review_reasons:
        typer.echo("  none")
    typer.echo("\nLatest checks:")
    seen: set[str] = set()
    for check in checks:
        if check["check_name"] in seen:
            continue
        seen.add(check["check_name"])
        if check["check_name"] == FAITHFULNESS:
            score = None if check["score"] is None else int(check["score"])
            _show_grade(describe_grade(check["details"] or {}, score))
            continue
        if check["check_name"] == TAKEN_DOWN:
            continue  # it is among the reasons
        details = {k: v for k, v in (check["details"] or {}).items() if k != "status"}
        status = (check["details"] or {}).get("status", "?")
        typer.echo(f"  {check['check_name']}: {status} {details}")
    if row.review_state == ReviewState.pending_review:
        typer.echo(
            f"\nTo publish this summary: pdfsum review approve {row.id} --code {summary_code(row)}"
        )


def _show_grade(lines: list[str]) -> None:
    typer.echo(f"  {FAITHFULNESS}: {lines[0]}")
    for line in lines[1:]:
        typer.echo(f"    {line}")


def _decide(
    decision: Decision,
    document_id: UUID,
    note: str | None,
    by: str | None,
    code: str | None,
) -> None:
    configure_logging()
    if decision == "approve" and code is None:
        typer.echo(
            f"Not applied: approve needs --code. Read the summary with `pdfsum review show "
            f"{document_id}`; it prints the code.",
            err=True,
        )
        raise typer.Exit(1)
    if code is not None:
        code = code.strip().lower()
    settings = get_settings()
    reviewer = person_deciding(by)
    if reviewer is None:
        typer.echo("Not applied: say who decides, with --by <name>.", err=True)
        raise typer.Exit(1)
    engine = _engine(settings)
    try:
        with engine.begin() as conn:
            applied = apply_decision(
                conn,
                document_id,
                decision,
                reviewer,
                note,
                None,
                datetime.now(UTC),
                expected_code=code,
            )
            row = repo.find_by_id(conn, document_id)
    finally:
        engine.dispose()
    if not applied:
        typer.echo(_why_not_applied(row, decision, code), err=True)
        raise typer.Exit(1)
    typer.echo(f"{document_id}: {decision} applied by {reviewer}.")
    if row is not None and row.langfuse_trace_id is not None:
        _post_score(settings, row.langfuse_trace_id, REVIEW_SCORE, decision, note)


def _why_not_applied(row: Row[Any] | None, decision: Decision, code: str | None) -> str:
    if row is None:
        return "No document has that id."
    if row.review_state != ReviewState.pending_review:
        return f"Not applied: the document is {row.review_state}, not pending_review."
    if code is not None and code != summary_code(row):
        return (
            "Not applied: the code belongs to another summary than the one held now. Read this "
            f"one with `pdfsum review show {row.id}`, which prints its code."
        )
    if decision == "approve" and row.model == FAKE_MODEL:
        return (
            "Not applied: this is a placeholder from the fake summariser (LLM_PROVIDER=fake), "
            "which is never published. Reject it, or rerun it with a real model."
        )
    return "Not applied: the document changed in the meantime. Look at it again."


def _post_score(
    settings: Settings, trace_id: str, name: str, value: str | bool, comment: str | None
) -> None:
    """Show what a person did in Langfuse too. Postgres has it, so a failure is only logged."""
    # Imported here: loading the Langfuse SDK is slow, and `review list` does not need it.
    from pdfsum.tracing.langfuse_tracer import make_tracer

    try:
        tracer = make_tracer(settings)
        try:
            tracer.score(
                trace_id=trace_id,
                name=name,
                value=value,
                comment=comment,
            )
        finally:
            tracer.shutdown()
    except Exception as exc:
        structlog.get_logger().warning("review_score_not_posted", error=f"{type(exc).__name__}")


@review_app.command()
def approve(document_id: _DocId, code: _Code = None, note: _Note = None, by: _By = None) -> None:
    """Publish a held summary. Needs the --code that `review show` prints."""
    _decide("approve", document_id, note, by, code)


@review_app.command()
def reject(document_id: _DocId, code: _Code = None, note: _Note = None, by: _By = None) -> None:
    """Keep a held summary unpublished for good."""
    _decide("reject", document_id, note, by, code)


@review_app.command()
def rerun(document_id: _DocId, code: _Code = None, note: _Note = None, by: _By = None) -> None:
    """Summarise the document again. The worker picks it up on its next scan."""
    _decide("rerun", document_id, note, by, code)


def _find_document(conn: Connection, document: str) -> Row[Any] | None:
    """By our own id, or by the ASX announcement ID that a reader of the summary knows."""
    try:
        return repo.find_by_id(conn, UUID(document))
    except ValueError:
        return repo.find_by_asx_id(conn, document)


@review_app.command()
def takedown(
    document: Annotated[str, typer.Argument(help="The document's id or ASX announcement ID.")],
    reason: Annotated[str, typer.Option(help="What is wrong (kept for good).")],
    by: Annotated[str, typer.Option("--by", help="Who takes it down (kept for good).")],
) -> None:
    """Unpublish a published summary at once. It then waits for review like any held one."""
    configure_logging()
    reason, by = reason.strip(), by.strip()
    if not reason or not by:
        typer.echo("Not applied: give a reason (--reason) and your name (--by).", err=True)
        raise typer.Exit(1)
    settings = get_settings()
    engine = _engine(settings)
    try:
        with engine.begin() as conn:
            row = _find_document(conn, document.strip())
            if row is not None and row.duplicate_of is not None:
                typer.echo(
                    f"{row.original_name} has the same content as {row.duplicate_of}, "
                    "which holds the summary."
                )
                row = repo.find_by_id(conn, row.duplicate_of)
            applied = row is not None and take_down(conn, row.id, by, reason)
    finally:
        engine.dispose()
    if row is None:
        typer.echo("No document has that id.", err=True)
        raise typer.Exit(1)
    if not applied:
        typer.echo(
            f"Not applied: {row.original_name} is not published "
            f"({row.status} / {row.review_state}).",
            err=True,
        )
        raise typer.Exit(1)
    typer.echo(row.original_name)
    typer.echo(f"{row.id}: taken down by {by}. It is no longer published.")
    typer.echo(f"Read it with `pdfsum review show {row.id}`, then reject, rerun or approve it.")
    if row.langfuse_trace_id is not None:
        _post_score(settings, row.langfuse_trace_id, TAKEN_DOWN, True, f"{by}: {reason}")


langfuse_app = typer.Typer(help="Manage the Langfuse project.", no_args_is_help=True)
app.add_typer(langfuse_app, name="langfuse")

_SETUP_PAUSE_SECONDS = 3.0


@langfuse_app.callback()
def langfuse_main() -> None:
    """Manage the Langfuse project."""


@langfuse_app.command("setup")
def langfuse_setup(
    retry_seconds: Annotated[
        float, typer.Option(min=0, help="Keep trying for this long if it fails.")
    ] = 0,
    exit_zero: Annotated[
        bool, typer.Option("--exit-zero", help="Log a failure, but exit 0 (used by compose).")
    ] = False,
) -> None:
    """Create the review_decision score and the review queue. Safe to run again."""
    configure_logging()
    settings = get_settings()
    if not settings.langfuse_enabled:
        typer.echo("Langfuse is off (LANGFUSE_ENABLED=false): nothing to set up.")
        return
    problem = _set_up_langfuse(settings, retry_seconds)
    if problem is None:
        return
    structlog.get_logger().error("langfuse_setup_failed", error=problem)
    typer.echo(
        f"Langfuse is not set up for review: {problem}\n"
        "Held summaries wait. Fix this, then run `pdfsum langfuse setup`.",
        err=True,
    )
    if not exit_zero:
        raise typer.Exit(1)


def _set_up_langfuse(settings: Settings, retry_seconds: float) -> str | None:
    """Try until it works or ``retry_seconds`` have passed. Returns what went wrong last."""
    from pdfsum.tracing import langfuse_setup as review_setup

    if not settings.langfuse_public_key or not settings.langfuse_secret_key.get_secret_value():
        return "LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY is empty."
    deadline = time.monotonic() + retry_seconds
    while True:
        try:
            new_config, new_queue = review_setup.connect_and_set_up(settings)
        except review_setup.SetupError as exc:
            return str(exc)  # trying again cannot help
        except Exception as exc:
            problem = f"{type(exc).__name__}: {exc}"
        else:
            typer.echo(f"Score {REVIEW_SCORE}: {'created' if new_config else 'already there'}.")
            typer.echo(
                f"Queue {settings.langfuse_review_queue}: "
                f"{'created' if new_queue else 'already there'}."
            )
            return None
        if time.monotonic() + _SETUP_PAUSE_SECONDS >= deadline:
            return problem
        time.sleep(_SETUP_PAUSE_SECONDS)


if __name__ == "__main__":  # `python -m pdfsum.cli`, as the VS Code launch configs run it
    app()
