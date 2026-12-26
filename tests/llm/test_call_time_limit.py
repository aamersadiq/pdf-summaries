"""LLM_TIMEOUT_SECONDS is a total limit per model call, in both adapters (Task 3.5, R44).

These tests use a real local HTTP server (``slow_server.py``), never a real model.
"""

import datetime as dt
import ipaddress
import json
import ssl
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import ollama
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from structlog.testing import capture_logs
from tests.llm.helpers import GOOD
from tests.llm.slow_server import Mode, SlowServer, slow_server

from pdfsum.config import Settings
from pdfsum.llm.anthropic_client import AnthropicClient
from pdfsum.llm.base import CallStopped, LLMResult, LLMTimeoutError
from pdfsum.llm.deadline import Cutoff
from pdfsum.llm.ollama_client import OllamaClient
from pdfsum.summarise.schema import Summary

LIMIT = 1.0
GRACE = 5.0  # the most a call may run past the limit

OLLAMA_REPLY: dict[str, object] = {
    "model": "m",
    "created_at": "2026-12-24T00:00:00Z",
    "message": {"role": "assistant", "content": json.dumps(GOOD)},
    "done": True,
    "prompt_eval_count": 50,
    "eval_count": 7,
}

CLAUDE_REPLY: dict[str, object] = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5-5",
    "content": [{"type": "text", "text": json.dumps(GOOD)}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": None},
}

Call = Callable[[SlowServer], LLMResult[Summary]]


def _ollama(server: SlowServer) -> LLMResult[Summary]:
    settings = Settings(_env_file=None, ollama_base_url=server.url, llm_timeout_seconds=LIMIT)
    return OllamaClient(settings).generate(
        kind="single", prompt="Summarise.", schema=Summary, model="m"
    )


def _claude(server: SlowServer) -> LLMResult[Summary]:
    settings = Settings(_env_file=None, anthropic_api_key="k", llm_timeout_seconds=LIMIT)
    return AnthropicClient(settings).generate(
        kind="single", prompt="Summarise.", schema=Summary, model="claude-sonnet-5-5"
    )


ADAPTERS = [
    pytest.param(_ollama, OLLAMA_REPLY, id="ollama"),
    pytest.param(_claude, CLAUDE_REPLY, id="anthropic"),
]


@pytest.fixture(autouse=True)
def _claude_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only the Claude test server reads this; it points the real SDK client at it.
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")


def _deadline_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("llm-deadline")]


@pytest.mark.parametrize("mode", ["trickle", "hold"])
@pytest.mark.parametrize(("call", "reply"), ADAPTERS)
def test_a_call_longer_than_the_limit_times_out_and_hangs_up(
    call: Call, reply: dict[str, object], mode: Mode, monkeypatch: pytest.MonkeyPatch
) -> None:
    with slow_server(reply, mode=mode, trickle_seconds=LIMIT + GRACE + 2) as server:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
        started = time.monotonic()
        with capture_logs() as logs, pytest.raises(LLMTimeoutError):
            call(server)
        elapsed = time.monotonic() - started

        assert elapsed < LIMIT + GRACE
        assert server.client_closed.wait(timeout=2), "the server never saw the client hang up"
        assert not server.answered.is_set()
        assert server.requests == 1  # a timeout is not retried (R29)
        assert not [e for e in logs if e["event"].startswith("llm_deadline")]
        assert _deadline_threads() == []


@pytest.mark.parametrize(("call", "reply"), ADAPTERS)
def test_a_stop_hangs_up_at_once_and_is_not_retried(
    call: Call, reply: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    with slow_server(reply, mode="hold", trickle_seconds=LIMIT + GRACE + 2) as server:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
        cutoff = Cutoff()
        timer = threading.Timer(0.3, cutoff.cut)
        timer.start()
        started = time.monotonic()
        with cutoff.active(), pytest.raises(CallStopped):
            call(server)
        assert time.monotonic() - started < LIMIT
        assert server.client_closed.wait(timeout=2)
        assert server.requests == 1 and _deadline_threads() == []


@pytest.mark.parametrize(("call", "reply"), ADAPTERS)
def test_a_call_inside_the_limit_still_succeeds(
    call: Call, reply: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = {"request-id": "req_abc"}
    with slow_server(reply, mode="ok", headers=headers) as server:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
        result = call(server)

    assert result.parsed.headline == GOOD["headline"]
    assert result.latency_ms < LIMIT * 1000
    if result.provider == "anthropic":
        assert result.usage == (120, 30, 0)
        assert result.request_id == "req_abc"
    else:
        assert result.usage == (50, 7, 0)
        assert result.request_id is None
    assert _deadline_threads() == []


@pytest.mark.parametrize(("call", "reply"), ADAPTERS)
def test_a_slow_answer_that_ends_inside_the_limit_succeeds(
    call: Call, reply: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    with slow_server(reply, mode="trickle", trickle_seconds=0.3, interval=0.1) as server:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
        result = call(server)

    assert result.parsed.headline == GOOD["headline"]
    assert not server.client_closed.is_set()


@pytest.fixture(scope="module")
def tls_cert(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1: (cert file, key file)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    folder = tmp_path_factory.mktemp("tls")
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_file, key_file


def test_a_claude_call_over_https_also_times_out_and_hangs_up(
    tls_cert: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Claude API is HTTPS: the socket to shut down is the one TLS wraps.
    cert_file, key_file = tls_cert
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_file, key_file)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
    with slow_server(
        CLAUDE_REPLY, mode="trickle", trickle_seconds=LIMIT + GRACE + 2, tls=tls
    ) as server:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
        started = time.monotonic()
        with pytest.raises(LLMTimeoutError):
            _claude(server)
        elapsed = time.monotonic() - started

        assert elapsed < LIMIT + GRACE
        assert server.client_closed.wait(timeout=2), "the server never saw the client hang up"
        assert not server.answered.is_set()
    assert _deadline_threads() == []


def test_a_limit_that_finds_no_socket_to_cut_is_logged() -> None:
    # A transport that never opens a socket (here a mock that sleeps) cannot be cut:
    # the call runs on, but the miss is logged so it cannot go unnoticed.
    def slow(request: httpx.Request) -> httpx.Response:
        time.sleep(0.3)
        return httpx.Response(200, json=OLLAMA_REPLY)

    settings = Settings(_env_file=None, llm_timeout_seconds=0.1)
    sdk = ollama.Client(host="http://ollama:11434", transport=httpx.MockTransport(slow))
    with capture_logs() as logs:
        OllamaClient(settings, client=sdk).generate(
            kind="single", prompt="Summarise.", schema=Summary, model="m"
        )
    unenforced = [e for e in logs if e["event"] == "llm_deadline_unenforced"]
    assert len(unenforced) == 1
    assert unenforced[0]["limit_seconds"] == 0.1
