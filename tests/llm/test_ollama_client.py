import json
from pathlib import Path

import httpx
import ollama
import pytest
from tenacity import wait_none
from tests.fixtures.pdfs import make_text_pdf
from tests.llm.helpers import GOOD, Server

from pdfsum.config import Settings
from pdfsum.llm.base import LLMResult, PdfInput, PermanentLLMError, SchemaError, TransientLLMError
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
        model="bonsai-2:9b",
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
    with pytest.raises(TransientLLMError):
        _generate(_client(server), pdf)
    assert len(server.requests) == 3


def test_ollama_connection_error_is_transient(pdf: Path) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    settings = Settings(_env_file=None)
    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(boom))
    client = OllamaClient(settings, client=sdk)
    client._wait = wait_none()
    with pytest.raises(TransientLLMError):
        _generate(client, pdf)


def test_ollama_timeout_is_transient(pdf: Path) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    settings = Settings(_env_file=None)
    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(slow))
    client = OllamaClient(settings, client=sdk)
    client._wait = wait_none()
    with pytest.raises(TransientLLMError):
        _generate(client, pdf)


def test_ollama_4xx_is_permanent_without_retry(pdf: Path) -> None:
    server = Server(httpx.Response(404, json={"error": "model not found"}))
    with pytest.raises(PermanentLLMError) as info:
        _generate(_client(server), pdf)
    assert info.value.reason == "http_404"
    assert len(server.requests) == 1


def test_ollama_fits_uses_its_own_page_limit(pdf: Path) -> None:
    client = _client(Server(_reply("{}")), ollama_max_pages_per_request=2)
    assert client.fits_single_request(pdf, 2) is True
    assert client.fits_single_request(pdf, 3) is False
