import pytest

from pdfsum.config import Settings
from pdfsum.llm.anthropic_client import AnthropicClient
from pdfsum.llm.factory import make_llm_client
from pdfsum.llm.ollama_client import OllamaClient


def _s(**kw: object) -> Settings:
    return Settings(_env_file=None, anthropic_api_key="k", **kw)  # type: ignore[arg-type]


def test_factory_picks_provider_and_model() -> None:
    client, model = make_llm_client(_s(llm_provider="anthropic"), "summary")
    assert isinstance(client, AnthropicClient)
    assert model == "claude-sonnet-5-5"
    assert make_llm_client(_s(llm_provider="anthropic"), "judge")[1] == "claude-opus-5-5"
    client, model = make_llm_client(_s(llm_provider="ollama", ollama_judge_model="j:1"), "judge")
    assert isinstance(client, OllamaClient)
    assert model == "j:1"
    assert make_llm_client(_s(llm_provider="ollama"), "summary")[1] == "lfm3-vl:2b-q4_K_M"


def test_factory_rejects_fake() -> None:
    with pytest.raises(ValueError, match="fake"):
        make_llm_client(_s(llm_provider="fake"), "summary")


def test_clients_expose_their_page_limit() -> None:
    from pdfsum.llm.anthropic_client import AnthropicClient
    from pdfsum.llm.ollama_client import OllamaClient

    s = Settings(_env_file=None, anthropic_api_key="k")
    assert AnthropicClient(s).max_pages == s.max_pages_per_request
    assert OllamaClient(s).max_pages == s.ollama_max_pages_per_request
    assert AnthropicClient(s).max_concurrency == s.max_concurrency
    assert OllamaClient(s).max_concurrency == s.ollama_max_concurrency
