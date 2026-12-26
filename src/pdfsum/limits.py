"""Fixed time limits that settings checks and the code that applies them both need.

They live here, with no imports, so ``config`` can use them without an import cycle.
"""

CONNECT_TIMEOUT_SECONDS = 5.0
"""The most one connect of a model call may take (``llm/deadline.py``). It also bounds
how far a call can run past ``LLM_TIMEOUT_SECONDS``, apart from the DNS lookup."""

LOCK_RENEW_SECONDS = 30.0
"""A document's lock is renewed during a long summary, but no more often than this
(``pipeline/worker.py``)."""

SETTLE_SECONDS = 30
"""How long other work leaves a summary alone after its save. Until then its PDF may still be
on the move (so the judge waits, ``db/documents.py``) and its first add to the review queue may
be under way (so the review sync waits, ``review/sync.py``). The judge must not start sooner
than the sync, or a summary it takes down would not be queued at once."""

DATABASE_TIMEOUT_SECONDS = 10.0
"""The default of the setting with this name: the most one database statement may take
(``db/engine.py``)."""
