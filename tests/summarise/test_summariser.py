import _thread
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from structlog.testing import capture_logs

from pdfsum.config import Settings
from pdfsum.llm.base import (
    CallKind,
    CallMeta,
    LLMResult,
    PdfInput,
    PermanentLLMError,
    SchemaError,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.summarise.prompts import load_prompt
from pdfsum.summarise.render import render_markdown
from pdfsum.summarise.schema import Fact, Section, SectionNotes, Summary
from pdfsum.summarise.summariser import summarise_document

PDF = Path("x.pdf")
PROMPTS = Path(__file__).resolve().parents[2] / "prompts"


def make_settings(**kw: Any) -> Settings:
    return Settings(
        _env_file=None,
        anthropic_api_key="k",
        prompts_dir=PROMPTS,
        **kw,
    )


def summary(headline: str = "ABC result") -> Summary:
    return Summary(
        headline=headline,
        announcement_type="results",
        key_points=["a", "b", "c"],
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )


def notes(first: int, last: int) -> SectionNotes:
    return SectionNotes(
        first_page=first,
        last_page=last,
        facts=[Fact(text="Profit {up}", figures=["$1m"], page=first)],
    )


def test_small_doc_single_call() -> None:
    fake = FakeLLMClient([summary()])
    out = summarise_document(PDF, 5, fake, "m1", make_settings())
    assert [c.kind for c in fake.calls] == ["single"]
    assert fake.calls[0].pdf is not None and fake.calls[0].pdf[1:] == (1, 5)
    assert fake.calls[0].model == "m1"
    assert out.summary == summary()
    assert out.markdown == render_markdown(summary())
    assert out.model == "m1" and out.prompt_version == "v2"
    assert [(c.kind, c.section_index, c.page_range) for c in out.calls] == [
        ("single", None, (1, 5))
    ]
    assert out.calls[0].result is not None and out.calls[0].error is None


def test_large_doc_sections_then_combine() -> None:
    script: list[BaseModel | Exception] = [
        notes(1, 40),
        notes(41, 80),
        notes(81, 95),
        summary("combined"),
    ]
    fake = FakeLLMClient(script, max_pages=40)
    out = summarise_document(PDF, 95, fake, "m", make_settings(section_pages=40))
    kinds = [c.kind for c in fake.calls]
    assert sorted(kinds) == ["combine", "section", "section", "section"]
    assert kinds[-1] == "combine"
    ranges = sorted((c.pdf.first_page, c.pdf.last_page) for c in fake.calls if c.pdf)
    assert ranges == [(1, 40), (41, 80), (81, 95)]
    assert out.summary.headline == "combined"
    assert [(c.kind, c.section_index, c.page_range) for c in out.calls] == [
        ("section", 0, (1, 40)),
        ("section", 1, (41, 80)),
        ("section", 2, (81, 95)),
        ("combine", None, None),
    ]


def test_section_size_is_capped_by_client_max_pages() -> None:
    script: list[BaseModel | Exception] = [notes(1, 10), notes(11, 20), notes(21, 25), summary()]
    fake = FakeLLMClient(script, max_pages=10)
    out = summarise_document(PDF, 25, fake, "m", make_settings(section_pages=40))
    ranges = [c.page_range for c in out.calls if c.kind == "section"]
    assert ranges == [(1, 10), (11, 20), (21, 25)]


def test_too_large_halves_sections_once() -> None:
    script: list[BaseModel | Exception] = [
        PermanentLLMError("too_large"),  # first section call fails
        # redo at 20 pages: 95 -> 5 sections
        notes(1, 20),
        notes(21, 40),
        notes(41, 60),
        notes(61, 80),
        notes(81, 95),
        summary("done"),
    ]
    fake = FakeLLMClient(script, max_pages=40)
    out = summarise_document(PDF, 95, fake, "m", make_settings(section_pages=40, max_concurrency=1))
    section_calls = [c for c in fake.calls if c.kind == "section"]
    sizes = {(c.pdf.last_page - c.pdf.first_page + 1) for c in section_calls if c.pdf}
    assert 20 in sizes
    assert out.summary.headline == "done"
    failed = [c for c in out.calls if c.error is not None]
    assert len(failed) == 1 and failed[0].result is None and "too_large" in failed[0].error  # type: ignore[operator]


def test_too_large_twice_reraises() -> None:
    fake = FakeLLMClient([PermanentLLMError("too_large")] * 20, max_pages=40)
    with pytest.raises(PermanentLLMError, match="too_large"):
        summarise_document(PDF, 95, fake, "m", make_settings(max_concurrency=1))


def test_single_too_large_falls_back_to_sections() -> None:
    script: list[BaseModel | Exception] = [
        PermanentLLMError("too_large"),
        notes(1, 40),
        notes(41, 60),
        summary("s"),
    ]
    fake = FakeLLMClient(script, max_pages=100)
    out = summarise_document(PDF, 60, fake, "m", make_settings(section_pages=40))
    assert [c.kind for c in fake.calls] == ["single", "section", "section", "combine"]
    assert out.summary.headline == "s"
    assert out.calls[0].kind == "single" and out.calls[0].error == "too_large"


def test_single_other_permanent_error_propagates() -> None:
    fake = FakeLLMClient([PermanentLLMError("refusal")])
    with pytest.raises(PermanentLLMError, match="refusal"):
        summarise_document(PDF, 5, fake, "m", make_settings())
    assert len(fake.calls) == 1


def test_schema_error_reasks_once_then_succeeds() -> None:
    fake = FakeLLMClient([SchemaError("{bad", "bad json {x}"), summary()])
    out = summarise_document(PDF, 5, fake, "m", make_settings())
    assert len(fake.calls) == 2
    assert fake.calls[1].prompt.startswith(fake.calls[0].prompt)
    assert "bad json {x}" in fake.calls[1].prompt
    assert [c.error is not None for c in out.calls] == [True, False]


def test_schema_error_twice_raises_transient() -> None:
    fake = FakeLLMClient([SchemaError("a", "e1"), SchemaError("b", "e2")])
    with pytest.raises(TransientLLMError):
        summarise_document(PDF, 5, fake, "m", make_settings())
    assert len(fake.calls) == 2


def test_schema_error_reask_applies_to_section_calls() -> None:
    script: list[BaseModel | Exception] = [
        SchemaError("a", "e1"),
        notes(1, 10),
        notes(11, 12),
        summary(),
    ]
    fake = FakeLLMClient(script, max_pages=10)
    summarise_document(PDF, 12, fake, "m", make_settings(max_concurrency=1))
    assert "e1" in fake.calls[1].prompt
    assert fake.calls[1].pdf == fake.calls[0].pdf


@pytest.mark.parametrize(("n_pages", "expected"), [(20, "false"), (21, "true")])
def test_long_doc_flag_passed_in_prompt(n_pages: int, expected: str) -> None:
    fake = FakeLLMClient([summary()])
    summarise_document(PDF, n_pages, fake, "m", make_settings(long_doc_pages=20))
    assert f"Long document: {expected}" in fake.calls[0].prompt
    assert f"has {n_pages} pages" in fake.calls[0].prompt


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("name", ["summarise", "section", "combine"])
def test_every_template_placeholder_is_filled(name: str, version: str) -> None:
    template = load_prompt(name, version, PROMPTS)
    assert re.findall(r"{[a-z_]+}", template), "template has placeholders"
    n = 60
    if name == "section":
        fake = FakeLLMClient([notes(1, 10), notes(11, 12), summary()], max_pages=10)
        summarise_document(PDF, 12, fake, "m", make_settings(prompt_version=version))
        prompt = fake.calls[0].prompt
    elif name == "combine":
        fake = FakeLLMClient([notes(1, 10), notes(11, 12), summary()], max_pages=10)
        summarise_document(PDF, 12, fake, "m", make_settings(prompt_version=version))
        prompt = fake.calls[-1].prompt
    else:
        fake = FakeLLMClient([summary()])
        summarise_document(PDF, n, fake, "m", make_settings(prompt_version=version))
        prompt = fake.calls[0].prompt
    # no template placeholder is left; JSON braces from the notes are not placeholders
    assert not re.findall(r"{(?:page_count|long_doc|first_page|last_page)}", prompt)


def test_on_progress_called_once_per_llm_call() -> None:
    ticks: list[int] = []
    script: list[BaseModel | Exception] = [
        SchemaError("a", "e"),
        notes(1, 10),
        notes(11, 12),
        summary(),
    ]
    fake = FakeLLMClient(script, max_pages=10)
    summarise_document(
        PDF, 12, fake, "m", make_settings(max_concurrency=1), on_progress=lambda: ticks.append(1)
    )
    assert len(ticks) == len(fake.calls) == 4


def test_calls_carry_usage_and_latency_from_ready_results() -> None:
    ready = LLMResult(
        parsed=summary(),
        raw="{}",
        usage=Usage(100, 20, 0),
        latency_ms=450,
        model="m",
        provider="fake",
    )
    out = summarise_document(PDF, 3, FakeLLMClient([ready]), "m", make_settings())
    assert out.calls[0].result is ready


class _KeyedClient:
    """Answers each section by its first page, not by call order.

    Every section call waits at a barrier, so the test only passes if the sections really run
    at the same time. Section 0 then waits until the others have finished, so it completes last.
    """

    provider = "keyed"

    def __init__(self, n_sections: int, max_pages: int, max_concurrency: int = 3) -> None:
        self.max_pages = max_pages
        self.max_concurrency = max_concurrency
        self.n_sections = n_sections
        self.barrier = threading.Barrier(n_sections, timeout=5)
        self.others_done = threading.Semaphore(0)
        self.lock = threading.Lock()
        self.finished: list[int] = []
        self.combine_prompt = ""

    def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
        return False

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[Any],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[Any]:
        if kind == "combine":
            self.combine_prompt = prompt
            parsed: BaseModel = summary("combined")
        else:
            assert pdf is not None
            self.barrier.wait()  # raises BrokenBarrierError if the sections run one by one
            if pdf.first_page == 1:
                for _ in range(self.n_sections - 1):
                    assert self.others_done.acquire(timeout=5)
            parsed = notes(pdf.first_page, pdf.last_page)
            with self.lock:
                self.finished.append(pdf.first_page)
            if pdf.first_page != 1:
                self.others_done.release()
        return LLMResult(
            parsed=parsed, raw="{}", usage=Usage(0, 0, 0), latency_ms=0, model=model, provider="k"
        )


def test_sections_run_in_parallel_and_results_keep_section_order() -> None:
    client = _KeyedClient(n_sections=3, max_pages=10)
    out = summarise_document(PDF, 25, client, "m", make_settings(max_concurrency=3))
    # section 0 really did finish last
    assert client.finished[-1] == 1 and sorted(client.finished) == [1, 11, 21]
    # but the results are in section order
    assert [(c.kind, c.section_index, c.page_range) for c in out.calls] == [
        ("section", 0, (1, 10)),
        ("section", 1, (11, 20)),
        ("section", 2, (21, 25)),
        ("combine", None, None),
    ]
    prompt = client.combine_prompt
    positions = [prompt.index(f'"first_page": {n}') for n in (1, 11, 21)]
    assert positions == sorted(positions)
    assert "Profit {up}" in prompt  # braces in the notes survive


def test_failed_calls_are_attached_to_a_transient_error() -> None:
    fake = FakeLLMClient([SchemaError("a", "e1"), SchemaError("b", "e2")])
    with pytest.raises(TransientLLMError) as caught:
        summarise_document(PDF, 5, fake, "m", make_settings())
    calls = caught.value.calls
    assert [(c.kind, c.result, c.model) for c in calls] == [("single", None, "m")] * 2
    assert [c.error for c in calls] == ["e1", "e2"]


def test_a_schema_failed_call_keeps_what_it_used() -> None:
    call = CallMeta(Usage(100, 20, 0), "m", "anthropic", 700, "req_9")
    fake = FakeLLMClient([SchemaError("a", "e1", call=call), summary()])
    out = summarise_document(PDF, 5, fake, "m", make_settings())
    assert [c.failed_call for c in out.calls] == [call, None]


def test_failed_calls_are_attached_to_a_permanent_error() -> None:
    fake = FakeLLMClient([PermanentLLMError("refusal")])
    with pytest.raises(PermanentLLMError) as caught:
        summarise_document(PDF, 5, fake, "m", make_settings())
    calls = caught.value.calls
    assert [(c.error, c.error_type) for c in calls] == [("refusal", "PermanentLLMError")]


def test_calls_made_before_a_later_failure_are_kept() -> None:
    script: list[BaseModel | Exception] = [notes(1, 10), TransientLLMError("boom")]
    fake = FakeLLMClient(script, max_pages=10)
    with pytest.raises(TransientLLMError) as caught:
        summarise_document(PDF, 12, fake, "m", make_settings(max_concurrency=1))
    calls = caught.value.calls
    assert [(c.kind, c.error is None) for c in calls] == [("section", True), ("section", False)]


def test_calls_are_attached_to_any_other_error_too() -> None:
    def stop() -> None:
        raise RuntimeError("stop")

    fake = FakeLLMClient([summary()])
    with pytest.raises(RuntimeError) as caught:
        summarise_document(PDF, 5, fake, "m", make_settings(), on_progress=stop)
    assert caught.value.calls == []  # type: ignore[attr-defined]


def test_client_max_concurrency_caps_the_pool() -> None:
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    class Counting(FakeLLMClient):
        def generate(self, **kw: Any) -> Any:
            if kw["kind"] == "section":
                with lock:
                    state["now"] += 1
                    state["peak"] = max(state["peak"], state["now"])
                time.sleep(0.05)
                with lock:
                    state["now"] -= 1
            return super().generate(**kw)

    script = [notes(1, 10), notes(11, 20), notes(21, 25), summary()]
    client = Counting(script, max_pages=10, max_concurrency=1)
    summarise_document(PDF, 25, client, "m", make_settings(max_concurrency=4))
    assert state["peak"] == 1


def with_sections() -> Summary:
    return summary().model_copy(update={"sections": [Section(title="Other", points=["x", "y"])]})


def test_short_doc_sections_are_dropped_and_logged() -> None:
    fake = FakeLLMClient([with_sections()])
    with capture_logs() as logs:
        out = summarise_document(PDF, 5, fake, "m", make_settings(long_doc_pages=20))
    assert out.summary.sections == []
    assert "###" not in out.markdown
    dropped = [e for e in logs if e["event"] == "sections_dropped"]
    assert len(dropped) == 1 and dropped[0]["count"] == 1 and dropped[0]["log_level"] == "warning"


def test_short_doc_without_sections_logs_nothing() -> None:
    fake = FakeLLMClient([summary()])
    with capture_logs() as logs:
        summarise_document(PDF, 5, fake, "m", make_settings(long_doc_pages=20))
    assert not [e for e in logs if e["event"] == "sections_dropped"]


def test_short_doc_split_and_combine_also_drops_sections() -> None:
    fake = FakeLLMClient([notes(1, 2), notes(3, 4), with_sections()], max_pages=2)
    out = summarise_document(
        PDF, 4, fake, "m", make_settings(long_doc_pages=20, section_pages=2, max_concurrency=1)
    )
    assert [c.kind for c in fake.calls][-1] == "combine"
    assert out.summary.sections == []


def test_long_doc_keeps_its_sections() -> None:
    fake = FakeLLMClient([with_sections()])
    with capture_logs() as logs:
        out = summarise_document(PDF, 21, fake, "m", make_settings(long_doc_pages=20))
    assert len(out.summary.sections) == 1
    assert not [e for e in logs if e["event"] == "sections_dropped"]


def test_a_refusal_keeps_what_the_call_used() -> None:
    used = CallMeta(Usage(100, 5, 0), "m", "anthropic", 7, "req_1")
    fake = FakeLLMClient([PermanentLLMError("refusal", call=used)])
    with pytest.raises(PermanentLLMError) as info:
        summarise_document(PDF, 5, fake, "m", make_settings())
    (record,) = info.value.calls
    assert (record.error, record.failed_call) == ("refusal", used)


def test_an_interrupted_split_keeps_the_finished_sections() -> None:
    """Ctrl+C reaches the main thread, which is waiting for the sections."""
    release = threading.Event()

    class Interrupting(FakeLLMClient):
        def generate(self, *, pdf: PdfInput | None = None, **kw: Any) -> Any:
            assert pdf is not None
            if pdf.first_page == 2:
                _thread.interrupt_main()
                release.wait(3)  # this call is still under way when the summary is given up
            return super().generate(pdf=pdf, **kw)

    fake = Interrupting([notes(n, n) for n in (1, 2, 3, 4)], max_pages=1)
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt) as info:
        summarise_document(PDF, 4, fake, "m", make_settings(section_pages=1, max_concurrency=1))
    waited = time.monotonic() - started
    release.set()
    calls = info.value.calls  # type: ignore[attr-defined]
    assert [(c.section_index, c.error) for c in calls] == [(0, None)]
    assert waited < 2.5
    time.sleep(0.2)
    assert len(fake.calls) == 2  # sections 3 and 4 were never sent


# --- a section that fails for good ends the paid calls ---


@pytest.mark.parametrize(
    "error", [PermanentLLMError("refusal"), TransientLLMError("timeout: x"), RuntimeError("bug")]
)
def test_no_section_starts_after_one_has_failed(error: Exception) -> None:
    fake = FakeLLMClient([notes(1, 1), error, notes(3, 3), notes(4, 4)], max_pages=1)
    with pytest.raises(type(error)) as info:
        summarise_document(PDF, 4, fake, "m", make_settings(section_pages=1, max_concurrency=1))
    assert info.value is error
    assert len(fake.calls) == 2


@pytest.mark.parametrize("reason", ["refusal", "too_large"])
def test_a_section_is_not_asked_again_after_another_has_failed(reason: str) -> None:
    """Section 1 gets an unusable answer when section 2 has failed already: no second question.
    The error that ends the summary is section 2's."""
    failed = threading.Event()
    first_asked = threading.Semaphore(0)
    asked: list[int] = []

    class Client(FakeLLMClient):
        def generate(self, *, pdf: PdfInput | None = None, **kw: Any) -> Any:
            assert pdf is not None
            asked.append(pdf.first_page)
            if pdf.first_page == 1:
                first_asked.release()
                assert failed.wait(5)
                time.sleep(0.2)  # until the failure is noted
                raise SchemaError("x", "bad")
            assert first_asked.acquire(timeout=5)
            threading.Timer(0.05, failed.set).start()
            raise PermanentLLMError(reason)

    client = Client([], max_pages=1)
    client.max_concurrency = 2
    with pytest.raises(PermanentLLMError) as info:
        summarise_document(PDF, 2, client, "m", make_settings(section_pages=1, max_concurrency=2))
    assert info.value.reason == reason
    # Too large: every section is tried once more at half the size (here 1 page again).
    assert sorted(asked) == ([1, 2] if reason == "refusal" else [1, 1, 2, 2])
    assert len(info.value.calls) == len(asked)


def test_a_section_waiting_to_report_progress_makes_no_call_after_a_failure() -> None:
    """The lock renewal can take a while; the other section fails meanwhile."""
    failed = threading.Event()

    class Client(FakeLLMClient):
        def generate(self, *, pdf: PdfInput | None = None, **kw: Any) -> Any:
            assert pdf is not None
            pages.append(pdf.first_page)
            threading.Timer(0.05, failed.set).start()
            raise PermanentLLMError("refusal")

    pages: list[int] = []
    turn = threading.Lock()
    seen: list[int] = []

    def progress() -> None:
        with turn:
            seen.append(1)
            second = len(seen) == 2
        if second:
            assert failed.wait(5)
            time.sleep(0.2)

    client = Client([], max_pages=1)
    client.max_concurrency = 2
    settings = make_settings(section_pages=1, max_concurrency=2)
    with pytest.raises(PermanentLLMError):
        summarise_document(PDF, 2, client, "m", settings, progress)
    assert len(pages) == 1
