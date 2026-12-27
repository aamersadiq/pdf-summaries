"""The spending limit on live work: at the limit, nothing that costs money is started.

The spend is read from the database each time, so a restart does not reset it. A document that
is under way is finished, so the spend can end a little above the limit.
"""

import structlog
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from pdfsum.config import Settings
from pdfsum.db.spending import LimitName, read_live_spend

log = structlog.get_logger()


class SpendingLimit:
    """One for each worker, for its summaries and its judge."""

    def __init__(self, engine: Engine, settings: Settings) -> None:
        self._engine = engine
        self._settings = settings
        self.reached: LimitName | None = None
        """What the last look found."""

    def allows(self) -> bool:
        """Whether a paid model may be called now. It never raises: when the spend cannot be
        read, the answer is no."""
        daily = self._settings.live_daily_limit_usd
        monthly = self._settings.live_monthly_limit_usd
        try:
            with self._engine.connect() as conn:
                spend = read_live_spend(conn)
        except SQLAlchemyError as exc:
            # Not the error's own text: it can hold the statement and the address.
            log.warning(
                "spend_not_read",
                error=type(exc).__name__,
                hint="Nothing that costs money is started until it can be read.",
            )
            return False
        before, self.reached = self.reached, spend.reached(daily, monthly)
        if self.reached is not None and self.reached != before:
            is_daily = self.reached == "daily"
            name = "LIVE_DAILY_LIMIT_USD" if is_daily else "LIVE_MONTHLY_LIMIT_USD"
            log.error(
                "spending_limit_reached",
                limit=self.reached,
                spent_usd=str(spend.today_usd if is_daily else spend.month_usd),
                limit_usd=str(daily if is_daily else monthly),
                hint="Nothing is lost: the PDFs wait, and work goes on by itself "
                f"{'tomorrow' if is_daily else 'next month'} (Sydney time). To go on sooner, "
                f"raise {name} and restart the worker.",
            )
        elif self.reached is None and before is not None:
            log.info("spending_limit_over", limit=before)
        return self.reached is None
