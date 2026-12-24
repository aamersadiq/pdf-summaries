import signal
import threading
import time
from importlib.metadata import version as package_version
from pathlib import Path
from types import FrameType
from typing import Annotated, Any
from uuid import UUID

import structlog
import typer
from sqlalchemy import Engine, Row

from pdfsum.config import Settings, get_settings
from pdfsum.db import documents as repo
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import DocStatus
from pdfsum.init_env import init_env as write_env
from pdfsum.logging import configure_logging
from pdfsum.pipeline.worker import ProviderNotReady, Worker, clear_heartbeat, make_summarise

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


def _worker() -> tuple[Settings, Engine, Worker]:
    """Logging, settings, database and summariser, as every worker command needs them."""
    configure_logging()
    settings = get_settings()
    try:
        summarise = make_summarise(settings)
    except ProviderNotReady as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    engine = make_engine(settings.database_url.get_secret_value())
    return settings, engine, Worker(settings, engine, summarise)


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
    _, engine, worker = _worker()
    stop = threading.Event()

    def request_stop(signum: int, _frame: FrameType | None) -> None:
        structlog.get_logger().info("stop_requested", signal=signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        worker.run_forever(stop)
    finally:
        engine.dispose()


@app.command()
def process(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="The PDF.")],
) -> None:
    """Summarise one file now, then file it in processed/ or failed/ like any other."""
    _, engine, worker = _worker()
    try:
        result = worker.process_file(file)
    finally:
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


if __name__ == "__main__":  # `python -m pdfsum.cli`, as the VS Code launch configs run it
    app()
