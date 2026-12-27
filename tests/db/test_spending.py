"""What live work has cost, by Sydney days and months."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import Engine, text

from pdfsum.db.spending import LiveSpend, read_live_spend

DAY = "date_trunc('day', now(), 'Australia/Sydney')"
MONTH = "date_trunc('month', now(), 'Australia/Sydney')"


def _document(db: Engine) -> uuid.UUID:
    doc_id = uuid.uuid4()
    with db.begin() as c:
        c.execute(
            text(
                "insert into documents (id, original_name, file_path, content_sha256, status)"
                " values (:id, 'a.pdf', :path, :sha, 'success')"
            ),
            {"id": doc_id, "path": f"/data/{doc_id}.pdf", "sha": doc_id.hex * 2},
        )
    return doc_id


def _call(db: Engine, doc_id: uuid.UUID | None, cost: str, at: str = "now()") -> None:
    with db.begin() as c:
        c.execute(
            text(
                "insert into llm_calls (id, document_id, kind, model, outcome, cost_usd,"
                f" created_at) values (:id, :doc, 'single', 'm', 'ok', :cost, {at})"
            ),
            {"id": uuid.uuid4(), "doc": doc_id, "cost": Decimal(cost)},
        )


def _read(db: Engine) -> LiveSpend:
    with db.connect() as c:
        return read_live_spend(c)


@pytest.mark.integration
def test_nothing_spent_is_zero(db: Engine) -> None:
    assert _read(db) == LiveSpend(Decimal(0), Decimal(0))


@pytest.mark.integration
def test_the_day_and_the_month_start_at_midnight_in_sydney(db: Engine) -> None:
    doc = _document(db)
    _call(db, doc, "1", DAY)
    _call(db, doc, "10", MONTH)
    _call(db, doc, "100", f"{MONTH} - interval '1 microsecond'")
    _call(db, doc, "1000", f"{DAY} - interval '1 microsecond'")
    with db.connect() as c:
        first_of_month = c.execute(text(f"select {DAY} = {MONTH}")).scalar_one()
    found = _read(db)
    # On the 1st the day and the month start together, and yesterday was last month.
    assert found.today_usd == (Decimal(11) if first_of_month else Decimal(1))
    assert found.month_usd == (Decimal(11) if first_of_month else Decimal(1011))


@pytest.mark.integration
def test_test_runs_do_not_count(db: Engine) -> None:
    _call(db, None, "4")
    _call(db, _document(db), "0.03")
    assert _read(db) == LiveSpend(Decimal("0.03"), Decimal("0.03"))


@pytest.mark.parametrize(
    ("today", "month", "reached"),
    [
        ("4.999999", "49.999999", None),
        ("5", "5", "daily"),
        ("1", "50", "monthly"),
        ("6", "60", "monthly"),  # the one that lasts longer
    ],
)
def test_which_limit_is_reached(today: str, month: str, reached: str | None) -> None:
    spend = LiveSpend(Decimal(today), Decimal(month))
    assert spend.reached(Decimal(5), Decimal(50)) == reached
