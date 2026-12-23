"""Read the ASX announcement ID from a filename."""

import re
from functools import lru_cache
from typing import NamedTuple


class IdResult(NamedTuple):
    """The ID, or the reason there is none (`no_announcement_id` or `ambiguous_announcement_id`)."""

    asx_id: str | None
    reason: str | None


@lru_cache(maxsize=8)
def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.ASCII)


def parse_announcement_id(filename: str, pattern: str) -> IdResult:
    """Find the ID in `filename`.

    Matching is ASCII-only (`re.ASCII`), so a digit class never matches Arabic-Indic or
    full-width digits. Uses the pattern's first capture group (only the first),
    or the whole match if it has none.
    The same value twice is fine. Two different values are ambiguous, and we
    never guess between them.
    """
    found: list[str] = []
    for match in _compile(pattern).finditer(filename):
        value = match.group(1) if match.re.groups else match.group(0)
        if value and value not in found:
            found.append(value)
    if not found:
        return IdResult(None, "no_announcement_id")
    if len(found) > 1:
        return IdResult(None, "ambiguous_announcement_id")
    return IdResult(found[0], None)
