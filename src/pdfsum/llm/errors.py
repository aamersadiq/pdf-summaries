"""What an HTTP error of a provider means for the worker. The adapters share it."""

import re

from pdfsum.llm.base import LLMError, PermanentLLMError, ProviderBusy, ProviderUnavailable
from pdfsum.text import shorten

_MAX_MESSAGE = 200
# 401 the key, 402 the bill, 403 what the key may do, 404 the model's name.
_CANNOT_BE_USED = frozenset({401, 402, 403, 404})
# Claude answers with 400 when the credit or the spending limit of the account is used up.
_BILLING = re.compile(
    r"credit balance|billing|usage limits?|spend(?:ing)? limits?|purchase credits", re.IGNORECASE
)
_SECRET = re.compile(r"\bBearer\s+\S+|\bsk-[\w-]{6,}", re.IGNORECASE)
_HIDDEN = "[hidden]"
_SHORTEST_KEY = 8  # a test key such as "k" would be hidden inside words


def safe_message(text: str, secret: str = "") -> str:
    """The provider's own message on one short line, without anything that looks like a key."""
    if len(secret) >= _SHORTEST_KEY:
        text = text.replace(secret, _HIDDEN)
    return shorten(_SECRET.sub(_HIDDEN, text), _MAX_MESSAGE)


def is_about_billing(status: int, message: str) -> bool:
    return status == 400 and bool(_BILLING.search(message))


def http_error(status: int, message: str) -> LLMError:
    """``message`` comes from ``safe_message``."""
    reason = f"http_{status}: {message}"
    if status in _CANNOT_BE_USED or is_about_billing(status, message):
        return ProviderUnavailable(reason)
    if status == 429 or status >= 500:
        return ProviderBusy(reason)
    return PermanentLLMError(reason)
