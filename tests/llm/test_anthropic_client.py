import base64
import json
from pathlib import Path

import anthropic
import httpx2
import pytest
from tenacity import wait_none
from tests.fixtures.pdfs import make_text_pdf
from tests.llm.helpers import GOOD, Server

from pdfsum.config import Settings
from pdfsum.llm.anthropic_client import AnthropicClient
from pdfsum.llm.base import (
    LLMResult,
    LLMTimeoutError,
    PdfInput,
    PermanentLLMError,
    SchemaError,
    TransientLLMError,
    Usage,
)
from pdfsum.summarise.schema import Summary


def _message(text: str, stop_reason: str = "end_turn") -> dict[str, object]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": None},
    }


def _client(server: Server, **overrides: object) -> AnthropicClient:
    settings = Settings(_env_file=None, anthropic_api_key="k", **overrides)  # type: ignore[arg-type]
    sdk = anthropic.Anthropic(
        api_key="k",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(server)),
    )
    client = AnthropicClient(settings, sdk_client=sdk)
    client._wait = wait_none()
    return client


def _ok(text: str = json.dumps(GOOD), stop: str = "end_turn") -> httpx2.Response:
    return httpx2.Response(200, json=_message(text, stop), headers={"request-id": "req_abc"})


def _err(status: int, message: str = "boom") -> httpx2.Response:
    return httpx2.Response(
        status, json={"type": "error", "error": {"type": "api_error", "message": message}}
    )


@pytest.fixture
def pdf(tmp_path: Path) -> Path:
    return make_text_pdf(tmp_path / "a.pdf", ["page one", "page two"])


def _generate(client: AnthropicClient, pdf: Path | None = None) -> LLMResult[Summary]:
    return client.generate(
        kind="single",
        prompt="Summarise.",
        schema=Summary,
        model="claude-sonnet-5-5",
        pdf=PdfInput(pdf, 1, 2) if pdf else None,
    )


def test_anthropic_puts_document_before_text(pdf: Path) -> None:
    server = Server(_ok())
    result = _generate(_client(server), pdf)
    body = server.body()
    content = body["messages"][0]["content"]  # type: ignore[index]
    assert [b["type"] for b in content] == ["document", "text"]
    assert content[0]["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(content[0]["source"]["data"]).startswith(b"%PDF")
    assert content[1]["text"] == "Summarise."
    assert body["output_config"]["format"]["type"] == "json_schema"  # type: ignore[index]
    assert body["max_tokens"] == 8000
    assert result.parsed.headline == "XYZ raises $25m"
    assert result.usage == (120, 30, 0)
    assert result.provider == "anthropic"
    assert result.request_id == "req_abc"


def test_anthropic_lowercases_enum_from_model(pdf: Path) -> None:
    text = json.dumps({**GOOD, "announcement_type": "Capital_raising"})
    result = _generate(_client(Server(_ok(text))), pdf)
    assert result.parsed.announcement_type == "capital_raising"


def test_anthropic_maps_529_to_transient_after_three_tries(pdf: Path) -> None:
    server = Server(_err(529, "overloaded"))
    with pytest.raises(TransientLLMError):
        _generate(_client(server), pdf)
    assert len(server.requests) == 3


def test_anthropic_retries_then_succeeds(pdf: Path) -> None:
    server = Server(_err(429), _err(500), _ok())
    result = _generate(_client(server), pdf)
    assert len(server.requests) == 3
    assert result.parsed.announcement_type == "capital_raising"


def test_anthropic_connection_error_is_transient(pdf: Path) -> None:
    def boom(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("down", request=request)

    settings = Settings(_env_file=None, anthropic_api_key="k")
    sdk = anthropic.Anthropic(
        api_key="k", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(boom))
    )
    client = AnthropicClient(settings, sdk_client=sdk)
    client._wait = wait_none()
    with pytest.raises(TransientLLMError):
        _generate(client, pdf)


@pytest.mark.parametrize("status", [413])
def test_anthropic_request_too_large_is_permanent(pdf: Path, status: int) -> None:
    server = Server(_err(status, "request_too_large"))
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(server), pdf)
    assert info.value.reason == "too_large"
    assert len(server.requests) == 1


def test_anthropic_400_size_message_is_too_large(pdf: Path) -> None:
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(Server(_err(400, "prompt is too long: 1200000 tokens"))), pdf)
    assert info.value.reason == "too_large"


def test_anthropic_other_4xx_is_permanent_without_retry(pdf: Path) -> None:
    server = Server(_err(401, "bad key"))
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(server), pdf)
    assert info.value.reason == "http_401"
    assert len(server.requests) == 1


def test_anthropic_invalid_json_raises_schema_error(pdf: Path) -> None:
    with pytest.raises(SchemaError) as info:
        _generate(_client(Server(_ok("this is not json"))), pdf)
    assert info.value.raw == "this is not json"


def test_anthropic_wrong_shape_raises_schema_error(pdf: Path) -> None:
    with pytest.raises(SchemaError):
        _generate(_client(Server(_ok(json.dumps({"headline": "x"})))), pdf)


def test_anthropic_refusal_is_permanent(pdf: Path) -> None:
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(Server(_ok("", "refusal"))), pdf)
    assert info.value.reason == "refusal"


def test_anthropic_max_tokens_is_schema_error(pdf: Path) -> None:
    with pytest.raises(SchemaError) as info:
        _generate(_client(Server(_ok('{"headline": "cut', "max_tokens"))), pdf)
    assert info.value.raw == '{"headline": "cut'


@pytest.mark.parametrize(
    ("text", "stop"),
    [("this is not json", "end_turn"), ('{"headline": "cut', "max_tokens")],
)
def test_anthropic_schema_error_says_what_the_call_used(pdf: Path, text: str, stop: str) -> None:
    with pytest.raises(SchemaError) as info:
        _generate(_client(Server(_ok(text, stop))), pdf)
    call = info.value.call
    assert call is not None
    assert call.usage == Usage(120, 30, 0)
    assert (call.model, call.provider) == ("claude-sonnet-5-5", "anthropic")
    assert call.request_id == "req_abc"
    assert call.latency_ms >= 0


def test_fits_false_over_page_limit_without_calling_api(pdf: Path) -> None:
    server = Server(httpx2.Response(200, json={"input_tokens": 10}))
    client = _client(server, max_pages_per_request=1)
    assert client.fits_single_request(pdf, 2) is False
    assert server.requests == []


@pytest.mark.parametrize(("tokens", "expected"), [(799_999, True), (800_000, False)])
def test_fits_uses_token_count_and_context_headroom(pdf: Path, tokens: int, expected: bool) -> None:
    server = Server(httpx2.Response(200, json={"input_tokens": tokens}))
    client = _client(server, summary_context_tokens=1_000_000)
    assert client.fits_single_request(pdf, 2) is expected
    assert str(server.requests[0].url).endswith("/messages/count_tokens")


def test_anthropic_timeout_is_transient_and_not_retried(pdf: Path) -> None:
    calls: list[int] = []

    def slow(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        raise httpx2.ReadTimeout("slow", request=request)

    settings = Settings(_env_file=None, anthropic_api_key="k")
    sdk = anthropic.Anthropic(
        api_key="k", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(slow))
    )
    client = AnthropicClient(settings, sdk_client=sdk)
    client._wait = wait_none()
    with pytest.raises(LLMTimeoutError, match="^timeout: "):  # the text of its ``llm_calls`` row
        _generate(client, pdf)
    assert len(calls) == 1


def test_anthropic_refusal_says_what_the_call_used(pdf: Path) -> None:
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(Server(_ok("", "refusal"))), pdf)
    call = info.value.call
    assert call is not None and call.usage == Usage(120, 30, 0)
    assert (call.model, call.provider, call.request_id) == (
        "claude-sonnet-5-5",
        "anthropic",
        "req_abc",
    )


def test_anthropic_error_without_an_answer_used_nothing(pdf: Path) -> None:
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(Server(_err(401))), pdf)
    assert info.value.call is None


def test_anthropic_answer_cut_by_the_context_window_says_what_the_call_used(pdf: Path) -> None:
    cut = _ok('{"headline": "XYZ', "model_context_window_exceeded")
    with pytest.raises(SchemaError) as info:
        _generate(_client(Server(cut)), pdf)
    assert info.value.call is not None and info.value.call.usage == Usage(120, 30, 0)
