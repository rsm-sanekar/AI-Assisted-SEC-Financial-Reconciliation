"""Model-agnostic LLM layer.

The pipeline speaks one neutral format (types.py): messages, tools as JSON Schema, a forced or free
tool choice, and a response with text, tool calls and token usage. Adapters translate that format
for each provider, so the extractor and the agent never import a vendor SDK.

Pick the provider and model in config (.env): LLM_PROVIDER, LLM_MODEL, LLM_BASE_URL.
"openai_compatible" covers OpenAI and any server that speaks its API (vLLM, Ollama, LM Studio, ...).
"""
from src.llm.factory import get_llm
from src.llm.tracking import tracked_call
from src.llm.types import LLM, LLMResponse, ToolCall, Usage

__all__ = ["LLM", "LLMResponse", "ToolCall", "Usage", "get_llm", "tracked_call"]
