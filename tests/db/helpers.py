from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection

from pdfsum.db.engine import make_engine


@contextmanager
def rolled_back_connection(url: str) -> Iterator[Connection]:
    """A connection inside a transaction that is rolled back on exit."""
    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                yield connection
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
