"""Fixed time limits that settings checks and the code that applies them both need.

They live here, with no imports, so ``config`` can use them without an import cycle.
"""

CONNECT_TIMEOUT_SECONDS = 5.0
"""The most one connect of a model call may take (``llm/deadline.py``). It also bounds
how far a call can run past ``LLM_TIMEOUT_SECONDS``, apart from the DNS lookup."""

LOCK_RENEW_SECONDS = 30.0
"""A document's lock is renewed during a long summary, but no more often than this
(``pipeline/worker.py``)."""
