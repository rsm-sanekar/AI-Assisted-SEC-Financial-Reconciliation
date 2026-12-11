"""The neutral LLM format translates correctly to each provider and back. No network calls."""
from types import SimpleNamespace as NS

import pytest

from src.llm import get_llm
from src.llm.providers.anthropic import AnthropicLLM, to_anthropic_messages
from src.llm.providers.openai_compatible import OpenAICompatibleLLM, to_openai_messages
from src.llm.types import ToolCall

TOOL = {"name": "lookup", "description": "Look something up", "parameters": {"type": "object", "properties": {}}}
CONVERSATION = [
    {"role": "user", "content": "Investigate row 1"},
    {"role": "assistant", "content": "", "tool_calls": [ToolCall("c1", "lookup", {"q": "a"}), ToolCall("c2", "lookup", {"q": "b"})]},
    {"role": "tool", "tool_call_id": "c1", "content": "result a"},
    {"role": "tool", "tool_call_id": "c2", "content": "result b"},
]


class Recorder:
    def __init__(self, response):
        self.response, self.kwargs = response, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def test_anthropic_merges_tool_results_into_one_user_turn():
    msgs = to_anthropic_messages(CONVERSATION)
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert [b["type"] for b in msgs[1]["content"]] == ["tool_use", "tool_use"]  # empty text dropped
    assert [b["tool_use_id"] for b in msgs[2]["content"]] == ["c1", "c2"]


def test_anthropic_round_trip_with_forced_tool():
    raw = NS(model="claude-x", stop_reason="tool_use", usage=NS(input_tokens=11, output_tokens=7),
             content=[NS(type="text", text="ok"), NS(type="tool_use", id="t1", name="lookup", input={"q": 1})])
    rec = Recorder(raw)
    llm = AnthropicLLM("claude-x", client=NS(messages=rec))
    resp = llm.complete(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[TOOL],
                        tool_choice={"name": "lookup"})
    assert rec.kwargs["tool_choice"] == {"type": "tool", "name": "lookup"}
    assert rec.kwargs["tools"][0]["input_schema"] == TOOL["parameters"]
    assert resp.tool_input("lookup") == {"q": 1} and resp.text == "ok"
    assert (resp.usage.input_tokens, resp.usage.output_tokens, resp.provider) == (11, 7, "anthropic")


def test_openai_messages_keep_system_and_tool_ids():
    msgs = to_openai_messages("sys", CONVERSATION)
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "tool"]
    assert msgs[2]["tool_calls"][1]["function"] == {"name": "lookup", "arguments": '{"q": "b"}'}


def test_openai_round_trip_with_forced_tool_and_bad_json():
    calls = [NS(id="t1", function=NS(name="lookup", arguments='{"q": 1}')),
             NS(id="t2", function=NS(name="lookup", arguments="{not json"))]
    raw = NS(model="gpt-x", usage=NS(prompt_tokens=5, completion_tokens=3),
             choices=[NS(finish_reason="tool_calls", message=NS(content=None, tool_calls=calls))])
    rec = Recorder(raw)
    llm = OpenAICompatibleLLM("gpt-x", client=NS(chat=NS(completions=rec)))
    resp = llm.complete(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[TOOL],
                        tool_choice={"name": "lookup"})
    assert rec.kwargs["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}
    assert [c.input for c in resp.tool_calls] == [{"q": 1}, {}]  # broken JSON doesn't crash the run
    assert (resp.usage.input_tokens, resp.provider, resp.text) == (5, "openai_compatible", "")


def test_unknown_provider_is_a_clear_error():
    with pytest.raises(ValueError, match="Unknown LLM_PROVIDER"):
        get_llm(provider="nope", model="m")


class RejectsForcedTool:
    """Fake Messages API that, like some current models, rejects a forced tool choice with a 400."""

    def __init__(self, response):
        self.response, self.requests = response, []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if kwargs.get("tool_choice", {}).get("type") == "tool":
            raise Exception('400 tool_choice: type "tool" and "any" are not supported for this model.')
        return self.response


def test_forced_tool_falls_back_to_auto_and_remembers():
    raw = NS(model="m", stop_reason="tool_use", usage=NS(input_tokens=1, output_tokens=1),
             content=[NS(type="thinking", thinking="...", signature="sig"),
                      NS(type="tool_use", id="t1", name="lookup", input={"q": 1})])
    api = RejectsForcedTool(raw)
    llm = AnthropicLLM("m", client=NS(messages=api))
    args = dict(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[TOOL], tool_choice={"name": "lookup"})

    assert llm.complete(**args).tool_input("lookup") == {"q": 1}
    assert [r["tool_choice"]["type"] for r in api.requests] == ["tool", "auto"]
    assert "calling the `lookup` tool" in api.requests[1]["system"]
    assert llm.supports_forced_tool is False

    llm.complete(**args)  # learned: goes straight to auto, no wasted request
    assert [r["tool_choice"]["type"] for r in api.requests] == ["tool", "auto", "auto"]


def test_other_errors_are_not_swallowed():
    class Broken:
        def create(self, **kwargs):
            raise Exception("401 invalid x-api-key")
    with pytest.raises(Exception, match="401"):
        AnthropicLLM("m", client=NS(messages=Broken())).complete(
            system="s", messages=[{"role": "user", "content": "hi"}], tools=[TOOL], tool_choice={"name": "lookup"})


def test_thinking_blocks_are_sent_back_unchanged():
    raw = NS(model="m", stop_reason="tool_use", usage=NS(input_tokens=1, output_tokens=1),
             content=[NS(type="thinking", thinking="plan", signature="sig"),
                      NS(type="tool_use", id="t1", name="lookup", input={"q": 1})])
    rec = Recorder(raw)
    llm = AnthropicLLM("m", client=NS(messages=rec))
    first = llm.complete(system="s", messages=[{"role": "user", "content": "go"}], tools=[TOOL])
    convo = [{"role": "user", "content": "go"}, first.as_message(),
             {"role": "tool", "tool_call_id": "t1", "content": "done"}]
    sent = to_anthropic_messages(convo)
    assert sent[1]["content"][0] == {"type": "thinking", "thinking": "plan", "signature": "sig"}
    assert sent[2]["content"][0]["type"] == "tool_result"
    # another provider's raw content is never sent to Anthropic
    foreign = {**first.as_message(), "provider": "openai_compatible"}
    assert to_anthropic_messages([foreign])[0]["content"][0]["type"] == "tool_use"
