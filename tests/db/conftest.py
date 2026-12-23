from collections.abc import Iterator

import pytest
from sqlalchemy import Connection
from tests.db.helpers import rolled_back_connection


@pytest.fixture
def conn(pg_url: str) -> Iterator[Connection]:
    """A connection inside a transaction that is rolled back after the test."""
    with rolled_back_connection(pg_url) as connection:
        yield connection
