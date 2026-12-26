import threading
import time

import httpx
import pytest
from structlog.testing import capture_logs

from pdfsum.llm import deadline as deadline_module
from pdfsum.llm.base import CallStopped, LLMTimeoutError
from pdfsum.llm.deadline import CallDeadline, Cutoff, attach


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


def test_no_try_starts_once_the_time_is_up_even_before_the_timer_fires() -> None:
    called = False

    def call() -> None:
        nonlocal called
        called = True

    deadline = CallDeadline(0.05)
    deadline._expire = lambda: None  # type: ignore[method-assign]  # a timer that is late
    with deadline:
        time.sleep(0.1)
        assert not deadline.expired
        with pytest.raises(LLMTimeoutError):
            deadline.run(call)
    assert not called


def test_a_limit_that_cuts_no_socket_is_logged() -> None:
    def no_socket() -> int:
        time.sleep(0.2)
        return 7

    with capture_logs() as logs, CallDeadline(0.05) as deadline:
        assert deadline.run(no_socket) == 7
    unenforced = [e for e in logs if e["event"] == "llm_deadline_unenforced"]
    assert len(unenforced) == 1
    assert unenforced[0]["log_level"] == "error"
    assert unenforced[0]["limit_seconds"] == 0.05


def test_the_timer_firing_between_tries_is_not_logged() -> None:
    with capture_logs() as logs, CallDeadline(0.05) as deadline:
        deadline.run(lambda: None)
        _wait_until_expired(deadline)
    assert not [e for e in logs if e["event"].startswith("llm_deadline")]


def test_a_try_that_ends_long_after_the_limit_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deadline_module, "CONNECT_TIMEOUT_SECONDS", 0.05)
    with capture_logs() as logs, CallDeadline(0.05) as deadline:
        deadline.run(lambda: time.sleep(0.3))
    overrun = [e for e in logs if e["event"] == "llm_deadline_overrun"]
    assert len(overrun) == 1
    assert overrun[0]["log_level"] == "error"
    assert overrun[0]["limit_seconds"] == 0.05
    assert overrun[0]["overrun_seconds"] > 0.1


def test_a_try_that_ends_inside_the_grace_is_not_an_overrun() -> None:
    with capture_logs() as logs, CallDeadline(0.05) as deadline:
        deadline.run(lambda: time.sleep(0.15))
    assert not [e for e in logs if e["event"] == "llm_deadline_overrun"]


# --- a stop from outside ---


def test_a_cutoff_ends_a_retry_wait_and_starts_no_other_try() -> None:
    cutoff = Cutoff()
    called = False

    def call() -> None:
        nonlocal called
        called = True

    with cutoff.active(), CallDeadline(60) as deadline:
        timer = threading.Timer(0.1, cutoff.cut)
        timer.start()
        started = time.monotonic()
        deadline.sleep(30)
        assert time.monotonic() - started < 2
        with pytest.raises(CallStopped) as info:
            deadline.run(call)
        timer.join()
    assert not called
    assert info.value.tried is False and "before this call was made" in str(info.value)


def test_a_stop_between_two_tries_says_how_the_last_one_ended() -> None:
    cutoff = Cutoff()

    def busy() -> None:
        raise ConnectionError("http 500: busy")

    with cutoff.active(), CallDeadline(60) as deadline:
        with pytest.raises(ConnectionError):
            deadline.run(busy)
        cutoff.cut()
        with pytest.raises(CallStopped) as info:
            deadline.run(lambda: pytest.fail("called"))
    assert info.value.tried is True
    assert str(info.value) == (
        "stopped: the worker had to stop before another try (tries made: 1, the last error: "
        "http 500: busy)"
    )


def test_a_cut_in_a_later_try_names_the_error_before_it() -> None:
    cutoff = Cutoff()

    def busy() -> None:
        raise ConnectionError("http 500: busy")

    def cut_off() -> None:
        cutoff.cut()
        raise ConnectionError("reset by the cut")

    with cutoff.active(), CallDeadline(60) as deadline:
        with pytest.raises(ConnectionError):
            deadline.run(busy)
        with pytest.raises(CallStopped) as info:
            deadline.run(cut_off)
    assert str(info.value) == (
        "stopped: the worker had to stop and cut this call (try 2, the last error: http 500: busy)"
    )


def test_a_call_made_after_the_cut_never_starts() -> None:
    cutoff = Cutoff()
    cutoff.cut()
    with cutoff.active(), CallDeadline(60) as deadline, pytest.raises(CallStopped):
        deadline.run(lambda: pytest.fail("called"))


def test_an_error_after_the_cut_becomes_a_stop_and_an_answer_is_kept() -> None:
    def cut_off() -> None:
        cutoff.cut()
        raise ConnectionError("reset by the cut")

    def answered() -> int:
        cutoff.cut()
        return 7

    for call in (cut_off, answered):
        cutoff = Cutoff()
        with cutoff.active(), CallDeadline(60) as deadline:
            if call is answered:
                assert deadline.run(call) == 7
            else:
                with pytest.raises(CallStopped) as info:
                    deadline.run(call)
                assert isinstance(info.value.__cause__, ConnectionError)
                assert info.value.tried is True
                assert str(info.value) == "stopped: the worker had to stop and cut this call"


def test_a_cutoff_only_reaches_calls_made_inside_it() -> None:
    cutoff = Cutoff()
    with cutoff.active():
        pass
    cutoff.cut()
    with CallDeadline(60) as deadline:
        assert deadline.run(lambda: 1) == 1
