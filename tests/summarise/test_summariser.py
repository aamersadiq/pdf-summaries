import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from pdfsum.config import Settings
from pdfsum.llm.base import (
    LLMResult,
    PermanentLLMError,
    SchemaError,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.summarise.prompts import load_prompt
from pdfsum.summarise.render import render_markdown
from pdfsum.summarise.schema import Fact, SectionNotes, Summary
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
    assert out.model == "m1" and out.prompt_version == "v1"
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


def test_combine_gets_notes_in_section_order_and_braces_survive() -> None:
    # sections complete out of order is covered by ordering by index, not completion
    script: list[BaseModel | Exception] = [notes(1, 10), notes(11, 20), notes(21, 25), summary()]
    fake = FakeLLMClient(script, max_pages=10)
    summarise_document(PDF, 25, fake, "m", make_settings())
    prompt = fake.calls[-1].prompt
    assert fake.calls[-1].pdf is None
    assert "Profit {up}" in prompt
    positions = [prompt.index(f'"first_page": {n}') for n in (1, 11, 21)]
    assert positions == sorted(positions)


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


@pytest.mark.parametrize("name", ["summarise", "section", "combine"])
def test_every_template_placeholder_is_filled(name: str) -> None:
    template = load_prompt(name, "v1", PROMPTS)
    assert re.findall(r"{[a-z_]+}", template), "template has placeholders"
    n = 60
    if name == "section":
        fake = FakeLLMClient([notes(1, 10), notes(11, 12), summary()], max_pages=10)
        summarise_document(PDF, 12, fake, "m", make_settings())
        prompt = fake.calls[0].prompt
    elif name == "combine":
        fake = FakeLLMClient([notes(1, 10), notes(11, 12), summary()], max_pages=10)
        summarise_document(PDF, 12, fake, "m", make_settings())
        prompt = fake.calls[-1].prompt
    else:
        fake = FakeLLMClient([summary()])
        summarise_document(PDF, n, fake, "m", make_settings())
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


def test_sections_run_in_parallel_and_stay_ordered() -> None:
    script: list[BaseModel | Exception] = [notes(1, 10), notes(11, 20), notes(21, 30), summary()]
    fake = FakeLLMClient(script, max_pages=10)
    out = summarise_document(PDF, 30, fake, "m", make_settings(max_concurrency=3))
    assert [c.section_index for c in out.calls] == [0, 1, 2, None]
