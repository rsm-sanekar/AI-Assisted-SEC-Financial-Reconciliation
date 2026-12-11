"""Anthropic Messages API adapter."""
from __future__ import annotations

import os

from src.llm.providers.base import BaseLLM
from src.llm.types import LLMResponse, ToolCall, Usage


def to_anthropic_messages(messages: list[dict]) -> list[dict]:
    """Neutral messages -> Anthropic: tool calls become tool_use blocks, and consecutive tool results
    are merged into one user message of tool_result blocks (the API requires that pairing)."""
    out: list[dict] = []
    for m in messages:
        if m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and all(b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif m["role"] == "assistant" and m.get("provider") == "anthropic" and m.get("provider_message"):
            # send our own earlier turn back exactly as received (thinking blocks must be kept for tool use)
            out.append({"role": "assistant", "content": m["provider_message"]})
        elif m["role"] == "assistant":
            blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in m.get("tool_calls", [])]
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        else:
            out.append({"role": "user", "content": m["content"]})
    return out


def to_anthropic_tools(tools: list[dict]) -> list[dict]:
    return [{"name": t["name"], "description": t.get("description", ""), "input_schema": t["parameters"]} for t in tools]


def to_anthropic_tool_choice(choice) -> dict:
    return {"type": "auto"} if choice in (None, "auto") else {"type": "tool", "name": choice["name"]}


def _block_dict(block) -> dict:
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return {k: v for k, v in vars(block).items() if v is not None}


def from_anthropic_response(resp, provider: str = "anthropic") -> LLMResponse:
    text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", None) == "text")
    calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if getattr(b, "type", None) == "tool_use"]
    usage = getattr(resp, "usage", None)
    return LLMResponse(text=text, tool_calls=calls, model=getattr(resp, "model", ""), provider=provider,
                       stop_reason=getattr(resp, "stop_reason", None),
                       provider_message=[_block_dict(b) for b in resp.content],
                       usage=Usage(getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0))


class AnthropicLLM(BaseLLM):
    provider = "anthropic"

    def __init__(self, model: str, client=None):
        super().__init__(model)
        if client is None:
            import anthropic

            if not os.getenv("ANTHROPIC_API_KEY"):
                raise RuntimeError("Set ANTHROPIC_API_KEY in your environment or .env file.")
            from src.config import LLM_TIMEOUT_SECONDS
            client = anthropic.Anthropic(max_retries=3, timeout=LLM_TIMEOUT_SECONDS)
        self.client = client

    def _call(self, *, system, messages, tools, tool_choice, max_tokens) -> LLMResponse:
        kwargs = {"model": self.model, "max_tokens": max_tokens, "system": system,
                  "messages": to_anthropic_messages(messages)}
        if tools:
            kwargs["tools"] = to_anthropic_tools(tools)
            kwargs["tool_choice"] = to_anthropic_tool_choice(tool_choice)
        return from_anthropic_response(self.client.messages.create(**kwargs), self.provider)
