"""Where the worker sends traces. Task 1.7 needs only ``flush``; Task 4.1 adds the rest."""

from typing import Protocol


class Tracer(Protocol):
    def flush(self) -> None:
        """Send anything still buffered. Never raises."""


class NoopTracer:
    """Sends nothing. Used when tracing is off, and until Task 4.1 adds Langfuse."""

    def flush(self) -> None:
        return None
