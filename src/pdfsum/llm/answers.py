"""Read a model's answer."""

import json
from typing import Any

from pdfsum.llm.base import T

_NUL = "\x00"


def parse_answer(raw: str, schema: type[T]) -> T:
    """Check the JSON text against the ``schema``. Raises pydantic's ``ValidationError``.

    NUL characters are dropped: Postgres cannot store them, so the save of a good summary would
    fail, and the model would be called and paid again.
    """
    if _NUL in raw or r"\u0000" in raw:
        try:
            raw = json.dumps(_without_nul(json.loads(raw.replace(_NUL, ""))))
        except ValueError:
            pass  # not JSON: the check below says what is wrong
    return schema.model_validate_json(raw)


def _without_nul(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace(_NUL, "")
    if isinstance(value, list):
        return [_without_nul(item) for item in value]
    if isinstance(value, dict):
        return {_without_nul(key): _without_nul(item) for key, item in value.items()}
    return value
