"""The one place where the app's database connections and their time limits are made.

No call waits for ever. ``DATABASE_TIMEOUT_SECONDS`` is the setting; the rest follows from it:

- **Postgres ends a statement** after that time, and a wait for a lock a little sooner, so that
  the error says which of the two it was.
- **We give up on the answer** ``ANSWER_MARGIN_SECONDS`` later and close the connection. This is
  for a database that is frozen: it cannot end its own statements, and its kernel goes on
  confirming what arrives, so that no TCP limit sees anything wrong.
- **The TCP limits** notice a machine or network that is gone.
- **A connect** gets ``CONNECT_SECONDS``.

The pipeline's own locks (the advisory lock of ``register``, the row locks of a claim, a review
decision or a grade) are held for a few short statements, which takes milliseconds. Nobody waits
in a transaction for a model, for Langfuse or for a file.

Migrations make their own engine (``migrations/env.py``): they may take long.
"""

from typing import Any

import psycopg
from psycopg.abc import PQGen
from psycopg.pq import TransactionStatus
from sqlalchemy import Engine, create_engine, event

from pdfsum.limits import DATABASE_TIMEOUT_SECONDS

CONNECT_SECONDS = 4
"""For each address of the database's host."""
ANSWER_MARGIN_SECONDS = 2.0
_LOCK_SHARE = 0.8
_KEEPALIVE = {
    "keepalives": 1,
    "keepalives_idle": 5,
    "keepalives_interval": 2,
    "keepalives_count": 3,
}


def to_psycopg_url(url: str) -> str:
    """Use the psycopg 3 driver for a plain postgresql:// URL. Others are left alone."""
    prefix = "postgresql://"
    if url.startswith(prefix):
        return "postgresql+psycopg://" + url[len(prefix) :]
    return url


class _Connection(psycopg.Connection[Any]):
    """Gives up on a database that does not answer. Every statement, commit and rollback of
    psycopg goes through ``wait``."""

    answer_seconds: float | None = None

    def wait[R](self, gen: PQGen[R], interval: float = 0.1, timeout: float | None = None) -> R:
        if timeout is not None or self.answer_seconds is None:
            return super().wait(gen, interval, timeout)
        try:
            return super().wait(gen, interval, self.answer_seconds)
        except psycopg.OperationalError as exc:
            if self.info.transaction_status != TransactionStatus.ACTIVE:
                raise  # the server's own answer, or a connection that broke
            # Still active: we gave up waiting. The answer may still come, so nothing else may
            # use this connection. Closed, it is also dropped from the pool.
            self.close()
            raise psycopg.errors.ConnectionTimeout(
                f"the database gave no answer within {self.answer_seconds:g} s"
            ) from exc


def make_engine(url: str, *, timeout_seconds: float = DATABASE_TIMEOUT_SECONDS) -> Engine:
    """``timeout_seconds``: the most one statement may take (``DATABASE_TIMEOUT_SECONDS``)."""
    answer_seconds = timeout_seconds + ANSWER_MARGIN_SECONDS
    statement_ms = max(1, round(timeout_seconds * 1000))
    lock_ms = max(1, round(statement_ms * _LOCK_SHARE))
    engine = create_engine(
        to_psycopg_url(url),
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": CONNECT_SECONDS,
            "options": f"-c statement_timeout={statement_ms} -c lock_timeout={lock_ms}",
            "tcp_user_timeout": round(answer_seconds * 1000),  # ignored where there is none
            **_KEEPALIVE,
        },
    )

    @event.listens_for(engine, "do_connect")
    def connect(
        _dialect: Any, _record: Any, args: list[Any], kwargs: dict[str, Any]
    ) -> _Connection:
        connection = _Connection.connect(*args, **kwargs)
        connection.answer_seconds = answer_seconds
        return connection

    return engine
