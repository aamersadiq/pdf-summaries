import json
from pathlib import Path

import httpx
import ollama
import pytest
from tenacity import wait_none
from tests.fixtures.pdfs import make_text_pdf
from tests.llm.helpers import GOOD, Server

from pdfsum.config import Settings
from pdfsum.llm.base import (
    LLMResult,
    LLMTimeoutError,
    PdfInput,
    PermanentLLMError,
    ProviderBusy,
    ProviderUnavailable,
    SchemaError,
    Usage,
)
from pdfsum.llm.ollama_client import OllamaClient
from pdfsum.summarise.schema import Summary


def _reply(text: str, **extra: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "m",
            "created_at": "2026-12-24T00:00:00Z",
            "message": {"role": "assistant", "content": text},
            "done": True,
            **extra,
        },
    )


def _client(server: Server, **overrides: object) -> OllamaClient:
    settings = Settings(_env_file=None, **overrides)  # type: ignore[arg-type]
    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(server))
    client = OllamaClient(settings, client=sdk)
    client._wait = wait_none()
    return client


@pytest.fixture
def pdf(tmp_path: Path) -> Path:
    return make_text_pdf(tmp_path / "a.pdf", ["alpha text", "beta text"])


def _generate(client: OllamaClient, pdf: Path, first: int = 1, last: int = 2) -> LLMResult[Summary]:
    return client.generate(
        kind="single",
        prompt="Summarise.",
        schema=Summary,
        model="lfm3-vl:2b-q4_K_M",
        pdf=PdfInput(pdf, first, last),
    )


def test_ollama_sends_images_and_page_text(pdf: Path) -> None:
    server = Server(_reply(json.dumps(GOOD), prompt_eval_count=50, eval_count=7))
    result = _generate(_client(server), pdf)
    body = server.body()
    message = body["messages"][0]  # type: ignore[index]
    assert len(message["images"]) == 2
    assert message["content"].startswith("Summarise.")
    assert "--- page 1 ---\nalpha text" in message["content"]
    assert "--- page 2 ---\nbeta text" in message["content"]
    assert result.usage == (50, 7, 0)
    assert result.provider == "ollama"
    assert result.request_id is None


def test_ollama_labels_pages_of_a_sub_range(pdf: Path) -> None:
    server = Server(_reply(json.dumps(GOOD)))
    result = _generate(_client(server), pdf, 2, 2)
    message = server.body()["messages"][0]  # type: ignore[index]
    assert len(message["images"]) == 1
    assert "--- page 2 ---\nbeta text" in message["content"]
    assert "alpha" not in message["content"]
    assert result.usage == (0, 0, 0)


def test_ollama_uses_format_schema(pdf: Path) -> None:
    server = Server(_reply(json.dumps(GOOD)))
    _generate(_client(server), pdf)
    assert server.body()["format"] == Summary.model_json_schema()


def test_ollama_invalid_json_raises_schema_error(pdf: Path) -> None:
    with pytest.raises(SchemaError) as info:
        _generate(_client(Server(_reply("nope"))), pdf)
    assert info.value.raw == "nope"


def test_ollama_5xx_is_transient_and_retried(pdf: Path) -> None:
    server = Server(httpx.Response(503, json={"error": "busy"}))
    with pytest.raises(ProviderBusy):
        _generate(_client(server), pdf)
    assert len(server.requests) == 3


def test_ollama_connection_error_is_transient(pdf: Path) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    settings = Settings(_env_file=None)
    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(boom))
    client = OllamaClient(settings, client=sdk)
    client._wait = wait_none()
    with pytest.raises(ProviderBusy):
        _generate(client, pdf)


def test_ollama_timeout_is_transient_and_not_retried(pdf: Path) -> None:
    calls: list[int] = []

    def slow(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    settings = Settings(_env_file=None)
    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(slow))
    client = OllamaClient(settings, client=sdk)
    client._wait = wait_none()
    with pytest.raises(LLMTimeoutError, match="^timeout: "):  # the text of its ``llm_calls`` row
        _generate(client, pdf)
    assert len(calls) == 1


def test_ollama_request_options_are_pinned(pdf: Path) -> None:
    server = Server(_reply(json.dumps(GOOD)))
    _generate(_client(server, ollama_num_ctx=20000, llm_max_output_tokens=1234), pdf)
    body = server.body()
    assert body["think"] is False
    assert body["options"] == {"num_ctx": 20000, "num_predict": 1234}


def test_ollama_done_reason_length_is_schema_error(pdf: Path) -> None:
    server = Server(_reply('{"headline": "cut', done_reason="length"))
    with pytest.raises(SchemaError) as info:
        _generate(_client(server), pdf)
    assert info.value.raw == '{"headline": "cut'


@pytest.mark.parametrize(
    ("text", "done_reason"), [("nope", "stop"), ('{"headline": "cut', "length")]
)
def test_ollama_schema_error_says_what_the_call_used(
    pdf: Path, text: str, done_reason: str
) -> None:
    reply = _reply(text, done_reason=done_reason, prompt_eval_count=900, eval_count=40)
    with pytest.raises(SchemaError) as info:
        _generate(_client(Server(reply)), pdf)
    call = info.value.call
    assert call is not None
    assert call.usage == Usage(900, 40, 0)
    assert call.provider == "ollama" and call.latency_ms >= 0


def test_ollama_prompt_overflowing_context_is_too_large(pdf: Path) -> None:
    server = Server(_reply(json.dumps(GOOD), prompt_eval_count=25_001))
    client = _client(server, ollama_num_ctx=32768, llm_max_output_tokens=8000)
    with pytest.raises(PermanentLLMError) as info:
        _generate(client, pdf)
    assert info.value.reason == "too_large"
    call = info.value.call  # the model did answer
    assert call is not None and call.usage.input_tokens == 25_001
    assert call.provider == "ollama"


def test_ollama_prompt_just_inside_context_is_accepted(pdf: Path) -> None:
    server = Server(_reply(json.dumps(GOOD), prompt_eval_count=24_768))
    client = _client(server, ollama_num_ctx=32768, llm_max_output_tokens=8000)
    assert _generate(client, pdf).usage.input_tokens == 24_768


def test_ollama_4xx_is_permanent_without_retry(pdf: Path) -> None:
    server = Server(httpx.Response(400, json={"error": "bad option"}))
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(server), pdf)
    assert info.value.reason == "http_400: bad option"
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [401, 403, 404])
def test_ollama_a_missing_model_means_the_provider_cannot_be_used(pdf: Path, status: int) -> None:
    server = Server(httpx.Response(status, json={"error": "model 'x' not found"}))
    with pytest.raises(ProviderUnavailable) as info:
        _generate(_client(server), pdf)
    assert info.value.reason == f"http_{status}: model 'x' not found"
    assert len(server.requests) == 1


def test_ollama_too_many_requests_is_busy(pdf: Path) -> None:
    server = Server(httpx.Response(429, json={"error": "slow down"}))
    with pytest.raises(ProviderBusy):
        _generate(_client(server), pdf)
    assert len(server.requests) == 3


def test_ollama_a_connect_that_times_out_is_busy(pdf: Path) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route", request=request)

    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(unreachable))
    client = OllamaClient(Settings(_env_file=None), client=sdk)
    client._wait = wait_none()
    with pytest.raises(ProviderBusy):
        _generate(client, pdf)


def test_ollama_a_nul_character_in_the_answer_is_dropped(pdf: Path) -> None:
    server = Server(_reply(json.dumps({**GOOD, "headline": "XYZ\x00 raises"})))
    assert _generate(_client(server), pdf).parsed.headline == "XYZ raises"


def test_ollama_fits_uses_its_own_page_limit(pdf: Path) -> None:
    client = _client(Server(_reply("{}")), ollama_max_pages_per_request=2)
    assert client.fits_single_request(pdf, 2) is True
    assert client.fits_single_request(pdf, 3) is False
