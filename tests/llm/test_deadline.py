import threading
import time

import httpx
import pytest

from pdfsum.llm.base import LLMTimeoutError
from pdfsum.llm.deadline import CallDeadline, attach


def _wait_until_expired(deadline: CallDeadline) -> None:
    ends = time.monotonic() + 2
    while not deadline.expired and time.monotonic() < ends:
        time.sleep(0.01)
    assert deadline.expired


def test_a_try_inside_the_limit_returns_and_keeps_its_own_errors() -> None:
    def bad() -> None:
        raise ValueError("bad")

    with CallDeadline(5) as deadline:
        assert deadline.run(lambda: 42) == 42
        with pytest.raises(ValueError):
            deadline.run(bad)


def test_an_error_after_the_limit_becomes_a_timeout() -> None:
    def slow() -> None:
        time.sleep(0.2)
        raise ConnectionError("reset by the deadline")

    with CallDeadline(0.05) as deadline, pytest.raises(LLMTimeoutError) as info:
        deadline.run(slow)
    assert isinstance(info.value.__cause__, ConnectionError)


def test_no_try_starts_after_the_limit() -> None:
    called = False

    def call() -> None:
        nonlocal called
        called = True

    with CallDeadline(0.01) as deadline:
        _wait_until_expired(deadline)
        with pytest.raises(LLMTimeoutError):
            deadline.run(call)
    assert not called


def test_a_retry_backoff_never_sleeps_past_the_limit() -> None:
    with CallDeadline(0.1) as deadline:
        started = time.monotonic()
        deadline.sleep(30)
        assert time.monotonic() - started < 1


def test_the_timer_thread_ends_with_the_call() -> None:
    with CallDeadline(60):
        assert any(t.name == "llm-deadline" for t in threading.enumerate())
    assert not any(t.name == "llm-deadline" for t in threading.enumerate())


def test_the_request_hook_only_tags_requests_made_inside_a_call() -> None:
    outside = httpx.Request("POST", "http://x/")
    attach(outside)
    assert "trace" not in outside.extensions

    inside = httpx.Request("POST", "http://x/")
    with CallDeadline(5):
        attach(inside)
    assert callable(inside.extensions["trace"])
