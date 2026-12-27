"""What ``pdfsum status`` shows. It only reads, and every time is compared by the database clock."""

from datetime import timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import Connection, func, or_, select

from pdfsum.db.documents import LLM_BUSY, LLM_UNAVAILABLE
from pdfsum.db.schema import DocStatus, ReviewState, documents
from pdfsum.db.spending import LiveSpend, read_live_spend

RECENT = timedelta(hours=24)
"""A failure younger than this is recent; a review waiting longer than this is late."""
LISTED = 20
"""The most documents shown in one list. The counts are always complete."""

# Rows that failed before ``completed_at`` was set for a failure have only the older times.
_FAILED_AT = func.coalesce(documents.c.completed_at, documents.c.started_at, documents.c.created_at)
_HELD_AT = func.coalesce(documents.c.held_at, documents.c.completed_at, documents.c.created_at)


class Failure(NamedTuple):
    id: UUID
    name: str
    reason: str | None


class Stuck(NamedTuple):
    id: UUID
    name: str
    expired_for: timedelta | None
    """None if the row has no lock time at all."""


class HeldUp(NamedTuple):
    id: UUID
    name: str
    reason: str


class Status(NamedTuple):
    counts: dict[DocStatus, int]
    """Every status, those without a document too."""
    waiting: int
    """Summaries that wait for a person."""
    oldest_wait: timedelta | None
    failed_recently: int
    failures: list[Failure]
    """The newest ones, at most ``LISTED``."""
    stuck: int
    """Documents in ``processing`` whose lock has run out or is missing."""
    stuck_documents: list[Stuck]
    """Those stuck longest, at most ``LISTED``."""
    held_up: int
    """``pending`` documents whose last try ended because of the model provider."""
    held_up_documents: list[HeldUp]
    """The first in line, at most ``LISTED``."""
    provider_unavailable: bool
    """One of them says that the provider cannot be used until a person has put that right."""
    spend: LiveSpend
    """What live work has cost."""

    @property
    def needs_attention(self) -> bool:
        """A document failed recently, a review is late, or the provider cannot be used."""
        late = self.oldest_wait is not None and self.oldest_wait > RECENT
        return self.failed_recently > 0 or late or self.provider_unavailable


def read_status(conn: Connection) -> Status:
    """Everything in one read-only snapshot, so that the numbers fit together.

    ``conn`` must have no transaction open.
    """
    conn = conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
    found = {
        row.status: row.n
        for row in conn.execute(
            select(documents.c.status, func.count().label("n")).group_by(documents.c.status)
        )
    }
    waiting = conn.execute(
        select(func.count().label("n"), (func.now() - func.min(_HELD_AT)).label("oldest")).where(
            documents.c.status == DocStatus.success,
            documents.c.review_state == ReviewState.pending_review,
        )
    ).one()
    failed = (documents.c.status == DocStatus.failed, _FAILED_AT > func.now() - RECENT)
    failures = conn.execute(
        select(documents.c.id, documents.c.original_name, documents.c.last_error)
        .where(*failed)
        .order_by(_FAILED_AT.desc(), documents.c.id)
        .limit(LISTED)
    ).all()
    expired = (
        documents.c.status == DocStatus.processing,
        or_(documents.c.locked_until.is_(None), documents.c.locked_until < func.now()),
    )
    stuck = conn.execute(
        select(
            documents.c.id,
            documents.c.original_name,
            (func.now() - documents.c.locked_until).label("expired_for"),
        )
        .where(*expired)
        .order_by(documents.c.locked_until.nulls_first(), documents.c.id)
        .limit(LISTED)
    ).all()
    unavailable = documents.c.last_error.startswith(f"{LLM_UNAVAILABLE}:")
    provider = (
        documents.c.status == DocStatus.pending,
        or_(unavailable, documents.c.last_error.startswith(f"{LLM_BUSY}:")),
    )
    held_up = conn.execute(
        select(func.count().label("n"), func.count().filter(unavailable).label("unavailable"))
        .select_from(documents)
        .where(*provider)
    ).one()
    held_up_documents = conn.execute(
        select(documents.c.id, documents.c.original_name, documents.c.last_error)
        .where(*provider)
        .order_by(unavailable.desc(), documents.c.created_at, documents.c.id)
        .limit(LISTED)
    ).all()
    return Status(
        counts={status: found.get(status, 0) for status in DocStatus},
        waiting=waiting.n,
        oldest_wait=waiting.oldest,
        failed_recently=conn.execute(
            select(func.count()).select_from(documents).where(*failed)
        ).scalar_one(),
        failures=[Failure(*row) for row in failures],
        stuck=conn.execute(
            select(func.count()).select_from(documents).where(*expired)
        ).scalar_one(),
        stuck_documents=[Stuck(row.id, row.original_name, row.expired_for) for row in stuck],
        held_up=held_up.n,
        held_up_documents=[HeldUp(*row) for row in held_up_documents],
        provider_unavailable=held_up.unavailable > 0,
        spend=read_live_spend(conn),
    )
