"""Provider-neutral request and response types.

Messages:
  {"role": "user", "content": "..."}
  {"role": "assistant", "content": "..." or "", "tool_calls": [ToolCall, ...],
   "provider": "...", "provider_message": <opaque>}   # optional: the provider's own content, sent back
                                                       # unchanged to the same provider (keeps thinking blocks)
  {"role": "tool", "tool_call_id": "...", "content": "..."}       # result of one tool call
Tools:
  {"name": "...", "description": "...", "parameters": {JSON Schema}}
Tool choice:
  "auto"              the model may answer in text or call any tool
  {"name": "tool"}    the model must call this tool (used for structured output)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    provider: str = ""
    stop_reason: str | None = None
    provider_message: Any = None  # the provider's raw assistant content, for multi-turn continuity

    def as_message(self) -> dict:
        """This response as an assistant turn to append to the conversation."""
        return {"role": "assistant", "content": self.text, "tool_calls": self.tool_calls,
                "provider": self.provider, "provider_message": self.provider_message}

    def tool_input(self, name: str) -> dict | None:
        for call in self.tool_calls:
            if call.name == name:
                return call.input
        return None


class LLM(Protocol):
    provider: str
    model: str

    def complete(self, *, system: str, messages: list[dict], tools: list[dict] | None = None,
                 tool_choice: Any = "auto", max_tokens: int = 1024) -> LLMResponse: ...
