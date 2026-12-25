"""Stopping a paid command without losing the record of what it has paid for.

``docker compose stop`` and ``down`` send SIGTERM and kill the process 10 seconds later. The
commands treat it like Ctrl+C: ``KeyboardInterrupt`` in the main thread.
"""

import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any


@contextmanager
def _handlers(handler: Callable[[int, FrameType | None], Any], *signals: int) -> Iterator[None]:
    before = {number: signal.signal(number, handler) for number in signals}
    try:
        yield
    finally:
        for number, old in before.items():
            signal.signal(number, signal.SIG_DFL if old is None else old)


@contextmanager
def sigterm_like_ctrl_c() -> Iterator[None]:
    """SIGTERM during the block raises ``KeyboardInterrupt``. Main thread only."""

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    with _handlers(interrupt, signal.SIGTERM):
        yield


@contextmanager
def finish_first() -> Iterator[None]:
    """Hold Ctrl+C and SIGTERM back until the block is done, then raise ``KeyboardInterrupt``.

    For a short write that must not be cut off half-way.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # signals only ever interrupt the main thread
        return
    held: list[int] = []
    with _handlers(lambda signum, _frame: held.append(signum), signal.SIGINT, signal.SIGTERM):
        yield
    if held:
        raise KeyboardInterrupt
