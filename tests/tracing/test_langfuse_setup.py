"""`pdfsum langfuse setup`: the score config and the queue, made once (a stand-in API)."""

from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs
from typer.testing import CliRunner

from pdfsum import cli
from pdfsum.tracing import langfuse_setup
from pdfsum.tracing.langfuse_setup import SetupError, set_up_review

QUEUE = "Summary review"
GOOD = ("approve", "reject", "rerun")
runner = CliRunner()


def _config(
    cid: str, labels: tuple[str, ...] = GOOD, *, archived: bool = False, kind: str = "CATEGORICAL"
) -> Any:
    return SimpleNamespace(
        id=cid,
        name="review_decision",
        is_archived=archived,
        data_type=kind,
        categories=[SimpleNamespace(label=x, value=i) for i, x in enumerate(labels)],
    )


class Api:
    def __init__(self) -> None:
        self.configs: list[Any] = [SimpleNamespace(id="other", name="helpful")]
        self.queues: list[Any] = [SimpleNamespace(id="q0", name="Other", score_config_ids=["x"])]
        self.score_configs = SimpleNamespace(get=self._get, create=self._create_config)
        self.annotation_queues = SimpleNamespace(
            list_queues=self._list, create_queue=self._create_queue
        )

    @staticmethod
    def _one_per_page(rows: list[Any], page: int) -> Any:
        return SimpleNamespace(
            data=rows[page - 1 : page], meta=SimpleNamespace(total_pages=len(rows))
        )

    def _get(self, *, page: int, **_k: Any) -> Any:
        return self._one_per_page(self.configs, page)

    def _list(self, *, page: int, **_k: Any) -> Any:
        return self._one_per_page(self.queues, page)

    def _create_config(self, *, name: str, data_type: Any, categories: Any, **_k: Any) -> Any:
        assert (name, str(data_type)) == ("review_decision", "CATEGORICAL")
        self.configs.append(_config("new", tuple(c.label for c in categories)))
        return self.configs[-1]

    def _create_queue(self, *, name: str, score_config_ids: list[str], **_k: Any) -> Any:
        self.queues.append(SimpleNamespace(id="q", name=name, score_config_ids=score_config_ids))
        return self.queues[-1]


def test_setup_creates_both_once() -> None:
    api: Any = Api()
    assert set_up_review(api, QUEUE) == (True, True)
    assert set_up_review(api, QUEUE) == (False, False)
    assert [c.name for c in api.configs].count("review_decision") == 1
    assert [q.name for q in api.queues] == ["Other", QUEUE]
    assert api.queues[1].score_config_ids == ["new"]
    assert [c.label for c in api.configs[1].categories] == list(GOOD)


def test_an_archived_config_is_not_used() -> None:
    api: Any = Api()
    api.configs.append(_config("old", archived=True))
    assert set_up_review(api, QUEUE) == (True, True)
    assert api.queues[1].score_config_ids == ["new"]


@pytest.mark.parametrize(
    "wrong", [_config("w", ("approve", "reject")), _config("w", kind="NUMERIC")]
)
def test_a_config_with_other_options_is_reported_not_duplicated(wrong: Any) -> None:
    api: Any = Api()
    api.configs.append(wrong)
    with pytest.raises(SetupError, match="review_decision"):
        set_up_review(api, QUEUE)
    assert len(api.configs) == 2 and len(api.queues) == 1


def test_a_queue_without_the_score_is_reported() -> None:
    api: Any = Api()
    api.queues.append(SimpleNamespace(id="q", name=QUEUE, score_config_ids=["x"]))
    with pytest.raises(SetupError, match="does not use"):
        set_up_review(api, QUEUE)


# --- the command ---


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-very-secret")


def _attempts(monkeypatch: pytest.MonkeyPatch, failures: int) -> list[int]:
    tries: list[int] = []

    def attempt(_settings: Any) -> tuple[bool, bool]:
        tries.append(1)
        if len(tries) <= failures:
            raise ConnectionError("refused")
        return True, False

    monkeypatch.setattr(langfuse_setup, "connect_and_set_up", attempt)
    monkeypatch.setattr(cli, "_SETUP_PAUSE_SECONDS", 0.01)
    return tries


def test_setup_by_hand_fails_loudly(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    tries = _attempts(monkeypatch, 99)
    out = runner.invoke(cli.app, ["langfuse", "setup"])
    assert out.exit_code == 1 and "refused" in out.output and len(tries) == 1
    assert "very-secret" not in out.output


def test_setup_retries_within_a_bound_then_exits_zero(
    keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries = _attempts(monkeypatch, 10**9)
    with capture_logs() as logs:
        out = runner.invoke(cli.app, ["langfuse", "setup", "--retry-seconds", "0.2", "--exit-zero"])
    assert out.exit_code == 0 and len(tries) > 1
    assert "refused" in out.output
    assert logs == [] or logs[-1]["log_level"] == "error"


def test_setup_succeeds_after_a_retry(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    tries = _attempts(monkeypatch, 2)
    out = runner.invoke(cli.app, ["langfuse", "setup", "--retry-seconds", "5"])
    assert out.exit_code == 0 and len(tries) == 3
    assert "review_decision: created" in out.output and "already there" in out.output


@pytest.mark.parametrize("flags", [[], ["--exit-zero"]])
def test_setup_without_keys(keys: None, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "")
    out = runner.invoke(cli.app, ["langfuse", "setup", *flags])
    assert out.exit_code == (0 if flags else 1) and "LANGFUSE_SECRET_KEY" in out.output


def test_setup_with_langfuse_off(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    out = runner.invoke(cli.app, ["langfuse", "setup"])
    assert out.exit_code == 0 and "off" in out.output


def test_setup_against_a_closed_port(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGFUSE_HOST", "http://127.0.0.1:9")
    out = runner.invoke(cli.app, ["langfuse", "setup"])
    assert out.exit_code == 1 and "very-secret" not in out.output
