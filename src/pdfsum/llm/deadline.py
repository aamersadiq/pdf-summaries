"""A total time limit for one model call (``LLM_TIMEOUT_SECONDS``, ruling R44), and a way to
cut calls from outside when the worker has to stop (``Cutoff``, ruling R112).

An httpx timeout limits each connect, read and write, not the whole call, so a server
that sends a byte now and then is never timed out. ``CallDeadline`` adds the total limit:

- While a call runs, each HTTP request it makes carries httpcore's ``trace`` extension
  (added by the request hook ``attach``), which reports every connection the request opens.
- A timer thread fires at the limit and shuts those sockets down. ``shutdown`` (unlike
  ``close``) wakes a read that is blocked in another thread, on Linux and on Windows, and
  the server sees the connection end, so it stops the work (Ollama stops generating).
- The error the HTTP stack then raises becomes ``LLMTimeoutError``. The timer thread is
  cancelled and joined before the call returns, so nothing outlives the call.
- If the limit passes during a try that opened no socket the trace saw, nothing can be cut:
  that is logged as ``llm_deadline_unenforced``. A try that ends more than
  ``CONNECT_TIMEOUT_SECONDS`` after the limit is logged as ``llm_deadline_overrun``.

``Cutoff`` ends calls through the same sockets: every ``CallDeadline`` entered inside
``cutoff.active()`` is cut by ``cutoff.cut()``. The error is then ``CallStopped``, a retry wait
ends at once, and no further try or call starts.

The adapters' HTTP clients must use ``attach`` as a request hook, turn keep-alive off (so
every request opens a connection the trace reports) and use ``CONNECT_TIMEOUT_SECONDS``
(a connect in progress cannot be cut, so it is kept short). The pieces are public APIs of
httpx and httpcore, and of their forks httpx2 and httpcore2 that the ``anthropic`` SDK uses.
"""

import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Protocol, Self

import structlog

from pdfsum.limits import CONNECT_TIMEOUT_SECONDS
from pdfsum.llm.base import CallStopped, LLMTimeoutError

__all__ = ["CONNECT_TIMEOUT_SECONDS", "CallDeadline", "Cutoff", "attach"]
# CONNECT_TIMEOUT_SECONDS is the most one connect may take. A call ends within its limit
# plus that, plus the DNS lookup, which cannot be cut.

log = structlog.get_logger(__name__)

_TRACED_EVENTS = ("connect_tcp.complete", "start_tls.complete")

_active: ContextVar["CallDeadline | None"] = ContextVar("llm_call_deadline", default=None)
_cutoff: ContextVar["Cutoff | None"] = ContextVar("llm_call_cutoff", default=None)


class _Request(Protocol):
    @property
    def extensions(self) -> MutableMapping[str, Any]: ...


class Cutoff:
    """Ends the model calls made inside ``active()``: those under way, and any later one.

    It reaches other threads too, if they run in a copy of the context (the sections do).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: set[CallDeadline] = set()
        self._cut = False

    @property
    def is_cut(self) -> bool:
        return self._cut

    @contextmanager
    def active(self) -> Iterator[None]:
        token = _cutoff.set(self)
        try:
            yield
        finally:
            _cutoff.reset(token)

    def cut(self) -> None:
        with self._lock:
            self._cut = True
            calls = list(self._calls)
        for call in calls:
            call.stop()

    def _add(self, call: "CallDeadline") -> None:
        with self._lock:
            self._calls.add(call)
            cut = self._cut
        if cut:
            call.stop()

    def _remove(self, call: "CallDeadline") -> None:
        with self._lock:
            self._calls.discard(call)


class CallDeadline:
    """``with CallDeadline(seconds) as deadline: deadline.run(call)``.

    One deadline covers every try of one model call, so retries share the limit.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._ends = 0.0
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._expired = False
        self._stopped = threading.Event()
        self._cutoff: Cutoff | None = None
        self._in_try = False
        self._tries = 0
        self._last_error = ""
        self._timer: threading.Timer | None = None
        self._token: Any = None

    @property
    def expired(self) -> bool:
        return self._expired

    def remaining(self) -> float:
        return max(0.0, self._ends - time.monotonic())

    def __enter__(self) -> Self:
        self._ends = time.monotonic() + self.seconds
        self._timer = threading.Timer(self.seconds, self._expire)
        self._timer.name = "llm-deadline"
        self._timer.daemon = True
        self._timer.start()
        self._token = _active.set(self)
        self._cutoff = _cutoff.get()
        if self._cutoff is not None:
            self._cutoff._add(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _active.reset(self._token)
        if self._cutoff is not None:
            self._cutoff._remove(self)
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()

    def run[R](self, call: Callable[[], R]) -> R:
        """Run one try. Any error raised once the limit has passed becomes ``LLMTimeoutError``,
        and any raised after a stop ``CallStopped``. An answer that did arrive is returned."""
        with self._lock:
            if self._stopped.is_set():
                raise self._not_started()
            if self._expired or self.remaining() <= 0:
                raise LLMTimeoutError(f"timeout: the {self.seconds:g} s limit for this call passed")
            self._sockets.clear()  # those of an earlier try are closed already
            self._in_try = True
            self._tries += 1
        try:
            return call()
        except Exception as exc:
            if self._stopped.is_set():
                earlier = (
                    f" (try {self._tries}, the last error: {self._last_error})"
                    if self._tries > 1
                    else ""
                )
                raise CallStopped(
                    f"stopped: the worker had to stop and cut this call{earlier}", tried=True
                ) from exc
            self._last_error = str(exc) or type(exc).__name__
            if self._expired:
                raise LLMTimeoutError(
                    f"timeout: the call ran past its {self.seconds:g} s limit"
                ) from exc
            raise
        finally:
            with self._lock:
                self._in_try = False
            over = time.monotonic() - self._ends
            if over > CONNECT_TIMEOUT_SECONDS:
                log.error(
                    "llm_deadline_overrun",
                    limit_seconds=self.seconds,
                    overrun_seconds=round(over, 3),
                )

    def sleep(self, seconds: float) -> None:
        """A retry backoff that never sleeps past the limit or a stop (for tenacity's
        ``sleep``)."""
        self._stopped.wait(min(seconds, self.remaining()))

    def stop(self) -> None:
        """End the call now: hang up, and start no other try. For another thread (``Cutoff``)."""
        with self._lock:
            self._stopped.set()
            for sock in self._sockets:
                _shutdown(sock)

    # -- internals ------------------------------------------------------------------

    def _not_started(self) -> CallStopped:
        if self._tries == 0:
            return CallStopped(
                "stopped: the worker had to stop before this call was made", tried=False
            )
        return CallStopped(
            f"stopped: the worker had to stop before another try (tries made: {self._tries}, "
            f"the last error: {self._last_error})",
            tried=True,
        )

    def _expire(self) -> None:
        with self._lock:
            self._expired = True
            for sock in self._sockets:
                _shutdown(sock)
            unenforced = self._in_try and not self._sockets
        if unenforced:
            # The try opened no connection the trace saw (for example an injected client
            # without the hook), so nothing was cut: the call runs on past its limit.
            log.error("llm_deadline_unenforced", limit_seconds=self.seconds)

    def _trace(self, event: str, info: Mapping[str, Any]) -> None:
        if not event.endswith(_TRACED_EVENTS):
            return
        stream = info.get("return_value")
        sock = None if stream is None else stream.get_extra_info("socket")
        if not isinstance(sock, socket.socket):
            return
        with self._lock:
            self._sockets.append(sock)
            if self._expired or self._stopped.is_set():
                _shutdown(sock)


def attach(request: _Request) -> None:
    """httpx request hook: lets the active ``CallDeadline`` (if any) see this request's sockets."""
    deadline = _active.get()
    if deadline is not None:
        request.extensions["trace"] = deadline._trace


def _shutdown(sock: socket.socket) -> None:
    try:
        # The plain socket method, also for a TLS socket: it acts on the connection itself.
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass  # already closed
