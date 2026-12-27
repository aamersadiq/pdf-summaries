"""Sends traces and scores to the self-hosted Langfuse (SDK 5, built on OpenTelemetry).

How Langfuse is kept from breaking or slowing a document:

- Starting and ending a span only touches memory. The SDK's background thread does the sending,
  with ``EXPORT_TIMEOUT_SECONDS`` per batch and a bounded queue (spans are dropped when full).
- The few calls that wait on the network (the queue, reading scores, flush, shutdown) run in a
  daemon thread that is given ``WAIT_SECONDS`` and then left behind.
- Every SDK call is wrapped. A failure logs ``langfuse_unavailable`` and nothing is raised.
- The SDK swallows background failures, so the exporter is wrapped to log them too, and the
  SDK's own log messages are passed on to structlog.

The OpenTelemetry provider is private to this client. The SDK would otherwise register a
global one, and other libraries' spans would be sent to Langfuse.
"""

import base64
import itertools
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import structlog
from langfuse import (
    Langfuse,
    LangfuseGeneration,
    LangfuseOtelSpanAttributes,
    LangfuseSpan,
    propagate_attributes,
)
from langfuse import __version__ as langfuse_version
from langfuse.api import AnnotationQueueObjectType, AnnotationQueueStatus, NotFoundError
from langfuse.span_filter import is_langfuse_span
from opentelemetry import context as otel_context
from opentelemetry import trace as otel_trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from pdfsum.config import Settings
from pdfsum.llm.base import CallMeta, LLMResult, Usage
from pdfsum.review.service import REVIEW_SCORE
from pdfsum.tracing.langfuse_setup import NO_RETRY, PAGE, find_queue
from pdfsum.tracing.tracer import (
    NOOP_HANDLE,
    Experiment,
    GenerationHandle,
    NoopTracer,
    Outcome,
    ReviewScore,
    SpanHandle,
    TraceHandle,
    Tracer,
)

log = structlog.get_logger()

DOCUMENT_TRACE = "summarise-document"
JUDGE_TRACE = "judge-summary"
EVAL_CASE_TRACE = "eval-case"

EXPORT_TIMEOUT_SECONDS = 5
"""One background send, its retries included; also each read of the Langfuse API."""
WAIT_SECONDS = 4.0
"""The longest the caller waits on Langfuse. After a stop signal a worker needs at most two waits:
the call that was under way when the signal came, and ``shutdown``, which also flushes. It starts
no other call. Compose's time to stop (``WORKER_STOP_GRACE_PERIOD``) allows for ``shutdown``."""

TRACE_ID_LENGTH = 32
OBSERVATION_ID_LENGTH = 16
SINCE_PAGES = 5
"""``review_decisions_since`` is for the log only, so it does not read a long history."""
_OUTCOME_TAGS: dict[Outcome, str] = {"failed": "failed", "held": "held-for-review"}
_OUTCOME_LEVELS: dict[Outcome, Literal["ERROR", "WARNING"]] = {
    "failed": "ERROR",
    "claim_lost": "WARNING",
    "summary_changed": "WARNING",
}


def _unavailable(op: str, error: object, **extra: Any) -> None:
    text = f"{type(error).__name__}: {error}" if isinstance(error, Exception) else str(error)
    log.warning("langfuse_unavailable", op=op, error=text, **extra)


def _valid_id(value: object, length: int) -> str | None:
    """``value`` if it is a well-formed OpenTelemetry id, else None.

    The ids are saved with the document, so a bad one from the SDK must not get that far.
    """
    if (
        isinstance(value, str)
        and re.fullmatch(f"[0-9a-f]{{{length}}}", value)
        and value.strip("0")  # all zeros means "no id"
    ):
        return value
    _unavailable("id", f"the SDK gave an id that is not {length} hex digits")
    return None


@contextmanager
def _guard(op: str) -> Iterator[None]:
    """Log any error of the block and carry on after it."""
    try:
        yield
    except Exception as exc:
        _unavailable(op, exc)


@contextmanager
def _optional(op: str, extra: AbstractContextManager[None]) -> Iterator[None]:
    """Run the block inside ``extra``, or without it if it cannot be entered."""
    with ExitStack() as entered:
        with _guard(op):
            entered.enter_context(extra)
        yield


@contextmanager
def _attached(context: Context) -> Iterator[None]:
    """Run the block in this OpenTelemetry context, whatever thread it is on."""
    token = otel_context.attach(context)
    try:
        yield
    finally:
        otel_context.detach(token)


# --- handles ---


class _Attempt:
    """What every span of one trace shares."""

    def __init__(self, context: Context, provider: str, prompt_version: str, sha256: str) -> None:
        # Holds the session, trace name and tags, with the root as the current span.
        self.context = context
        self.provider = provider
        self.prompt_version = prompt_version
        self.sha256 = sha256


def _usage_details(usage: Usage) -> dict[str, int]:
    return {
        "input": usage.input_tokens,
        "output": usage.output_tokens,
        "cache_read_input_tokens": usage.cache_read_tokens,
    }


class _Generation:
    def __init__(self, observation: LangfuseGeneration) -> None:
        self._observation = observation
        self.trace_id = _valid_id(observation.trace_id, TRACE_ID_LENGTH)
        self.observation_id = _valid_id(observation.id, OBSERVATION_ID_LENGTH)

    def succeed(self, result: LLMResult[Any], cost_usd: Decimal) -> None:
        with _guard("update"):
            self._observation.update(
                output=result.raw,
                model=result.model,
                usage_details=_usage_details(result.usage),
                cost_details={"total": float(cost_usd)},
                metadata={"provider_request_id": result.request_id},
            )
        self._end()

    def fail(
        self,
        error: str,
        error_type: str,
        output: str | None = None,
        *,
        call: CallMeta | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        with _guard("update"):
            self._observation.update(
                output=output,
                level="ERROR",
                status_message=f"{error_type}: {error}",
                metadata={"error_type": error_type}
                | ({} if call is None else {"provider_request_id": call.request_id}),
                model=None if call is None else call.model,
                usage_details=None if call is None else _usage_details(call.usage),
                cost_details=None if cost_usd is None else {"total": float(cost_usd)},
            )
        self._end()

    def _end(self) -> None:
        with _guard("end"):
            self._observation.end()


class _Span:
    def __init__(self, observation: LangfuseSpan, attempt: _Attempt) -> None:
        self._observation = observation
        self._attempt = attempt

    @contextmanager
    def _child(self, name: str, metadata: dict[str, Any]) -> Iterator[SpanHandle]:
        child: _Span | None = None
        with _guard("span"), _attached(self._attempt.context):
            child = _Span(
                self._observation.start_observation(name=name, as_type="span", metadata=metadata),
                self._attempt,
            )
        if child is None:
            yield NOOP_HANDLE
            return
        try:
            yield child
        except BaseException as exc:
            child.error(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            child._end()

    def span(self, name: str, **metadata: Any) -> AbstractContextManager[SpanHandle]:
        return self._child(name, metadata)

    def generation(
        self,
        name: str,
        *,
        model: str,
        prompt: str,
        pages: tuple[int, int] | None = None,
        **metadata: Any,
    ) -> GenerationHandle:
        with _guard("generation"), _attached(self._attempt.context):
            return _Generation(
                self._observation.start_observation(
                    name=name,
                    as_type="generation",
                    model=model,
                    input=prompt,
                    metadata={
                        "pages": None if pages is None else f"{pages[0]}-{pages[1]}",
                        "content_sha256": self._attempt.sha256,
                        "provider": self._attempt.provider,
                        "prompt_version": self._attempt.prompt_version,
                        **metadata,  # a judge's call in an eval case has its own version
                    },
                )
            )
        return NOOP_HANDLE

    def update(self, **metadata: Any) -> None:
        with _guard("update"):
            self._observation.update(metadata=metadata)

    def error(self, message: str) -> None:
        with _guard("update"):
            self._observation.update(level="ERROR", status_message=message)

    def _end(self) -> None:
        with _guard("end"):
            self._observation.end()


class _Trace(_Span):
    def __init__(self, observation: LangfuseSpan, attempt: _Attempt) -> None:
        super().__init__(observation, attempt)
        self.trace_id = _valid_id(observation.trace_id, TRACE_ID_LENGTH)
        self._finished = False
        self._error: str | None = None

    def attach_pdf(self, path: Path) -> None:
        # Not a Langfuse media attachment: with today's configuration the upload
        # address Langfuse hands out is unreachable (TRACING_AND_EVALUATIONS.md §2.2).
        self.update(pdf_path=str(path))

    def finish(self, outcome: Outcome, *, error: str | None = None, output: Any = None) -> None:
        self._finished = True
        self._error = error
        with _guard("update"):
            self._observation.update(
                metadata={"outcome": outcome},
                output=output,
                level=_OUTCOME_LEVELS.get(outcome),
                status_message=error,
            )
        tag = _OUTCOME_TAGS.get(outcome)
        if tag is not None:
            # Entering this sets the tags (the provider's and this one) on the root span.
            with (
                _guard("update"),
                _attached(self._attempt.context),
                propagate_attributes(tags=[tag]),
            ):
                pass

    def crashed(self, exc: BaseException) -> None:
        """An exception left the attempt. It failed, unless its outcome is already recorded.

        A reason that is already there is kept; the exception is then in the metadata only.
        """
        message = f"{type(exc).__name__}: {exc}"
        if not self._finished:
            self.finish("failed", error=message)
        elif self._error is None:
            self.error(message)
        self.update(exception=message)


# --- eval runs ---


@contextmanager
def _in_experiment(
    experiment: Experiment, item_id: str, expected_output: Any, root_id: str
) -> Iterator[None]:
    """Make the current span, and every span under it, an item of the experiment.

    An experiment is nothing but these span attributes: Langfuse 4 has no call to create a run or
    to add a trace to one. ``Langfuse.run_experiment`` sets the same ones, but it would have to run
    our cases itself. The helper it uses is private, so it is imported only here: if an SDK
    upgrade moves it, the case is still traced, only outside the experiment (``_optional``).
    """
    from langfuse._client.constants import LANGFUSE_SDK_EXPERIMENT_ENVIRONMENT
    from langfuse._client.propagation import PropagatedExperimentAttributes, _propagate_attributes

    expected = json.dumps(expected_output)
    linked = PropagatedExperimentAttributes(
        experiment_id=experiment.id,
        experiment_name=experiment.name,
        experiment_metadata=json.dumps(experiment.metadata),
        experiment_dataset_id=experiment.dataset_id,
        experiment_item_id=item_id,
        experiment_item_metadata=None,
        experiment_item_root_observation_id=root_id,
    )
    with _propagate_attributes(experiment=linked):
        root = otel_trace.get_current_span()
        root.set_attribute(
            LangfuseOtelSpanAttributes.ENVIRONMENT, LANGFUSE_SDK_EXPERIMENT_ENVIRONMENT
        )
        root.set_attribute(LangfuseOtelSpanAttributes.EXPERIMENT_ITEM_EXPECTED_OUTPUT, expected)
        yield


# --- the tracer ---


class LangfuseTracer:
    enabled = True

    def __init__(
        self, client: Langfuse, *, review_queue: str, wait_seconds: float = WAIT_SECONDS
    ) -> None:
        self._client = client
        self._review_queue = review_queue
        self._wait_seconds = wait_seconds
        self._queue_id: str | None = None

    @contextmanager
    def _trace(
        self,
        op: str,
        name: str,
        metadata: dict[str, Any],
        *,
        trace_input: dict[str, Any],
        session_id: str | None = None,
        link: Callable[[str], AbstractContextManager[None]] = lambda _root_id: nullcontext(),
    ) -> Iterator[TraceHandle]:
        """``link`` gets the root span's id; what it adds to the context reaches every span."""
        trace: _Trace | None = None
        provider = str(metadata["provider"])
        with (
            _guard(op),
            _attached(Context()),  # a clean one: no other library's span becomes our parent
            propagate_attributes(
                session_id=session_id,
                trace_name=name,
                tags=[f"provider:{provider}"],
            ),
            self._client.start_as_current_observation(
                name=name,
                as_type="span",
                end_on_exit=False,
                input=trace_input,
                metadata=metadata,
            ) as root,
            _optional("experiment_link", link(root.id)),
        ):
            trace = _Trace(
                root,
                _Attempt(
                    otel_context.get_current(),
                    provider,
                    metadata["prompt_version"],
                    metadata["content_sha256"],
                ),
            )
        if trace is None:
            yield NOOP_HANDLE
            return
        try:
            yield trace
        except BaseException as exc:
            trace.crashed(exc)
            raise
        finally:
            trace._end()

    def document_trace(
        self,
        *,
        document_id: UUID,
        asx_id: str,
        attempt: int,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
        original_name: str = "",
        page_count: int | None = None,
    ) -> AbstractContextManager[TraceHandle]:
        return self._trace(
            "document_trace",
            DOCUMENT_TRACE,
            {
                "document_id": str(document_id),
                "asx_announcement_id": asx_id,
                "original_name": original_name,
                "attempt": attempt,
                "provider": provider,
                "model": model,
                "prompt_version": prompt_version,
                "content_sha256": sha256,
                "page_count": page_count,
            },
            trace_input={"file": original_name, "attempt": attempt},
            session_id=str(document_id),
        )

    def judge_trace(
        self,
        *,
        document_id: UUID,
        document_trace_id: str | None,
        asx_id: str,
        attempt: int,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
        original_name: str = "",
    ) -> AbstractContextManager[TraceHandle]:
        return self._trace(
            "judge_trace",
            JUDGE_TRACE,
            {
                "document_id": str(document_id),
                "document_trace_id": document_trace_id,
                "asx_announcement_id": asx_id,
                "original_name": original_name,
                "attempt": attempt,
                "provider": provider,
                "model": model,
                "prompt_version": prompt_version,
                "content_sha256": sha256,
            },
            trace_input={"file": original_name, "attempt": attempt},
            session_id=str(document_id),
        )

    def experiment(
        self, *, dataset: str, experiment_id: str, name: str, metadata: dict[str, str]
    ) -> Experiment:
        def find() -> str | None:
            try:
                return str(self._client.api.datasets.get(dataset, request_options=NO_RETRY).id)
            except NotFoundError:
                log.warning(
                    "eval_dataset_missing",
                    dataset=dataset,
                    hint="Run `pdfsum eval sync-dataset` so that runs are shown with the dataset.",
                )
                return None

        return Experiment(experiment_id, name, self._bounded("experiment", find), metadata)

    def eval_case_trace(
        self,
        *,
        experiment: Experiment,
        case_id: str,
        item_id: str,
        item_input: dict[str, Any],
        expected_output: Any,
        reviewed: bool,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
    ) -> AbstractContextManager[TraceHandle]:
        return self._trace(
            "eval_case_trace",
            EVAL_CASE_TRACE,
            {
                "case_id": case_id,
                "reviewed": reviewed,
                "experiment": experiment.name,
                "provider": provider,
                "model": model,
                "prompt_version": prompt_version,
                "content_sha256": sha256,
            },
            trace_input=item_input,
            link=lambda root_id: _in_experiment(experiment, item_id, expected_output, root_id),
        )

    def score_experiment(
        self, experiment: Experiment, *, name: str, value: bool, comment: str | None = None
    ) -> None:
        with _guard("score"):  # only queued here; the SDK sends it in the background
            self._client.create_score(
                dataset_run_id=experiment.id,  # the API's older name for an experiment
                name=name,
                value=value,
                data_type="BOOLEAN",
                comment=comment,
            )

    def score(
        self,
        *,
        trace_id: str,
        name: str,
        value: float | str | bool,
        comment: str | None = None,
    ) -> None:
        with _guard("score"):  # only queued here; the SDK sends it in the background
            if isinstance(value, str):
                self._client.create_score(
                    trace_id=trace_id,
                    name=name,
                    value=value,
                    data_type="CATEGORICAL",
                    comment=comment,
                )
            else:
                self._client.create_score(
                    trace_id=trace_id,
                    name=name,
                    value=value,
                    data_type="BOOLEAN" if isinstance(value, bool) else "NUMERIC",
                    comment=comment,
                )

    def add_to_review_queue(self, trace_id: str) -> bool:
        def add(queue_id: str) -> bool:
            self._client.api.annotation_queues.create_queue_item(
                queue_id,
                object_id=trace_id,
                object_type=AnnotationQueueObjectType.TRACE,
                request_options=NO_RETRY,
            )
            return True

        return self._bounded("add_to_review_queue", lambda: self._with_queue(add)) or False

    def queued_traces(self, since: datetime) -> set[str] | None:
        def read(queue_id: str) -> set[str]:
            found: set[str] = set()
            queues = self._client.api.annotation_queues
            for page in self._numbers():
                items = queues.list_queue_items(
                    queue_id, page=page, limit=PAGE, request_options=NO_RETRY
                )
                for item in items.data:
                    # Only what still waits: a summary that was reviewed and then taken down
                    # must be added again.
                    if (
                        item.object_type == AnnotationQueueObjectType.TRACE
                        and item.status == AnnotationQueueStatus.PENDING
                    ):
                        found.add(item.object_id)
                # Newest first, so older pages hold only older items.
                if page >= items.meta.total_pages or items.data[-1].created_at < since:
                    break
            return found

        return self._bounded("queued_traces", lambda: self._with_queue(read))

    def _with_queue[R](self, call: Callable[[str], R]) -> R:
        """Call with the queue's id. It is looked up once, and again after any failure: the
        queue may have been made, or deleted and made again, since."""
        try:
            if self._queue_id is None:
                queue = find_queue(self._client.api, self._review_queue)
                if queue is None:
                    raise LookupError(
                        f"Langfuse has no annotation queue named {self._review_queue!r}; "
                        "run `pdfsum langfuse setup`"
                    )
                self._queue_id = queue.id
            return call(self._queue_id)
        except Exception:
            self._queue_id = None
            raise

    def _numbers(self) -> Iterator[int]:
        """1, 2, 3 ... until the caller has given up waiting, then an error."""
        deadline = time.monotonic() + self._wait_seconds
        for number in itertools.count(1):
            if time.monotonic() > deadline:
                raise TimeoutError("too many pages to read in time")
            yield number

    def review_decisions(self, trace_ids: Sequence[str]) -> list[ReviewScore] | None:
        ids = ",".join(trace_ids)
        return self._bounded("review_decisions", lambda: self._read_scores(trace_id=ids))

    def review_decisions_since(self, since: datetime) -> list[ReviewScore]:
        return (
            self._bounded(
                "review_decisions_since",
                lambda: self._read_scores(since=since, max_pages=SINCE_PAGES),
            )
            or []
        )

    def _read_scores(
        self,
        *,
        trace_id: str | None = None,
        since: datetime | None = None,
        max_pages: int | None = None,
    ) -> list[ReviewScore]:
        found: list[ReviewScore] = []
        cursor: str | None = None
        for number in self._numbers():
            page = self._client.api.scores.get_many(
                name=REVIEW_SCORE,
                fields="details,subject,annotation",
                trace_id=trace_id,
                from_timestamp=since,
                limit=PAGE,
                cursor=cursor,
                request_options=NO_RETRY,
            )
            found += [_review_score(score) for score in page.data]
            cursor = page.meta.cursor
            if not cursor or number == max_pages:
                break
        return found

    def flush(self) -> None:
        self._bounded("flush", lambda: self._client.flush())

    def shutdown(self) -> None:
        self._bounded("shutdown", lambda: self._client.shutdown())

    def _bounded[R](self, op: str, call: Callable[[], R]) -> R | None:
        """Run ``call`` in a daemon thread and wait at most ``wait_seconds`` for it."""
        done: list[R] = []

        def run() -> None:
            with _guard(op):
                done.append(call())

        with _guard(op):
            thread = threading.Thread(target=run, name=f"langfuse-{op}", daemon=True)
            thread.start()
            thread.join(self._wait_seconds)
            if thread.is_alive():
                _unavailable(op, f"no answer within {self._wait_seconds:g} s")
        return done[0] if done else None


def _text(value: Any) -> str:
    return str(value.value if isinstance(value, Enum) else value)


def _review_score(score: Any) -> ReviewScore:
    subject = score.subject
    kind = getattr(subject, "kind", None)
    trace_id = subject.id if kind == "trace" else getattr(subject, "trace_id", None)
    return ReviewScore(
        score_id=score.id,
        trace_id=trace_id or "",
        name=score.name,
        value=str(score.value),
        author=score.author_user_id or "",
        comment=score.comment,
        updated_at=score.updated_at,
        source=_text(score.source),
        data_type=_text(score.data_type),
        subject=kind or "",
    )


# --- background failures ---


class _SdkLogs(logging.Handler):
    """Passes the SDK's own warnings to structlog instead of printing them as plain text.

    The exporter explains a failed send only in its log. That text is kept in ``reason`` for
    ``_ReportingExporter``, which logs the failure once, with the traces it lost.
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.reason: str | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name.startswith("opentelemetry.exporter"):
                self.reason = record.getMessage()
            else:
                _unavailable("sdk", record.getMessage())
        except Exception:
            self.handleError(record)


_sdk_logs = _SdkLogs()


def _route_sdk_logs() -> None:
    for name in ("langfuse", "opentelemetry"):
        logger = logging.getLogger(name)
        if _sdk_logs not in logger.handlers:
            logger.addHandler(_sdk_logs)
        logger.propagate = False


class _ReportingExporter(SpanExporter):
    """The OTLP exporter, with failures logged. It runs in the SDK's background thread."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        _sdk_logs.reason = None
        error: object
        try:
            result = self._inner.export(spans)
            error = _sdk_logs.reason or "the send failed"
        except Exception as exc:
            result, error = SpanExportResult.FAILURE, exc
        if result is not SpanExportResult.SUCCESS:
            traces = sorted({f"{s.context.trace_id:032x}" for s in spans if s.context})
            _unavailable("export", error, spans_lost=len(spans), trace_ids=traces)
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


# --- set-up ---


def make_client(settings: Settings) -> Langfuse:
    public_key = settings.langfuse_public_key
    secret_key = settings.langfuse_secret_key.get_secret_value()
    host = settings.langfuse_host.rstrip("/")
    _route_sdk_logs()
    # The same endpoint and headers as the SDK's default exporter, which cannot be wrapped.
    credentials = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    exporter = OTLPSpanExporter(
        endpoint=f"{host}/api/public/otel/v1/traces",
        headers={
            "Authorization": f"Basic {credentials}",
            "x-langfuse-sdk-name": "python",
            "x-langfuse-sdk-version": langfuse_version,
            "x-langfuse-public-key": public_key,
            "x-langfuse-ingestion-version": "4",
        },
        timeout=EXPORT_TIMEOUT_SECONDS,
        compression=Compression.Gzip,
    )
    return Langfuse(
        public_key=public_key,
        secret_key=secret_key,
        base_url=host,
        timeout=EXPORT_TIMEOUT_SECONDS,
        tracer_provider=TracerProvider(sampler=ALWAYS_ON, shutdown_on_exit=False),
        should_export_span=is_langfuse_span,
        span_exporter=_ReportingExporter(exporter),
    )


def make_tracer(settings: Settings) -> Tracer:
    """The tracer for these settings. Never raises: without Langfuse, documents still run.

    ``LANGFUSE_ENABLED=true`` without both keys logs ``tracing_off`` once and traces nothing.
    Call it from an entry point only (the CLI), so tests never reach a real Langfuse.
    """
    if not settings.langfuse_enabled:
        return NoopTracer()
    if not settings.langfuse_public_key or not settings.langfuse_secret_key.get_secret_value():
        log.warning(
            "tracing_off",
            reason="LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY is empty",
            hint="Run `docker compose run --rm init`, or set LANGFUSE_ENABLED=false.",
        )
        return NoopTracer()
    try:
        client = make_client(settings)
    except Exception as exc:
        _unavailable("start", exc)
        return NoopTracer()
    return LangfuseTracer(
        client, review_queue=settings.langfuse_review_queue, wait_seconds=WAIT_SECONDS
    )
