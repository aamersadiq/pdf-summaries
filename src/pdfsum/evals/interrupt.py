"""Stopping a paid command without losing the record of what it has paid for.

The commands run in a one-off container (``docker compose run --rm eval ...``). Ctrl+C in its window
arrives as SIGINT. ``docker stop <container>`` sends SIGTERM, and kills the process 30 seconds
later (``stop_grace_period`` of the ``eval`` service; without it Compose allows such a container
1 second). It is treated like Ctrl+C: ``KeyboardInterrupt`` in the main thread. The records are
saved first, then Langfuse gets at most 4 seconds. ``docker compose stop`` and ``down`` do not
reach a one-off container.
"""

import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

HOW_TO_STOP = (
    "To stop it, press Ctrl+C: the calls that ended stay recorded. "
    "`docker compose stop` does not stop it."
)
"""Printed by the commands before their first call."""


@contextmanager
def signal_handlers(
    handler: Callable[[int, FrameType | None], Any], *signals: int
) -> Iterator[None]:
    """Handle these signals with ``handler`` during the block. Main thread only."""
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

    with signal_handlers(interrupt, signal.SIGTERM):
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
    with signal_handlers(lambda signum, _frame: held.append(signum), signal.SIGINT, signal.SIGTERM):
        yield
    if held:
        raise KeyboardInterrupt
