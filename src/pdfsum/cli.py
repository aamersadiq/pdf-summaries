import getpass
import signal
import threading
import time
from datetime import UTC, datetime
from importlib.metadata import version as package_version
from pathlib import Path
from types import FrameType
from typing import Annotated, Any
from uuid import UUID

import structlog
import typer
from sqlalchemy import Engine, Row, select

from pdfsum.config import get_settings
from pdfsum.db import documents as repo
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import DocStatus, ReviewState, documents, eval_results
from pdfsum.init_env import init_env as write_env
from pdfsum.logging import configure_logging
from pdfsum.pipeline.worker import ProviderNotReady, Worker, clear_heartbeat, make_summarise
from pdfsum.review.service import Decision, apply_decision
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
    result = write_env(path, example)
    values = result.values
    typer.echo(f"Wrote {path}.")
    typer.echo(f"Langfuse: http://localhost:{values.get('LANGFUSE_WEB_PORT', '3000')}")
    typer.echo(f"Admin email: {values.get('LANGFUSE_INIT_USER_EMAIL', '')}")
    if "LANGFUSE_INIT_USER_PASSWORD" in result.generated:
        typer.echo(f"Admin password: {values['LANGFUSE_INIT_USER_PASSWORD']} (shown once)")
    else:
        typer.echo("Admin password: unchanged, see LANGFUSE_INIT_USER_PASSWORD in .env")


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
    engine = make_engine(settings.database_url.get_secret_value())
    tracer = make_tracer(settings)
    return tracer, engine, Worker(settings, engine, summarise, tracer)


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


@app.command()
def run() -> None:
    """Run the worker: repair interrupted moves, then scan input/ every POLL_INTERVAL_SECONDS."""
    # First, before anything can fail: a restarted container keeps its /tmp, and an old
    # heartbeat would make a worker that cannot start look healthy.
    clear_heartbeat(get_settings())
    tracer, engine, worker = _worker()
    stop = threading.Event()

    def request_stop(signum: int, _frame: FrameType | None) -> None:
        structlog.get_logger().info("stop_requested", signal=signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        worker.run_forever(stop)
    finally:
        tracer.shutdown()
        engine.dispose()


@app.command()
def process(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="The PDF.")],
) -> None:
    """Summarise one file now, then file it in processed/ or failed/ like any other."""
    tracer, engine, worker = _worker()
    try:
        result = worker.process_file(file)
    finally:
        tracer.shutdown()
        engine.dispose()
    typer.echo(f"{result.document_id}: {result.status}")
    if result.last_error:
        typer.echo(f"Reason: {result.last_error}")
    typer.echo(f"File: {result.file_path}")
    if result.status == DocStatus.failed:
        raise typer.Exit(1)


@app.command()
def retry(document_id: Annotated[UUID, typer.Argument(help="The document's id.")]) -> None:
    """Try a failed document again. Its file is read from where it is (usually failed/)."""
    configure_logging()
    engine = make_engine(get_settings().database_url.get_secret_value())
    try:
        with engine.begin() as conn:
            row = repo.find_by_id(conn, document_id)
            problem = _cannot_retry(row)
            if problem is None:
                repo.reset_for_retry(conn, document_id)
    finally:
        engine.dispose()
    if problem is not None:
        typer.echo(problem, err=True)
        raise typer.Exit(1)
    typer.echo(f"{document_id}: pending. The worker picks it up on its next scan.")


def _cannot_retry(row: Row[Any] | None) -> str | None:
    if row is None:
        return "No document has that id."
    if row.status != DocStatus.failed:
        return f"The document is {row.status}. Only failed documents can be retried."
    if row.asx_announcement_id is None:
        return (
            f"The document has no announcement ID ({row.last_error}). "
            "Rename the file so it holds the ID and drop it into input/ again."
        )
    if not Path(row.file_path).exists():
        return f"Its file is missing: {row.file_path}."
    return None


review_app = typer.Typer(help="Review summaries held back by the checks.", no_args_is_help=True)
app.add_typer(review_app, name="review")

_DocId = Annotated[UUID, typer.Argument(help="The document's id.")]
_Note = Annotated[str | None, typer.Option(help="Why (kept with the decision).")]
_By = Annotated[str | None, typer.Option("--by", help="Who decides. Default: the OS user.")]


def _failed_checks(reasons: list[dict[str, Any]]) -> str:
    return ", ".join(str(r.get("check", "?")) for r in reasons) or "-"


@review_app.command("list")
def review_list() -> None:
    """List the summaries waiting for a decision."""
    configure_logging()
    engine = make_engine(get_settings().database_url.get_secret_value())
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
    engine = make_engine(get_settings().database_url.get_secret_value())
    try:
        with engine.connect() as conn:
            row = repo.find_by_id(conn, document_id)
            checks = (
                conn.execute(
                    select(eval_results)
                    .where(eval_results.c.document_id == document_id)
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
        typer.echo(f"  {reason.get('check')}: {reason.get('detail')}")
    if not row.review_reasons:
        typer.echo("  none")
    typer.echo("\nLatest checks:")
    seen: set[str] = set()
    for check in checks:
        if check["check_name"] in seen:
            continue
        seen.add(check["check_name"])
        details = {k: v for k, v in (check["details"] or {}).items() if k != "status"}
        status = (check["details"] or {}).get("status", "?")
        typer.echo(f"  {check['check_name']}: {status} {details}")


def _decide(decision: Decision, document_id: UUID, note: str | None, by: str | None) -> None:
    configure_logging()
    reviewer = by or getpass.getuser()
    engine = make_engine(get_settings().database_url.get_secret_value())
    try:
        with engine.begin() as conn:
            applied = apply_decision(
                conn, document_id, decision, reviewer, note, None, datetime.now(UTC)
            )
            state = None if applied else repo.find_by_id(conn, document_id)
    finally:
        engine.dispose()
    if not applied:
        if state is None:
            typer.echo("No document has that id.", err=True)
        else:
            typer.echo(
                f"Not applied: the document is {state.review_state}, not pending_review.", err=True
            )
        raise typer.Exit(1)
    typer.echo(f"{document_id}: {decision} applied by {reviewer}.")


@review_app.command()
def approve(document_id: _DocId, note: _Note = None, by: _By = None) -> None:
    """Publish a held summary."""
    _decide("approve", document_id, note, by)


@review_app.command()
def reject(document_id: _DocId, note: _Note = None, by: _By = None) -> None:
    """Keep a held summary unpublished for good."""
    _decide("reject", document_id, note, by)


@review_app.command()
def rerun(document_id: _DocId, note: _Note = None, by: _By = None) -> None:
    """Summarise the document again. The worker picks it up on its next scan."""
    _decide("rerun", document_id, note, by)


if __name__ == "__main__":  # `python -m pdfsum.cli`, as the VS Code launch configs run it
    app()
