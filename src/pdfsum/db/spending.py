"""What live work has cost today and this month, added up from ``llm_calls``."""

from decimal import Decimal
from typing import Literal, NamedTuple

from sqlalchemy import Connection, func, select

from pdfsum.db.schema import llm_calls

TIMEZONE = "Australia/Sydney"
"""A day and a month start at midnight here, as the announcements are the ASX's."""

LimitName = Literal["daily", "monthly"]


class LiveSpend(NamedTuple):
    today_usd: Decimal
    month_usd: Decimal

    def reached(self, daily_usd: Decimal, monthly_usd: Decimal) -> LimitName | None:
        """The limit that is reached, if any. If both are, the one that lasts longer."""
        if self.month_usd >= monthly_usd:
            return "monthly"
        if self.today_usd >= daily_usd:
            return "daily"
        return None


def read_live_spend(conn: Connection) -> LiveSpend:
    """The summaries and the live judge. A call for the test set has no document: it does not
    count, as a test run has its own limit."""
    day = func.date_trunc("day", func.now(), TIMEZONE)
    month = func.date_trunc("month", func.now(), TIMEZONE)
    cost = func.sum(llm_calls.c.cost_usd)
    row = conn.execute(
        select(
            func.coalesce(cost.filter(llm_calls.c.created_at >= day), 0).label("today"),
            func.coalesce(cost, 0).label("month"),
        ).where(llm_calls.c.document_id.is_not(None), llm_calls.c.created_at >= month)
    ).one()
    return LiveSpend(Decimal(row.today), Decimal(row.month))
