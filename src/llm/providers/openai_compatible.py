"""Adapter for the OpenAI Chat Completions API and servers that copy it (vLLM, Ollama, LM Studio, ...)."""
from __future__ import annotations

import json
import os

from src.llm.providers.base import BaseLLM
from src.llm.types import LLMResponse, ToolCall, Usage
from src.logging_utils import get_logger, log

logger = get_logger(__name__)


def to_openai_messages(system: str, messages: list[dict]) -> list[dict]:
    out = [{"role": "system", "content": system}] if system else []
    for m in messages:
        if m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("content") or None}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"id": c.id, "type": "function",
                                      "function": {"name": c.name, "arguments": json.dumps(c.input)}}
                                     for c in m["tool_calls"]]
            out.append(msg)
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        else:
            out.append({"role": "user", "content": m["content"]})
    return out


def to_openai_tools(tools: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                              "parameters": t["parameters"]}} for t in tools]


def to_openai_tool_choice(choice):
    return "auto" if choice in (None, "auto") else {"type": "function", "function": {"name": choice["name"]}}


def from_openai_response(resp, provider: str = "openai_compatible") -> LLMResponse:
    choice = resp.choices[0]
    calls = []
    for c in getattr(choice.message, "tool_calls", None) or []:
        try:
            args = json.loads(c.function.arguments or "{}")
        except json.JSONDecodeError:  # some models emit broken JSON; keep going, validation catches it later
            log(logger, "tool_arguments_not_json", tool=c.function.name)
            args = {}
        calls.append(ToolCall(c.id, c.function.name, args))
    usage = getattr(resp, "usage", None)
    return LLMResponse(text=choice.message.content or "", tool_calls=calls, model=getattr(resp, "model", ""),
                       provider=provider, stop_reason=getattr(choice, "finish_reason", None),
                       usage=Usage(getattr(usage, "prompt_tokens", 0) or 0, getattr(usage, "completion_tokens", 0) or 0))


class OpenAICompatibleLLM(BaseLLM):
    provider = "openai_compatible"

    def __init__(self, model: str, base_url: str | None = None, client=None):
        super().__init__(model)
        if client is None:
            from openai import OpenAI

            from src.config import LLM_TIMEOUT_SECONDS

            # local servers usually don't check the key, so a placeholder is fine there
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY") or "not-needed", base_url=base_url or None,
                            max_retries=3, timeout=LLM_TIMEOUT_SECONDS)
        self.client = client

    def _call(self, *, system, messages, tools, tool_choice, max_tokens) -> LLMResponse:
        kwargs = {"model": self.model, "messages": to_openai_messages(system, messages), "max_tokens": max_tokens}
        if tools:
            kwargs["tools"] = to_openai_tools(tools)
            kwargs["tool_choice"] = to_openai_tool_choice(tool_choice)
        return from_openai_response(self.client.chat.completions.create(**kwargs), self.provider)
