"""Summarise one PDF: one call when it fits, otherwise sections then a combine call.

Prompts are filled with ``str.format`` on their own placeholders only. Text that comes from
elsewhere (the section notes, a schema error) is appended after formatting, because it holds
braces that ``format`` would misread.
"""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from decimal import Decimal
from pathlib import Path
from threading import Event
from typing import Any, NamedTuple
from uuid import UUID

import structlog

from pdfsum.config import Settings
from pdfsum.llm.base import (
    CallKind,
    CallMeta,
    CallStopped,
    LLMClient,
    LLMResult,
    PdfInput,
    PermanentLLMError,
    ProviderBusy,
    ProviderUnavailable,
    SchemaError,
    T,
    TransientLLMError,
)
from pdfsum.llm.costs import Prices, cost_usd
from pdfsum.pdf.tools import split_ranges
from pdfsum.summarise.prompts import load_prompt
from pdfsum.summarise.render import render_markdown
from pdfsum.summarise.schema import SectionNotes, Summary
from pdfsum.tracing.tracer import NOOP_HANDLE, SpanHandle

_WAIT_SECONDS = 0.5

log = structlog.get_logger(__name__)


class CallRecord(NamedTuple):
    """One model call, kept so it can be written to ``llm_calls``. A failed call has ``error``.

    ``failed_call`` is what a failed call used, when the model did answer (``SchemaError``, or a
    refusal).
    """

    kind: CallKind
    section_index: int | None
    page_range: tuple[int, int] | None
    result: LLMResult[Any] | None
    error: str | None
    error_type: str | None = None
    model: str = ""
    # The Langfuse generation of this call; None when nothing is traced.
    trace_id: str | None = None
    observation_id: str | None = None
    failed_call: CallMeta | None = None
    # The id of its ``llm_calls`` row, if it must be known before the row is written.
    row_id: UUID | None = None


class SummaryOutcome(NamedTuple):
    summary: Summary
    markdown: str
    calls: list[CallRecord]
    model: str
    prompt_version: str


class _TooLarge(Exception):
    """Internal: a section call was too large (or the run was aborted because one was)."""


class _GivenUp(Exception):
    """Internal: another section failed, or the summary was interrupted: this one makes no call."""


def _not_the_provider(error: BaseException) -> int:
    if isinstance(error, ProviderUnavailable):
        return 0
    return 1 if isinstance(error, ProviderBusy) else 2


def _call_name(
    kind: CallKind, section_index: int | None, page_range: tuple[int, int] | None
) -> str:
    """How the call is called in its trace: ``single``, ``section 2 (pages 41-80)``, ``combine``."""
    if section_index is None or page_range is None:
        return kind
    return f"{kind} {section_index + 1} (pages {page_range[0]}-{page_range[1]})"


def summarise_document(
    pdf_path: Path,
    n_pages: int,
    client: LLMClient,
    model: str,
    settings: Settings,
    on_progress: Callable[[], None] | None = None,
    *,
    trace: SpanHandle = NOOP_HANDLE,
    prices: Prices | None = None,
) -> SummaryOutcome:
    """Summarise ``pdf_path`` (``n_pages`` pages).

    ``on_progress`` is called before every model call (the worker uses it as a heartbeat and
    to renew the document's lock). It may be called from several threads. If it raises, the
    summary stops and that exception propagates.

    Every model call is a generation under ``trace`` (the ``summarise`` step), with its cost
    from ``prices``.

    Whatever is raised carries the calls that ended so far as ``exc.calls``, so failed work still
    gets its ``llm_calls`` rows. A call that ``KeyboardInterrupt`` finds under way has no record;
    sections under way are not waited for.
    """
    records: list[CallRecord] = []
    try:
        ctx = _Ctx(pdf_path, n_pages, client, model, settings, on_progress, trace, prices or {})
        summary = _summarise(ctx, records)
    except BaseException as exc:
        exc.calls = records  # type: ignore[attr-defined]
        raise
    return SummaryOutcome(
        summary=summary,
        markdown=render_markdown(summary),
        calls=records,
        model=model,
        prompt_version=settings.prompt_version,
    )


def _summarise(ctx: "_Ctx", records: list[CallRecord]) -> Summary:
    n_pages, settings = ctx.n_pages, ctx.settings
    summary: Summary | None = None
    if ctx.client.fits_single_request(ctx.pdf_path, n_pages):
        ctx.trace.update(path="single")
        try:
            summary = ctx.single(records)
        except PermanentLLMError as exc:
            if exc.reason != "too_large":
                raise
            log.warning("single_request_too_large", pages=n_pages)
    if summary is None:
        ctx.trace.update(path="split")
        summary = ctx.split_and_combine(records)
    if n_pages <= settings.long_doc_pages and summary.sections:
        # The contract: a short document has no sections. Enforce it here, not only in the prompt.
        log.warning("sections_dropped", count=len(summary.sections), pages=n_pages)
        summary = summary.model_copy(update={"sections": []})
    return summary


class _Ctx:
    def __init__(
        self,
        pdf_path: Path,
        n_pages: int,
        client: LLMClient,
        model: str,
        settings: Settings,
        on_progress: Callable[[], None] | None,
        trace: SpanHandle,
        prices: Prices,
    ) -> None:
        self.pdf_path = pdf_path
        self.n_pages = n_pages
        self.client = client
        self.model = model
        self.settings = settings
        self.on_progress = on_progress
        self.trace = trace
        self.prices = prices
        self.long_doc = "true" if n_pages > settings.long_doc_pages else "false"

    def _template(self, name: str) -> str:
        return load_prompt(name, self.settings.prompt_version, self.settings.prompts_dir)

    def _cost(self, used: CallMeta | None) -> Decimal | None:
        if used is None:
            return None
        return cost_usd(used.model, used.usage, self.prices, provider=used.provider)

    def _call(
        self,
        records: list[CallRecord],
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        section_index: int | None,
        pdf: PdfInput | None,
        given_up: Event | None = None,
    ) -> T:
        """One model call; on a ``SchemaError`` ask once more with the error appended.

        Once ``given_up`` is set, no call is made: it raises ``_GivenUp``.
        """

        def go_on() -> None:
            if given_up is not None and given_up.is_set():
                raise _GivenUp

        page_range = (pdf.first_page, pdf.last_page) if pdf else None
        for attempt in (1, 2):
            go_on()
            if self.on_progress:
                self.on_progress()
                go_on()  # it may have renewed the lock, which can take a while
            generation = self.trace.generation(
                _call_name(kind, section_index, page_range),
                model=self.model,
                prompt=prompt,
                pages=page_range,
                kind=kind,
                section_index=section_index,
                **{"try": attempt},
            )
            record = CallRecord(
                kind,
                section_index,
                page_range,
                None,
                None,
                None,
                self.model,
                generation.trace_id,
                generation.observation_id,
            )
            try:
                result = self.client.generate(
                    kind=kind, prompt=prompt, schema=schema, model=self.model, pdf=pdf
                )
            except SchemaError as exc:
                used = exc.call
                generation.fail(
                    exc.error, "SchemaError", output=exc.raw, call=used, cost_usd=self._cost(used)
                )
                records.append(
                    record._replace(error=exc.error, error_type="SchemaError", failed_call=used)
                )
                if attempt == 2:
                    raise TransientLLMError(
                        f"The model's answer did not fit the schema twice: {exc.error}"
                    ) from exc
                prompt = (
                    f"{prompt}\n\nYour previous answer was not valid: {exc.error}\n"
                    "Return only JSON that matches the schema."
                )
            except (TransientLLMError, PermanentLLMError, ProviderUnavailable) as exc:
                used = exc.call if isinstance(exc, PermanentLLMError) else None
                error_type = type(exc).__name__
                generation.fail(str(exc), error_type, call=used, cost_usd=self._cost(used))
                if not isinstance(exc, CallStopped) or exc.tried:
                    records.append(
                        record._replace(error=str(exc), error_type=error_type, failed_call=used)
                    )
                raise
            except BaseException as exc:
                generation.fail(str(exc), type(exc).__name__)
                raise
            else:
                generation.succeed(
                    result,
                    cost_usd(result.model, result.usage, self.prices, provider=result.provider),
                )
                records.append(record._replace(result=result))
                return result.parsed
        raise AssertionError("unreachable")  # pragma: no cover

    def single(self, records: list[CallRecord]) -> Summary:
        prompt = self._template("summarise").format(page_count=self.n_pages, long_doc=self.long_doc)
        return self._call(
            records,
            kind="single",
            prompt=prompt,
            schema=Summary,
            section_index=None,
            pdf=PdfInput(self.pdf_path, 1, self.n_pages),
        )

    def split_and_combine(self, records: list[CallRecord]) -> Summary:
        size = max(1, min(self.settings.section_pages, self.client.max_pages))
        try:
            notes = self._sections(records, size)
        except _TooLarge:
            smaller = max(1, size // 2)
            log.warning("sections_too_large", size=size, retry_size=smaller)
            try:
                notes = self._sections(records, smaller)
            except _TooLarge:
                raise PermanentLLMError("too_large") from None
        notes_json = json.dumps([n.model_dump() for n in notes], indent=2)
        prompt = (
            self._template("combine").format(page_count=self.n_pages, long_doc=self.long_doc)
            + "\n\n## Notes\n\n"
            + notes_json
        )
        return self._call(
            records,
            kind="combine",
            prompt=prompt,
            schema=Summary,
            section_index=None,
            pdf=None,
        )

    def _sections(self, records: list[CallRecord], size: int) -> list[SectionNotes]:
        """Summarise every section in parallel. Results come back in section order.

        Once one section has failed, the others make no new call: it would be paid for nothing.
        Calls under way are waited for.
        """
        template = self._template("section")
        ranges = split_ranges(self.n_pages, size)
        given_up = Event()  # set when a section has failed, or the summary is interrupted
        made: list[list[CallRecord]] = [[] for _ in ranges]  # each section's own calls

        def run(index: int) -> tuple[SectionNotes | None, BaseException | None]:
            first, last = ranges[index]
            prompt = template.format(first_page=first, last_page=last, page_count=self.n_pages)
            try:
                notes = self._call(
                    made[index],
                    kind="section",
                    prompt=prompt,
                    schema=SectionNotes,
                    section_index=index,
                    pdf=PdfInput(self.pdf_path, first, last),
                    given_up=given_up,
                )
            except _GivenUp:
                return None, None
            except Exception as exc:  # noqa: BLE001 - re-raised below, after all records are kept
                given_up.set()
                return None, exc
            return notes, None

        workers = max(
            1, min(self.settings.max_concurrency, self.client.max_concurrency, len(ranges))
        )
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            # Each call gets a copy of the log context, so its lines carry the document's ids.
            futures = [pool.submit(copy_context().run, run, i) for i in range(len(ranges))]
            # In short waits: on Windows, Ctrl+C is not seen during a long one.
            while wait(futures, timeout=_WAIT_SECONDS).not_done:
                pass
            outcomes = [future.result() for future in futures]
        except BaseException:
            # A process told to stop may have only seconds left: what ended is kept, now.
            given_up.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            pool.shutdown()
        finally:
            for calls in made:
                records.extend(calls)

        too_large = False
        errors: list[BaseException] = []
        notes: list[SectionNotes] = []
        for parsed, error in outcomes:
            if isinstance(error, PermanentLLMError) and error.reason == "too_large":
                too_large = True
            elif error is not None:
                errors.append(error)
            if parsed is not None:
                notes.append(parsed)
        if errors:
            # Trouble with the provider first: it decides whether the attempt counts and whether
            # the worker waits. Else the first section's.
            raise min(errors, key=_not_the_provider)
        if too_large:
            raise _TooLarge
        return notes
