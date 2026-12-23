"""Helpers for the worker and reconcile tests."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, select
from sqlalchemy.engine import RowMapping

from pdfsum.db.schema import documents


def doc_row(engine: Engine, document_id: UUID) -> RowMapping:
    with engine.connect() as c:
        return c.execute(select(documents).where(documents.c.id == document_id)).mappings().one()


def all_rows(engine: Engine) -> list[RowMapping]:
    with engine.connect() as c:
        return list(c.execute(select(documents).order_by(documents.c.created_at)).mappings())


def names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def events(logs: Sequence[Mapping[str, Any]], name: str) -> list[Mapping[str, Any]]:
    return [e for e in logs if e["event"] == name]
