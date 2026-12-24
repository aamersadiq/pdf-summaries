from pathlib import Path

import pytest
from pydantic import BaseModel

from pdfsum.llm.base import (
    LLMClient,
    LLMResult,
    PdfInput,
    PermanentLLMError,
    SchemaError,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.fake import FakeLLMClient


class Out(BaseModel):
    text: str


def test_fake_returns_script_in_order_and_records_calls() -> None:
    fake = FakeLLMClient([Out(text="a"), Out(text="b")])
    pdf = PdfInput(Path("x.pdf"), 1, 3)
    first = fake.generate(kind="single", prompt="p1", schema=Out, model="m", pdf=pdf)
    second = fake.generate(kind="judge", prompt="p2", schema=Out, model="m2")
    assert (first.parsed.text, second.parsed.text) == ("a", "b")
    assert first.provider == "fake" and first.model == "m"
    assert [c.kind for c in fake.calls] == ["single", "judge"]
    assert fake.calls[0].pdf == pdf and fake.calls[1].pdf is None
    assert fake.calls[0].prompt == "p1" and fake.calls[1].model == "m2"


def test_fake_raises_scripted_exceptions() -> None:
    fake = FakeLLMClient([TransientLLMError("t"), Out(text="ok")])
    with pytest.raises(TransientLLMError):
        fake.generate(kind="single", prompt="p", schema=Out, model="m")
    assert fake.generate(kind="single", prompt="p", schema=Out, model="m").parsed.text == "ok"
    assert len(fake.calls) == 2


def test_fake_script_exhausted_is_an_error() -> None:
    with pytest.raises(AssertionError, match="script"):
        FakeLLMClient([]).generate(kind="single", prompt="p", schema=Out, model="m")


def test_fake_fits_single_request_uses_max_pages() -> None:
    fake = FakeLLMClient([], max_pages=10)
    assert fake.fits_single_request(Path("x.pdf"), 10)
    assert not fake.fits_single_request(Path("x.pdf"), 11)


def test_fake_satisfies_the_protocol() -> None:
    client: LLMClient = FakeLLMClient([])
    assert client.provider == "fake"


def test_permanent_error_carries_a_reason() -> None:
    err = PermanentLLMError("too_large")
    assert err.reason == "too_large" and str(err) == "too_large"


def test_schema_error_keeps_raw_and_error() -> None:
    err = SchemaError("{bad", "not json")
    assert err.raw == "{bad" and err.error == "not json"


def test_fake_returns_a_ready_llm_result_as_is() -> None:
    ready = LLMResult(
        parsed=Out(text="r"),
        raw="{}",
        usage=Usage(10, 5, 2),
        latency_ms=123,
        model="m",
        provider="fake",
    )
    fake = FakeLLMClient([ready])
    got = fake.generate(kind="judge", prompt="p", schema=Out, model="m")
    assert got is ready
    assert [c.kind for c in fake.calls] == ["judge"]
