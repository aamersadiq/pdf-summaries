"""The LLM interface. Task 1.7 adds the error types; Task 2.2 adds the rest."""


class TransientLLMError(Exception):
    """A model call failed in a way that may succeed later (timeout, rate limit, 5xx).

    The worker counts the attempt and tries again on a later scan, up to ``MAX_ATTEMPTS``.
    """


class PermanentLLMError(Exception):
    """A model call failed in a way that will not change on retry (bad request, refusal).

    The worker fails the document at once.
    """
