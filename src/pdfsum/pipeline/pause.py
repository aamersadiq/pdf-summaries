"""When the model provider is in trouble, the worker waits before it starts another document.

The wait is kept in memory only: a restarted worker tries at once. Everything that needs no
model goes on meanwhile (heartbeat, scan, registration, review sync).
"""

from collections.abc import Callable
from datetime import timedelta

import structlog

from pdfsum.evals.online import RETRY_DELAYS

log = structlog.get_logger()

_WHAT_TO_DO = (
    "Check the API key, the account's credit and spending limit, and the names of the models "
    "(for Ollama: that they are pulled). Nothing is lost: the worker tries again after the pause, "
    "or at once when it is restarted."
)


class ProviderPause:
    """One pause: the worker has one for the summaries and one for the judge."""

    def __init__(self, seconds: float, clock: Callable[[], float], work: str) -> None:
        self._seconds = seconds
        self._clock = clock
        self._work = work
        self._until: float | None = None
        self._busy_times = 0
        self.is_busy = False
        """The last trouble was a busy provider, not one that cannot be used."""

    @property
    def active(self) -> bool:
        return self._until is not None and self._clock() < self._until

    def unavailable(self, reason: str) -> None:
        """The provider cannot be used until a person has put something right."""
        self.is_busy = False
        self._until = self._clock() + self._seconds
        log.error(
            "provider_cannot_be_used",
            work=self._work,
            error=reason,
            pause_seconds=self._seconds,
            hint=_WHAT_TO_DO,
        )

    def busy(self, reason: str) -> None:
        """Too many requests, the provider's own trouble, or no connection. The first pause is
        short, every later one long, until a call is answered."""
        delay: timedelta = RETRY_DELAYS[min(self._busy_times, len(RETRY_DELAYS) - 1)]
        self._busy_times += 1
        self.is_busy = True
        self._until = self._clock() + delay.total_seconds()
        log.warning(
            "provider_busy",
            work=self._work,
            error=reason,
            pause_seconds=delay.total_seconds(),
            hint="No other document is started meanwhile.",
        )

    def answered(self) -> None:
        """The provider answered a document: the next trouble starts with a short pause."""
        self._until = None
        self._busy_times = 0
