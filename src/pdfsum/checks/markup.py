"""Find web addresses, links and HTML tags in a summary that the PDF's text does not have.

A summary ends up on a web page. A PDF can carry text that tells the model to add a link, so
anything that a page would turn into a link or a tag must be in the PDF itself.
"""

import re
from collections.abc import Sequence

_HOST = r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}"
_ADDRESS = re.compile(
    rf"""
    \b[a-z][a-z0-9+.-]*://[^\s<>"'\])]+      # https://acme.com/x
  | \b(?:mailto:|javascript:|data:\w+/)[^\s<>"'\])]+
  | \bwww\.[^\s<>"'\])]+
  | (?<![\w.+-])[\w.+-]+@{_HOST}             # an email address
  | (?<![\w.@-]){_HOST}[/][^\s<>"'\])]+      # acme.com/x
    """,
    re.IGNORECASE | re.VERBOSE,
)
# A bare "acme.com" may be a company's name. Only the usual endings, in lower case, so that a
# missing space ("is done.Net profit") does not look like one.
_BARE_HOST = re.compile(
    r"(?<![\w.@/-])(?:[A-Za-z0-9-]+\.)+"
    r"(?:com|net|org|gov|edu|biz|io|ai|xyz)(?:\.[a-z]{2})?(?![\w@/-]|\.\w)"
)
_MARKDOWN_LINK = re.compile(r"(?:\[[^\[\]]*)?\]\([^)]*\)?")
# "<" also means less than: "<5%", "x<y and z>w". A tag is closed straight after its name, has
# an attribute, or has a name that no text would put after "<".
_HTML_TAG = re.compile(
    r"<!--|<!doctype\b|</?[a-z][\w:-]*\s*/?>|<[a-z][\w:-]*[\s/][^<>=]*=[^<>]*>?"
    r"|<(?:script|iframe|style|object|embed|svg|img|form|input|button|link|meta|base)\b[^<>]*>?",
    re.IGNORECASE,
)
_SCHEME = re.compile(r"^(?:https?://|mailto:)?(?:www\.)?", re.IGNORECASE)
_END_MARKS = ".,;:!?/*_"


def foreign_markup(texts: Sequence[str], source: str) -> list[str]:
    """What in the ``texts`` is an address, a link or a tag that ``source`` lacks: each once.

    ``source`` is all the PDF's text; for a scan it is empty, so every one of them counts. Only
    a bare name such as ``Booking.com`` is then let through: nothing can say it is wrong.
    """
    squashed = _squash(source)
    found: list[str] = []
    for text in texts:
        for pattern in (_MARKDOWN_LINK, _HTML_TAG):
            found += [
                match.group()
                for match in pattern.finditer(text)
                if _squash(match.group()) not in squashed
            ]
        addresses = [match.group() for match in _ADDRESS.finditer(text)]
        if source.strip():
            addresses += [match.group() for match in _BARE_HOST.finditer(text)]
        found += [
            address.rstrip(_END_MARKS) for address in addresses if not _is_in(address, source)
        ]
    return list(dict.fromkeys(found))


def _squash(text: str) -> str:
    return "".join(text.split()).casefold()


def _is_in(address: str, source: str) -> bool:
    """Is this very address in the ``source``? "http://", "www." and case do not matter, and a
    line of the PDF may break inside it. It must not be only a part of another host's name."""
    core = _SCHEME.sub("", address).rstrip(_END_MARKS)
    if not core:
        return False
    written = r"\s*".join(re.escape(char) for char in core)
    pattern = rf"(?<![\w@-]){written}(?![\w-]|\.\w)"
    return re.search(pattern, source, re.IGNORECASE) is not None
