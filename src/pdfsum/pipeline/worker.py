"""The worker loop: discover, register, claim, summarise, check, save, move. One document at a time.

Each tick scans ``input/``, registers every file that has finished copying, then claims and
processes every claimable row once. Each database step is its own short transaction: the
claim's lock time comes from the database clock, and a long transaction would shorten it.
The database is always updated before a file is moved (see ``reconcile``).

A stop (SIGTERM, SIGINT) starts nothing new. The current document, or judge call, may go on for
``STOP_GRACE_SECONDS``. Then its model call is cut and the document is given back
(``_end_attempt``).

While the model provider is in trouble, no document is claimed for a while (``pause.py``).
Everything that needs no model goes on. The same at the spending limit (``spending.py``).
"""

import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple, Protocol
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from pdfsum.checks.checks import (
    CheckResult,
    describe,
    load_denylist,
    needs_review,
    run_checks,
)
from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.documents import Claimed, DuplicateSuccess, LostClaim
from pdfsum.db.evals import save_check_results
from pdfsum.db.llm_calls import record_calls, unrecorded
from pdfsum.db.schema import DocStatus, ReviewState
from pdfsum.evals.online import Judge, judge_next, should_judge
from pdfsum.limits import LOCK_RENEW_SECONDS
from pdfsum.llm.base import (
    CallStopped,
    LLMClient,
    PermanentLLMError,
    ProviderBusy,
    ProviderUnavailable,
    TransientLLMError,
)
from pdfsum.llm.costs import Prices, is_paid, load_prices
from pdfsum.llm.deadline import Cutoff
from pdfsum.llm.factory import make_llm_client
from pdfsum.pdf.tools import PdfUnreadable, page_count, page_texts
from pdfsum.pipeline.files import StabilityTracker, sha256_file, target_path
from pdfsum.pipeline.pause import ProviderPause
from pdfsum.pipeline.reconcile import (
    complete_move,
    finish_stranded_input,
    move_recorded,
    reconcile_paths,
    retry_moves,
)
from pdfsum.pipeline.register import register_file
from pdfsum.pipeline.spending import SpendingLimit
from pdfsum.review.service import FAKE_MODEL
from pdfsum.review.sync import ReviewSync
from pdfsum.summarise.schema import Summary
from pdfsum.summarise.summariser import CallRecord, summarise_document
from pdfsum.tracing.tracer import (
    NOOP_HANDLE,
    NoopTracer,
    Outcome,
    SpanHandle,
    TraceHandle,
    Tracer,
)

log = structlog.get_logger()

TOO_MANY_PAGES = "too_many_pages"
# The idle wait wakes this often to touch the heartbeat (and to notice a stop sooner).
_BEAT_SECONDS = 5.0
# How often the thread that times a stop looks whether there is one, or nothing left to time.
_WATCH_SECONDS = 0.2
FAKE_REASONS: list[dict[str, Any]] = [
    {
        "check": "fake_summary",
        "detail": "made by the fake summariser (LLM_PROVIDER=fake); never publish",
    }
]


@dataclass(frozen=True)
class SavedSummary:
    """What the worker saves for a document, built from the summariser's ``SummaryOutcome``.

    Only ``not_needed`` and ``approved`` summaries are published. The LLM summariser leaves
    ``not_needed``; the worker then runs the checks and holds the summary (``pending_review``)
    if one fails. ``calls`` are the model calls made and ``check_results`` the checks run;
    the worker writes both with the summary.
    """

    summary_json: dict[str, Any]
    markdown: str
    announcement_type: str
    model: str
    prompt_version: str
    # Fail closed: a summary is held unless the checks release it (see ``_run_checks``).
    review_state: ReviewState = ReviewState.pending_review
    review_reasons: list[dict[str, Any]] = field(default_factory=list)
    calls: list[CallRecord] = field(default_factory=list)
    check_results: list[CheckResult] = field(default_factory=list)


class SummariseFn(Protocol):
    def __call__(self, claimed: Claimed, pdf_path: Path, n_pages: int) -> SavedSummary: ...


_FAKE_SUMMARY: dict[str, Any] = {
    "headline": "Placeholder summary from the fake summariser",
    "announcement_type": "other",
    "key_points": [
        "This text was written by the fake summariser, not by a model.",
        "It says nothing about the document's content.",
        "It exists to test the file pipeline (LLM_PROVIDER=fake).",
    ],
    "key_figures": [],
    "sections": [],
}


def fake_summarise(claimed: Claimed, pdf_path: Path, n_pages: int) -> SavedSummary:
    """A fixed, valid summary with no content from the document. Tests and demos only.

    It is saved ``pending_review``, so it is never published.
    """
    summary = {**_FAKE_SUMMARY, "key_points": list(_FAKE_SUMMARY["key_points"])}
    points = "\n".join(f"- {point}" for point in summary["key_points"])
    markdown = f"# {summary['headline']}\n\n{points}\n"
    return SavedSummary(
        summary,
        markdown,
        summary["announcement_type"],
        FAKE_MODEL,
        FAKE_MODEL,
        review_state=ReviewState.pending_review,
        review_reasons=list(FAKE_REASONS),
    )


class LLMSummariser:
    """The real summariser: one model client, one model, one price table.

    ``run`` takes the worker's ``on_progress`` (heartbeat and lock renewal); a plain call does
    not. It does not touch the database: the calls go back in ``SavedSummary.calls`` (or on
    the exception as ``.calls``) and the worker records them.
    """

    def __init__(
        self,
        settings: Settings,
        client: LLMClient,
        model: str,
        prices: Prices,
        denylist: list[str] | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.model = model
        self.prices = prices
        # Loaded once at start by ``make_summarise``. None: the checks read the file each time.
        self.denylist = denylist

    def run(
        self,
        claimed: Claimed,
        pdf_path: Path,
        n_pages: int,
        on_progress: Callable[[], None] | None = None,
        trace: SpanHandle = NOOP_HANDLE,
    ) -> SavedSummary:
        outcome = summarise_document(
            pdf_path,
            n_pages,
            self.client,
            self.model,
            self.settings,
            on_progress,
            trace=trace,
            prices=self.prices,
        )
        summary = outcome.summary
        return SavedSummary(
            summary_json=summary.model_dump(),
            markdown=outcome.markdown,
            announcement_type=summary.announcement_type,
            model=outcome.model,
            prompt_version=outcome.prompt_version,
            review_state=ReviewState.not_needed,  # the worker's checks may hold it
            review_reasons=[],
            calls=outcome.calls,
        )

    def __call__(self, claimed: Claimed, pdf_path: Path, n_pages: int) -> SavedSummary:
        return self.run(claimed, pdf_path, n_pages)


class _CallsNotRecorded(Exception):
    """The ``llm_calls`` or check rows of a finished summary cannot be written, and it is not the
    database's doing (internal)."""


def _db_error(exc: Exception) -> str:
    """The driver's name for a database error. Not its text: that can hold the row's data."""
    return type(getattr(exc, "orig", None) or exc).__name__


class ProviderNotReady(Exception):
    """``LLM_PROVIDER`` cannot be used as configured (say, Claude without an API key)."""


def make_summarise(settings: Settings) -> SummariseFn:
    """The summariser for ``LLM_PROVIDER``. Fails at start, never on the first document."""
    if settings.llm_provider == "fake":
        return fake_summarise
    if settings.llm_provider == "anthropic" and not settings.anthropic_api_key.get_secret_value():
        raise ProviderNotReady(
            "LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY. Set it in .env, "
            "or use LLM_PROVIDER=ollama."
        )
    try:
        prices = load_prices(settings.prices_file)
    except (OSError, ValueError) as exc:
        raise ProviderNotReady(
            f"Cannot read the price table {settings.prices_file}: {exc}"
        ) from exc
    try:
        denylist = load_denylist(settings.tone_denylist_file)
    except (OSError, ValueError) as exc:
        raise ProviderNotReady(
            f"Cannot read the tone denylist {settings.tone_denylist_file}: {exc}"
        ) from exc
    if settings.llm_provider == "anthropic":
        for name in (settings.summary_model, settings.judge_model):
            if name not in prices:  # its calls would count as US$0 against the spending limit
                raise ProviderNotReady(
                    f"The model {name} has no price in {settings.prices_file}, so its cost and "
                    "the spending limit cannot be kept. Add its price there."
                )
    client, model = make_llm_client(settings, "summary")
    return LLMSummariser(settings, client, model, prices, denylist)


def clear_heartbeat(settings: Settings) -> None:
    """Remove the heartbeat file, so the healthcheck fails until the loop beats again."""
    try:
        if settings.heartbeat_file.stat().st_size:  # the worker only ever makes an empty one
            raise OSError("not a heartbeat file: it is not empty")
        settings.heartbeat_file.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("heartbeat_clear_failed", file=str(settings.heartbeat_file), error=str(exc))


class ProcessResult(NamedTuple):
    """Where one document ended up (``pdfsum process``)."""

    document_id: UUID
    status: str
    file_path: str
    last_error: str | None


class Worker:
    def __init__(
        self,
        settings: Settings,
        engine: Engine,
        summarise: SummariseFn,
        tracer: Tracer | None = None,
        *,
        judge: Judge | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.summarise = summarise
        self.tracer: Tracer = tracer if tracer is not None else NoopTracer()
        self.judge = judge  # None: no summary is graded
        self._clock = clock
        self._tracker = StabilityTracker()
        seconds = settings.provider_pause_seconds
        self._pause = ProviderPause(seconds, clock, "summaries")
        self._judge_pause = ProviderPause(seconds, clock, "judge")
        self._spending = SpendingLimit(engine, settings)
        self._prices: Prices = summarise.prices if isinstance(summarise, LLMSummariser) else {}
        # Set by run_forever (SIGINT/SIGTERM): the tick ends after the current document.
        self.stop = threading.Event()
        self._cutoff = Cutoff()
        self._reviews = ReviewSync(engine, self.tracer, self._beat_unless_stopping)
        self._next_sync: float | None = None  # None: at the first chance
        # Documents whose PDF is gone and that the log has named: not again on every tick.
        self._missing_files: set[UUID] = set()
        # The same for documents whose filed PDF cannot be deleted from input/.
        self._stuck_files: set[UUID] = set()

    # --- the loop ---

    def startup(self) -> int:
        """Create the folders and repair every interrupted move. Returns rows repaired."""
        for folder in (
            self.settings.input_dir,
            self.settings.processed_dir,
            self.settings.failed_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        if not os.access(self.settings.input_dir, os.W_OK):
            log.warning(
                "input_not_writable",
                folder=str(self.settings.input_dir),
                hint="The worker cannot delete PDFs from this folder after filing them. "
                "Give the user it runs as (APP_UID, APP_GID) write access.",
            )
        with self.engine.connect() as conn:
            return reconcile_paths(
                conn, self.settings, missing=self._missing_files, stuck=self._stuck_files
            )

    def _retry_moves(self, conn: Connection) -> None:
        retry_moves(conn, self.settings, missing=self._missing_files, stuck=self._stuck_files)

    @contextmanager
    def _stop_in_time(self, stop: threading.Event) -> Iterator[None]:
        """Cut the model calls of the block ``STOP_GRACE_SECONDS`` after ``stop`` is set."""
        self.stop = stop
        self._cutoff = cutoff = Cutoff()
        ended = threading.Event()

        def watch() -> None:
            while not stop.wait(_WATCH_SECONDS):
                if ended.is_set():
                    return
            if not ended.wait(self.settings.stop_grace_seconds):
                cutoff.cut()  # first: writing a log line can block
                log.warning("stop_grace_over", seconds=self.settings.stop_grace_seconds)

        watcher = threading.Thread(target=watch, name="stop-watch", daemon=True)
        watcher.start()
        try:
            with cutoff.active():
                yield
        finally:
            ended.set()
            watcher.join()

    def run_forever(self, stop: threading.Event) -> None:
        """Reconcile, then tick every ``POLL_INTERVAL_SECONDS`` until ``stop`` is set.

        A failing tick (say, the database is briefly down) is logged and the loop goes on.
        The heartbeat file is touched after startup, around every tick, after each document
        and every few seconds while idle, so ``pdfsum healthcheck`` sees a live loop.
        """
        with self._stop_in_time(stop):
            self._loop(stop)

    def _loop(self, stop: threading.Event) -> None:
        # An old beat (the container's /tmp survives a restart) must not make a worker
        # that fails at start look healthy.
        clear_heartbeat(self.settings)
        self.startup()
        log.info("worker_started", poll_interval_seconds=self.settings.poll_interval_seconds)
        self._beat()
        while not stop.is_set():
            self._beat()
            try:
                self.tick()
            except Exception:
                log.exception("tick_failed")
            self._beat()
            deadline = time.monotonic() + self.settings.poll_interval_seconds
            while not stop.is_set() and (left := deadline - time.monotonic()) > 0:
                if not stop.wait(min(left, _BEAT_SECONDS)):
                    self._beat()
                    self._sync_reviews()
        # The caller shuts the tracer down, which also flushes. A flush here would add its own
        # wait to the time Docker gives us.
        log.info("worker_stopped")

    def tick(self) -> int:
        """One scan, then every claimable row once. Returns the number of rows processed.

        A row is handled at most once per tick, so a transient failure waits for the next
        tick (about ``POLL_INTERVAL_SECONDS``) instead of using up every attempt at once.
        Once ``stop`` is set, no new row is claimed and no other file is moved (the next start
        does that). The same while the provider is in trouble (``ProviderPause``) and at the
        spending limit. With no document left to claim, one saved summary may be graded
        (``_judge_one``).
        """
        self._discover()
        handled: set[UUID] = set()
        while not self.stop.is_set() and not self._pause.active and self._may_summarise():
            with self.engine.begin() as conn:
                claimed = repo.claim_next(
                    conn,
                    self.settings.lock_ttl_seconds,
                    self.settings.max_attempts,
                    exclude=handled,
                )
            if claimed is None:
                break
            handled.add(claimed.id)
            self._process(claimed)
            self._beat()
            self._sync_reviews()
        # Files of rows that finished without being moved: a failed move, or a row that
        # claim_next failed (no announcement ID, lock expired at the attempt cap).
        if not self.stop.is_set():
            with self.engine.connect() as conn:
                self._retry_moves(conn)
        self._sync_reviews()
        self._judge_one()
        return len(handled)

    def process_file(self, path: Path, stop: threading.Event | None = None) -> ProcessResult:
        """Register one file and process it now, without waiting for it to be stable.

        ``stop`` works as in ``run_forever``. A document that was given back is ``pending``.
        """
        with self._stop_in_time(stop if stop is not None else threading.Event()):
            return self._process_file(path)

    def _process_file(self, path: Path) -> ProcessResult:
        with self.engine.connect() as conn:
            _, document_id = register_file(conn, path, self.settings)
        claimed = None
        if not self.stop.is_set() and self._may_summarise():
            with self.engine.begin() as conn:
                claimed = repo.claim_next(
                    conn,
                    self.settings.lock_ttl_seconds,
                    self.settings.max_attempts,
                    only=document_id,
                )
        if claimed is not None:
            self._process(claimed)
        with self.engine.connect() as conn:
            if not self.stop.is_set():
                self._retry_moves(conn)
            with conn.begin():
                row = repo.find_by_id(conn, document_id)
        assert row is not None
        return ProcessResult(row.id, str(row.status), row.file_path, row.last_error)

    def _may_summarise(self) -> bool:
        """False at the spending limit. A free model has none."""
        if not isinstance(self.summarise, LLMSummariser):
            return True
        return not is_paid(self.summarise.client.provider) or self._spending.allows()

    @property
    def spending_stopped(self) -> str | None:
        """Which spending limit held up the last document, in plain words. None if none did."""
        name = self._spending.reached
        return None if name is None else f"The {name} spending limit is reached"

    def _beat(self) -> None:
        """Touch the heartbeat file. A failure is logged; the healthcheck then reports it."""
        path = self.settings.heartbeat_file
        try:
            path.touch()
        except OSError as exc:
            log.warning("heartbeat_failed", file=str(path), error=str(exc))

    def _beat_unless_stopping(self) -> bool:
        self._beat()
        return not self.stop.is_set()

    def _sync_reviews(self) -> None:
        """Exchange reviews with Langfuse, if ``REVIEW_SYNC_SECONDS`` have passed since the
        last time. It runs between documents and while idle; it never raises, and one pass is
        limited in time (see ``ReviewSync``)."""
        if not self.tracer.enabled or self.stop.is_set():
            return
        if self._next_sync is not None and self._clock() < self._next_sync:
            return
        self._reviews.run()
        self._next_sync = self._clock() + self.settings.review_sync_seconds

    def _judge_one(self) -> None:
        """Let the judge grade one saved summary, if one is due. It never raises."""
        if self.judge is None or self.stop.is_set() or self._judge_pause.active:
            return
        if self._pause.active and self._pause.is_busy:
            return  # it is most likely the same provider, and a failed grading counts
        if is_paid(self.judge.client.provider) and not self._spending.allows():
            return
        if judge_next(
            self.engine,
            self.tracer,
            self.judge,
            self.settings,
            self._beat_unless_stopping,
            self._judge_pause.unavailable,
        ):
            self._next_sync = None  # a summary was taken down: into the review queue now
        self._beat()
        self._sync_reviews()

    def _wants_judge(self, saved: SavedSummary) -> bool:
        """Decided once per saved summary, and stored with it."""
        if self.judge is None or saved.model == FAKE_MODEL:
            return False
        numbers = next((r.status for r in saved.check_results if r.name == "numbers"), "")
        return should_judge(self.judge.rng, self.settings.judge_sample_rate, numbers)

    # --- steps ---

    def _discover(self) -> None:
        """Register every stable file in ``input/`` that no row names yet."""
        try:
            stable = self._tracker.stable_files(
                self.settings.input_dir, self._clock(), self.settings.file_stable_seconds
            )
        except OSError as exc:
            log.error("scan_failed", folder=str(self.settings.input_dir), error=str(exc))
            return
        for path in stable:
            if self.stop.is_set():
                return  # the rest stays in input/ for the next start
            try:
                with self.engine.connect() as conn:
                    with conn.begin():
                        rows = repo.find_by_file_path(conn, path)
                    if any(row.status not in repo.TERMINAL for row in rows):
                        continue  # a pending file waits in input/; the claim checks its hash
                    if rows:  # finished: is this its file (a failed move), or a different PDF?
                        sha = sha256_file(path)
                        if any(
                            row.content_sha256 == sha and not repo.waits_for_drop(row)
                            for row in rows
                        ):
                            continue  # ``retry_moves`` files it
                    if finish_stranded_input(conn, self.settings, path):
                        continue
                    register_file(conn, path, self.settings)
            except Exception:
                # One bad file never stops the scan; it is tried again on the next one.
                log.exception("register_failed", file=str(path))

    def _process(self, claimed: Claimed) -> None:
        """One attempt, inside its trace. The tracer never raises and never waits long.

        A held summary joins the review queue afterwards: saved, filed and with its trace ended.
        """
        self._process_traced(claimed)
        if not self.stop.is_set():  # when stopping, the next start's first sync adds it
            self._reviews.queue(claimed.id)

    def _process_traced(self, claimed: Claimed) -> None:
        with (
            structlog.contextvars.bound_contextvars(
                document_id=str(claimed.id), attempt=claimed.attempts
            ),
            self._trace(claimed) as trace,
        ):
            if trace.trace_id is None:
                self._process_claimed(claimed, trace)
                return
            with structlog.contextvars.bound_contextvars(trace_id=trace.trace_id):
                self._store_trace_id(claimed, trace.trace_id)
                self._process_claimed(claimed, trace)

    def _trace(self, claimed: Claimed) -> AbstractContextManager[TraceHandle]:
        if isinstance(self.summarise, LLMSummariser):
            provider, model = self.summarise.client.provider, self.summarise.model
        else:
            provider = model = FAKE_MODEL
        return self.tracer.document_trace(
            document_id=claimed.id,
            asx_id=claimed.asx_id,
            attempt=claimed.attempts,
            provider=provider,
            model=model,
            prompt_version=self.settings.prompt_version,
            sha256=claimed.content_sha256,
            original_name=claimed.original_name,
        )

    def _store_trace_id(self, claimed: Claimed, trace_id: str) -> None:
        """Point the row at this attempt's trace. A failure is logged; the document goes on."""
        try:
            with self.engine.begin() as conn:
                stored = repo.set_trace_id(
                    conn, claimed.id, trace_id, claimed_attempts=claimed.attempts
                )
        except Exception as exc:
            log.warning("trace_id_not_stored", stage="claim", error=str(exc))
            return
        if not stored:  # reclaimed already; the next fenced write finds that out and stops
            log.warning("trace_id_not_stored", stage="claim", error="the claim was lost")

    @staticmethod
    def _trace_claim(claimed: Claimed, trace: TraceHandle) -> None:
        """Registration and the claim happened before the trace began: show what they stored."""
        registered, locked = claimed.registered_at, claimed.locked_until
        with trace.span(
            "register",
            asx_announcement_id=claimed.asx_id,
            content_sha256=claimed.content_sha256,
            registered_at=registered.isoformat() if registered else None,
        ):
            pass
        with trace.span(
            "claim",
            attempt=claimed.attempts,
            locked_until=locked.isoformat() if locked else None,
        ):
            pass
        trace.attach_pdf(claimed.file_path)

    def _process_claimed(self, claimed: Claimed, trace: TraceHandle) -> None:
        path = claimed.file_path
        log.info("document_claimed", stage="claim", file_path=str(path))
        self._trace_claim(claimed, trace)
        try:
            if sha256_file(path) != claimed.content_sha256:
                self._fail(claimed, trace, repo.FILE_CHANGED, permanent=False)
                return
            n_pages = page_count(path)
        except FileNotFoundError:
            self._fail(claimed, trace, repo.FILE_MISSING, permanent=True)
            return
        except PdfUnreadable as exc:
            self._fail(claimed, trace, exc.reason, permanent=True)
            return
        except OSError as exc:  # not the PDF's fault (a lock, a share hiccup): try again
            self._fail(claimed, trace, f"file_unreadable: {exc}", permanent=False)
            return
        trace.update(page_count=n_pages)
        if n_pages > self.settings.max_pages:
            log.error(
                "document_too_long",
                stage="claim",
                pages=n_pages,
                max_pages=self.settings.max_pages,
            )
            self._fail(claimed, trace, TOO_MANY_PAGES, permanent=True)
            return
        try:
            with trace.span("summarise") as step:
                if isinstance(self.summarise, LLMSummariser):
                    saved = self.summarise.run(
                        claimed, path, n_pages, self.progress_for(claimed), step
                    )
                else:
                    saved = self.summarise(claimed, path, n_pages)
        except LostClaim as exc:
            # The lock ran out and another worker has the row: it is theirs now.
            log.warning("claim_lost", stage="summarise")
            trace.finish("claim_lost", error="another worker reclaimed the document")
            self._record_calls(claimed, exc)
            return
        except ProviderUnavailable as exc:
            self._record_calls(claimed, exc)
            if not self._cutoff.is_cut:
                self._pause.unavailable(exc.reason)
            error = f"{repo.LLM_UNAVAILABLE}: {exc.reason}"
            self._fail(claimed, trace, error, permanent=False, counts=False)
            return
        except ProviderBusy as exc:
            self._record_calls(claimed, exc)
            if not self._cutoff.is_cut:
                self._pause.busy(str(exc))
            self._fail(claimed, trace, f"{repo.LLM_BUSY}: {exc}", permanent=False)
            return
        except TransientLLMError as exc:
            self._record_calls(claimed, exc)
            self._fail(claimed, trace, f"llm_transient: {exc}", permanent=False)
            return
        except PermanentLLMError as exc:
            self._pause.answered()
            self._record_calls(claimed, exc)
            self._fail(claimed, trace, f"llm_permanent: {exc}", permanent=True)
            return
        except PdfUnreadable as exc:  # it opened, but a page could not be read
            log.exception("summarise_crashed", stage="summarise")
            self._record_calls(claimed, exc)
            self._fail(claimed, trace, exc.reason, permanent=False)
            return
        except Exception as exc:
            log.exception("summarise_crashed", stage="summarise")
            self._record_calls(claimed, exc)
            self._fail(
                claimed, trace, f"unexpected_error: {type(exc).__name__}: {exc}", permanent=False
            )
            return
        self._pause.answered()
        # Every summariser is checked, whatever review state it claims. Output from the
        # fake model is never checked and never published: it is forced to ``pending_review``
        # with the fake reason, even if a real summariser was misconfigured with model "fake".
        if saved.model == FAKE_MODEL:
            saved = replace(
                saved,
                review_state=ReviewState.pending_review,
                review_reasons=list(FAKE_REASONS),
            )
        else:
            with trace.span("checks") as step:
                saved = self._run_checks(self.summarise, path, n_pages, saved, step)
        if self._was_swapped(claimed):  # the summary may be about the other PDF
            self._record_calls(claimed, saved)
            self._fail(claimed, trace, repo.FILE_CHANGED, permanent=False)
            return
        self._save_and_file(claimed, trace, path, n_pages, saved)

    @staticmethod
    def _was_swapped(claimed: Claimed) -> bool:
        """True if another PDF is at the document's path now. A file that is gone or cannot be
        read is not a swap; the move after the save deals with it."""
        try:
            return sha256_file(claimed.file_path) != claimed.content_sha256
        except OSError:
            return False

    def _run_checks(
        self,
        summariser: SummariseFn,
        path: Path,
        n_pages: int,
        saved: SavedSummary,
        step: SpanHandle,
    ) -> SavedSummary:
        """Run the checks. A failed check, or a check that crashes, holds the summary.

        A crash is a bug, never a pass: the summary is held with the error as the reason.
        """
        check = "checks"
        try:
            denylist = summariser.denylist if isinstance(summariser, LLMSummariser) else None
            summary = Summary.model_validate(saved.summary_json)
            texts = page_texts(path)
            results = run_checks(summary, n_pages, texts, self.settings, denylist)
        except Exception as exc:
            log.exception("checks_crashed", stage="checks", check=check)
            step.error(f"{type(exc).__name__}: {exc}")
            reason = {"check": check, "detail": {"error": f"{type(exc).__name__}: {exc}"}}
            return replace(saved, review_state=ReviewState.pending_review, review_reasons=[reason])
        for result in results:  # the time is on ``checks``; these carry the results
            with step.span(result.name, status=result.status, details=result.details):
                pass
        held = needs_review(results)
        reasons = [{"check": r.name, "detail": r.details} for r in results if r.status == "fail"]
        log.info(
            "checks_run",
            stage="checks",
            results={r.name: r.status for r in results},
            held=held,
        )
        return replace(
            saved,
            review_state=ReviewState.pending_review if held else ReviewState.not_needed,
            review_reasons=reasons,
            check_results=results,
        )

    def progress_for(self, claimed: Claimed) -> Callable[[], None]:
        """The ``on_progress`` callback for one document, called before every model call.

        It beats the heartbeat every time, so a long document keeps the worker healthy. It
        also renews the document's lock, at most every ``LOCK_RENEW_SECONDS``, so a slow
        document is not reclaimed while it runs. It may be called from several threads.
        A renewal that fails is not tried again sooner either: with a frozen database each try
        takes many seconds. If the renewal finds the row is no longer ours, it raises
        ``LostClaim`` (now and on every later call), which stops the summariser before it spends
        more. Once a stop has used up its time it raises ``CallStopped``, so no further call or
        section starts.
        """
        cutoff = self._cutoff
        guard = threading.Lock()
        last_tried: float | None = None
        lost = False

        def stop_if_cut() -> None:
            if cutoff.is_cut:
                raise CallStopped(
                    "stopped: the worker had to stop before this call was made", tried=False
                )

        def progress() -> None:
            nonlocal last_tried, lost
            self._beat()
            stop_if_cut()
            with guard:
                stop_if_cut()  # it may have happened while this thread waited for the guard
                if not lost:
                    now = self._clock()
                    if last_tried is None or now - last_tried >= LOCK_RENEW_SECONDS:
                        try:
                            with self.engine.begin() as conn:
                                renewed = repo.renew_lock(
                                    conn,
                                    claimed.id,
                                    claimed.attempts,
                                    self.settings.lock_ttl_seconds,
                                )
                        except SQLAlchemyError:
                            # A database blip is not a lost lock.
                            last_tried = self._clock()
                            log.warning("lock_renew_failed", stage="summarise", exc_info=True)
                            return
                        last_tried = now
                        lost = not renewed
                if lost:
                    raise LostClaim(str(claimed.id))

        return progress

    def _record_calls_in(
        self, conn: Connection, claimed: Claimed, calls: Sequence[CallRecord]
    ) -> None:
        """Write the calls inside the caller's transaction. Errors propagate."""
        if not calls:
            return
        tokens_in, tokens_out, cost = record_calls(
            conn, claimed.id, list(calls), self.settings.prompt_version, self._prices
        )
        log.info(
            "llm_calls_recorded",
            stage="record",
            calls=len(calls),
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=str(cost),
        )

    def _record_calls(self, claimed: Claimed, source: BaseException | SavedSummary) -> None:
        """Write the calls in their own transaction, only where nothing is published (failure paths,
        a lost claim). Never fails the document: it logs instead."""
        calls: list[CallRecord] = list(getattr(source, "calls", []))
        if not calls:
            return
        try:
            with self.engine.begin() as conn:
                tokens_in, tokens_out, cost = record_calls(
                    conn, claimed.id, calls, self.settings.prompt_version, self._prices
                )
        except Exception:
            log.exception(
                "llm_calls_not_recorded", stage="record", **unrecorded(calls, self._prices)
            )
            return
        log.info(
            "llm_calls_recorded",
            stage="record",
            calls=len(calls),
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=str(cost),
        )

    def _save_and_file(
        self,
        claimed: Claimed,
        trace: TraceHandle,
        path: Path,
        n_pages: int,
        saved: SavedSummary,
    ) -> None:
        """Save the summary, its llm_calls and the file's final path in one transaction, then
        move the file.

        The summary and its calls commit together, so nothing is published without its calls.
        If the database fails, the summary is saved once more (``_save_again``). If the calls
        cannot be written for another reason, the attempt fails as transient. If the save finds
        the claim lost, the transaction rolls back and the calls are written on their own,
        because the model was paid for.
        """
        dest = self.settings.processed_dir
        target = target_path(path, dest, claimed.id)
        judge = self._wants_judge(saved)

        def save() -> str:
            return self._save(claimed, trace, target, n_pages, saved, judge=judge)

        try:
            try:
                status: str | None = save()
            except SQLAlchemyError as exc:
                log.warning("save_interrupted", stage="save", error=_db_error(exc), exc_info=True)
                status = self._save_again(claimed, trace, target, saved, save)
        except _CallsNotRecorded as exc:
            log.error("llm_calls_not_recorded", stage="save", error=str(exc), exc_info=True)
            self._record_calls(claimed, saved)  # best effort: nothing is published here
            self._fail(claimed, trace, f"llm_calls_not_recorded: {exc}", permanent=False)
            return
        except LostClaim:
            log.warning("claim_lost", stage="save")
            trace.finish("claim_lost", error="another worker reclaimed the document")
            self._record_calls(claimed, saved)
            return
        if status is None:
            return
        log.info("document_saved", stage="save", status=status, page_count=n_pages)
        trace.update(announcement_type=saved.announcement_type)
        if status == "duplicate":
            trace.finish("duplicate")
        else:
            held = saved.review_state is ReviewState.pending_review
            trace.finish("held" if held else "published", output=saved.summary_json)
            self._post_scores(trace.trace_id, saved.check_results)
        with trace.span("move") as step, self.engine.connect() as conn:
            moved = (
                complete_move(conn, claimed.id, path, dest, claimed.content_sha256)
                if target != path
                else path
            )
            self._trace_move(trace, step, moved)

    def _save(
        self,
        claimed: Claimed,
        trace: TraceHandle,
        target: Path,
        n_pages: int,
        saved: SavedSummary,
        *,
        judge: bool,
    ) -> str:
        """The one transaction of a finished summary. Returns ``success`` or ``duplicate``.

        The fenced write comes first: if it finds the claim lost, nothing else is written.
        """
        with trace.span("save") as step, self.engine.begin() as conn:
            try:
                repo.save_success(
                    conn,
                    claimed.id,
                    claimed_attempts=claimed.attempts,
                    summary_json=saved.summary_json,
                    summary_markdown=saved.markdown,
                    announcement_type=saved.announcement_type,
                    page_count=n_pages,
                    model=saved.model,
                    prompt_version=saved.prompt_version,
                    review_state=saved.review_state.value,
                    review_reasons=saved.review_reasons,
                    judge=judge,
                )
                status = "success"
                repo.set_file_path(conn, claimed.id, target)
            except DuplicateSuccess:
                original = self._success_with_same_content(conn, claimed.id)
                repo.mark_duplicate_of_success(
                    conn,
                    claimed.id,
                    claimed_attempts=claimed.attempts,
                    duplicate_of=original,
                    file_path=target,
                )
                status = "duplicate"
            try:
                self._record_calls_in(conn, claimed, saved.calls)
                if status == "success":
                    save_check_results(conn, claimed.id, saved.check_results)
            except SQLAlchemyError:
                raise
            except Exception as exc:
                raise _CallsNotRecorded(str(exc)) from exc
            step.update(status=status, review_state=saved.review_state.value)
        return status

    def _save_again(
        self,
        claimed: Claimed,
        trace: TraceHandle,
        target: Path,
        saved: SavedSummary,
        save: Callable[[], str],
    ) -> str | None:
        """The database failed during the save. The summary is paid for and still in memory, so
        save it once more; if that fails too, end the attempt, with its calls.

        Returns the status of the saved row, or None if the attempt was ended. A commit whose
        answer was lost may have been applied. Then the next fenced write finds the claim gone
        before it writes anything, and the row shows whose doing that was.
        """
        try:
            try:
                return save()
            except SQLAlchemyError as exc:
                error = _db_error(exc)
                log.error("save_failed", stage="save", error=error, exc_info=True)
            self._end_attempt(
                claimed, trace, f"not_saved: {error}", permanent=False, calls=saved.calls
            )
            return None
        except LostClaim:
            with self.engine.connect() as conn:
                row = repo.find_by_id(conn, claimed.id)
            if (
                row is None
                or row.status not in (DocStatus.success, DocStatus.duplicate)
                or (row.attempts, row.file_path) != (claimed.attempts, str(target))
            ):
                raise
            log.info("save_was_applied", stage="save", status=str(row.status))
            return str(row.status)

    def _post_scores(self, trace_id: str | None, results: list[CheckResult]) -> None:
        """One score per check, on the trace. Postgres has the results already."""
        if trace_id is None:
            return
        try:
            for result in results:
                self.tracer.score(
                    trace_id=trace_id,
                    name=result.name,
                    value=(result.status if result.name == "numbers" else result.status == "pass"),
                    comment=describe(result),
                )
        except Exception as exc:
            log.warning("scores_not_posted", stage="save", error=f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _trace_move(trace: TraceHandle, step: SpanHandle, moved: Path | None) -> None:
        if moved is None:
            step.error(
                "The file is still at its old path (see the log). The next scan tries again."
            )
        else:
            step.update(destination=str(moved))
            trace.attach_pdf(moved)

    @staticmethod
    def _success_with_same_content(conn: Connection, document_id: UUID) -> UUID:
        row = repo.find_by_id(conn, document_id)
        assert row is not None
        original = repo.find_live_by_hash(conn, row.content_sha256)
        assert original is not None and original.id != document_id
        return UUID(str(original.id))

    def _fail(
        self,
        claimed: Claimed,
        trace: TraceHandle,
        error: str,
        *,
        permanent: bool,
        counts: bool = True,
    ) -> None:
        """The attempt gave no summary: end it. Its calls are recorded already.

        ``counts`` is False if it says nothing about the document (the provider cannot be used).

        If another PDF is at the document's path, that is the reason, whatever ``error`` says,
        and trying again is no use. The row then gives up its announcement ID: its content was
        never a finished document (often a copy that stalled half way). In ``input/`` the scan
        registers the PDF that is there now. Elsewhere (a file replaced in ``failed/`` before a
        ``retry``, or in ``processed/`` before a ``rerun``) no scan looks, so the reason says
        that a person has to drop the PDF into ``input/``.

        A PDF that cannot be opened (damaged, or locked with a password) gives up its ID as well,
        once the row ends as ``failed``: a good copy with that ID can then be processed.
        """
        swapped = self._was_swapped(claimed)
        if swapped:
            error, permanent, counts = f"{repo.FILE_CHANGED}: {claimed.asx_id}", True, True
            if claimed.file_path.parent != self.settings.input_dir:
                error += "; drop the PDF into input/ under its original name"
        damaged = error in repo.DAMAGED
        if damaged:
            error = f"{error}: {claimed.asx_id}"
        try:
            self._end_attempt(
                claimed,
                trace,
                error,
                permanent=permanent,
                release_id=swapped or damaged,
                counts=counts,
            )
        except LostClaim:
            log.warning("claim_lost", stage="fail")
            trace.finish("claim_lost", error="another worker reclaimed the document")

    def _name_refused(self, asx_ids: list[str]) -> None:
        """PDFs that were refused while a useless one had their ID: say that they can come back."""
        try:
            with self.engine.connect() as conn:
                refused = repo.refused_for_id(conn, asx_ids)
        except SQLAlchemyError as exc:
            log.warning("refused_pdfs_not_looked_up", stage="fail", error=_db_error(exc))
            return
        for row in refused:
            log.warning(
                "refused_pdf_can_be_dropped_again",
                document_id=str(row.id),
                file=row.file_path,
                asx_announcement_id=(row.last_error or "").partition(": ")[2],
                hint=f"The ID is free now. Drop this PDF into input/ once more, as "
                f"{row.original_name}.",
            )

    def _end_attempt(
        self,
        claimed: Claimed,
        trace: TraceHandle,
        error: str,
        *,
        permanent: bool,
        calls: Sequence[CallRecord] = (),
        release_id: bool = False,
        counts: bool = True,
    ) -> None:
        """Count the failed attempt, or give the document back: if a stop cut the attempt short,
        or if the attempt does not count (``counts``).

        ``calls`` are those not recorded yet; they go into the same transaction, after the fenced
        write. Raises ``LostClaim`` if that finds the claim gone; then nothing was written.

        A give-back puts the document as it was before this attempt. It is the last write for the
        document, because the next claim gets the same attempt number. By now nothing else of the
        attempt can write: the summariser returns only when all its section threads have ended.
        """
        # Whatever the error says: when parts of the work were cut, it proves nothing.
        stopped = self._cutoff.is_cut
        outcome: Outcome = "stopped" if stopped else "failed"
        status = "pending"
        released: list[str] = []
        unlogged = bool(calls)  # the log names the spend of calls without rows, once
        try:
            with self.engine.begin() as conn:
                if stopped or not counts:
                    repo.give_back(
                        conn,
                        claimed.id,
                        claimed_attempts=claimed.attempts,
                        error=None if stopped else error,
                    )
                else:
                    if release_id:  # no duplicate may be registered meanwhile
                        repo.lock_content(conn, claimed.content_sha256)
                    status = repo.record_failed_attempt(
                        conn,
                        claimed.id,
                        error,
                        self.settings.max_attempts,
                        permanent,
                        claimed_attempts=claimed.attempts,
                        release_id=release_id,
                    )
                    if release_id and status == "failed":
                        released = [claimed.asx_id, *repo.release_duplicate_ids(conn, claimed.id)]
                if calls:
                    try:
                        with conn.begin_nested():
                            self._record_calls_in(conn, claimed, calls)
                    except Exception:
                        # Refused, not unreachable (then the commit fails too): the document must
                        # not stay locked for it.
                        log.exception(
                            "llm_calls_not_recorded",
                            stage="record",
                            **unrecorded(calls, self._prices),
                        )
                        unlogged = False
        except LostClaim:
            raise
        except Exception as exc:
            trace.finish(outcome, error=error)  # the reason, not the database's trouble
            # The row stays ``processing`` until its lock runs out.
            log.error(
                "document_left_locked",
                document_id=str(claimed.id),
                stage="fail",
                reason=error,
                error=_db_error(exc),
            )
            if unlogged:
                log.error(
                    "llm_calls_not_recorded", stage="record", **unrecorded(calls, self._prices)
                )
            raise
        trace.finish(outcome, error=error)
        if stopped:
            log.info("document_given_back", stage="stop", error=error)
            return
        trace.update(will_retry=status == "pending")
        if not counts:
            return  # the pause has logged it
        if status == "pending":
            log.warning("attempt_failed", stage="summarise", error=error, will_retry=True)
            return
        log.error("document_failed", stage="summarise", error=error)
        if released:
            self._name_refused(released)
        if claimed.file_path.exists():
            with (
                trace.span("move") as step,
                self.engine.connect() as conn,
            ):
                moved = move_recorded(
                    conn,
                    claimed.id,
                    claimed.file_path,
                    self.settings.failed_dir,
                    claimed.content_sha256,
                )
                self._trace_move(trace, step, moved)
