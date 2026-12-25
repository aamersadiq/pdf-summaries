"""What human review needs in Langfuse: the ``review_decision`` score and the review queue.

`pdfsum langfuse setup` makes them once; running it again changes nothing. Both are found by
name. The public API can neither delete nor change a queue, so a queue or score that exists but
is not usable is reported, never worked around.
"""

import itertools
from collections.abc import Callable, Iterator
from typing import Any, get_args

from langfuse.api import AnnotationQueue, ConfigCategory, LangfuseAPI, ScoreConfigDataType
from langfuse.api.core.request_options import RequestOptions

from pdfsum.config import Settings
from pdfsum.review.service import REVIEW_SCORE, Decision

PAGE = 100
NO_RETRY: RequestOptions = {"max_retries": 0}
"""Every caller has its own time limit and its own way to try again."""

DECISIONS: tuple[str, ...] = get_args(Decision)


class SetupError(Exception):
    """Langfuse holds something with our name that we cannot use. A person must fix it."""


def _every(fetch: Callable[[int], Any]) -> Iterator[Any]:
    for number in itertools.count(1):
        page = fetch(number)
        yield from page.data
        if number >= page.meta.total_pages:
            return


def find_queue(api: LangfuseAPI, name: str) -> AnnotationQueue | None:
    for queue in _every(
        lambda page: api.annotation_queues.list_queues(
            page=page, limit=PAGE, request_options=NO_RETRY
        )
    ):
        if queue.name == name:
            found: AnnotationQueue = queue
            return found
    return None


def set_up_review(api: LangfuseAPI, queue_name: str) -> tuple[bool, bool]:
    """Make the score config and the queue unless they exist. Returns which were created."""
    configs = [
        config
        for config in _every(
            lambda page: api.score_configs.get(page=page, limit=PAGE, request_options=NO_RETRY)
        )
        if config.name == REVIEW_SCORE and not config.is_archived
    ]
    usable = [config.id for config in configs if _is_usable(config)]
    if configs and not usable:
        raise SetupError(
            f"Langfuse has a score config named {REVIEW_SCORE!r}, but it is not categorical with "
            f"exactly the options {', '.join(DECISIONS)}. Archive it in Langfuse "
            "(Settings, Scores), then run this again."
        )
    new_config = not usable
    if new_config:
        created = api.score_configs.create(
            name=REVIEW_SCORE,
            data_type=ScoreConfigDataType.CATEGORICAL,
            categories=[ConfigCategory(label=d, value=i) for i, d in enumerate(DECISIONS)],
            description=(
                "The reviewer's decision on a held summary. approve publishes it, reject keeps "
                "it unpublished, rerun summarises the PDF again."
            ),
            request_options=NO_RETRY,
        )
        usable = [created.id]

    queue = find_queue(api, queue_name)
    if queue is None:
        api.annotation_queues.create_queue(
            name=queue_name,
            score_config_ids=usable[:1],
            description="Summaries that a check held back. They are published once approved.",
            request_options=NO_RETRY,
        )
        return new_config, True
    if not set(usable) & set(queue.score_config_ids):
        raise SetupError(
            f"The Langfuse queue {queue_name!r} does not use the score {REVIEW_SCORE!r}. Edit "
            "the queue in Langfuse and add that score, then run this again."
        )
    return new_config, False


def _is_usable(config: Any) -> bool:
    labels = sorted(category.label for category in config.categories or [])
    return config.data_type == ScoreConfigDataType.CATEGORICAL and labels == sorted(DECISIONS)


def connect_and_set_up(settings: Settings) -> tuple[bool, bool]:
    # Imported here: the tracer module uses this one.
    from pdfsum.tracing.langfuse_tracer import make_client

    return set_up_review(make_client(settings).api, settings.langfuse_review_queue)
