"""Shared behavior for provider adapters.

Capabilities differ between models (some reject a forced tool call, for example) and change with new
releases. Instead of keeping a hand-written list of which model supports what, adapters try the best
option and, if the provider rejects it, remember that for this model and use the fallback.
"""
from __future__ import annotations

from src.llm.types import LLMResponse
from src.logging_utils import get_logger, log

logger = get_logger(__name__)


def forced_tool_rejected(error: Exception) -> bool:
    """A 400-style error about tool_choice means the model can't be forced to call a tool."""
    text = str(error).lower()
    status = getattr(error, "status_code", None)
    return "tool_choice" in text and (status in (None, 400) or "400" in text or "invalid_request" in text)


def tool_instruction(name: str) -> str:
    return f"\n\nRespond only by calling the `{name}` tool. Do not answer in plain text."


class BaseLLM:
    provider = ""

    def __init__(self, model: str):
        self.model = model
        self.supports_forced_tool = True  # learned at runtime, per adapter instance

    def _call(self, *, system, messages, tools, tool_choice, max_tokens) -> LLMResponse:
        raise NotImplementedError

    def complete(self, *, system, messages, tools=None, tool_choice="auto", max_tokens=1024) -> LLMResponse:
        forced = bool(tools) and tool_choice not in (None, "auto")
        if forced and not self.supports_forced_tool:
            return self._call(system=system + tool_instruction(tool_choice["name"]), messages=messages,
                              tools=tools, tool_choice="auto", max_tokens=max_tokens)
        try:
            return self._call(system=system, messages=messages, tools=tools, tool_choice=tool_choice,
                              max_tokens=max_tokens)
        except Exception as e:
            if not (forced and forced_tool_rejected(e)):
                raise
            self.supports_forced_tool = False
            log(logger, "forced_tool_unsupported_falling_back", provider=self.provider, model=self.model)
            return self._call(system=system + tool_instruction(tool_choice["name"]), messages=messages,
                              tools=tools, tool_choice="auto", max_tokens=max_tokens)
