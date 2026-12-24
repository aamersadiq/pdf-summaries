"""Pick the model client and model name for a role."""

from typing import Literal

from pdfsum.config import Settings
from pdfsum.llm.anthropic_client import AnthropicClient
from pdfsum.llm.base import LLMClient
from pdfsum.llm.ollama_client import OllamaClient


def make_llm_client(settings: Settings, role: Literal["summary", "judge"]) -> tuple[LLMClient, str]:
    """The client for ``LLM_PROVIDER`` and the model name for this role."""
    if settings.llm_provider == "anthropic":
        model = settings.summary_model if role == "summary" else settings.judge_model
        return AnthropicClient(settings), model
    if settings.llm_provider == "ollama":
        model = settings.ollama_summary_model if role == "summary" else settings.ollama_judge_model
        return OllamaClient(settings), model
    raise ValueError(f"LLM_PROVIDER={settings.llm_provider!r} has no real model client")
