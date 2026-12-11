"""Every LLM call goes through tracked_call, which logs provider, model, tokens, latency and errors."""
from __future__ import annotations

import time

from src.llm.types import LLM, LLMResponse
from src.logging_utils import get_logger, log

logger = get_logger(__name__)

_INSERT = """INSERT INTO llm_calls (run_id, accession, purpose, provider, model, input_tokens, output_tokens,
                                    latency_seconds, success, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""


def tracked_call(con, llm: LLM, run_id: str, accession: str | None, purpose: str, **kwargs) -> LLMResponse:
    t0 = time.perf_counter()
    provider, model = getattr(llm, "provider", ""), getattr(llm, "model", "")
    try:
        resp = llm.complete(**kwargs)
    except Exception as e:  # recorded for failure-rate monitoring, then re-raised
        con.execute(_INSERT, [run_id, accession, purpose, provider, model, 0, 0,
                              time.perf_counter() - t0, False, str(e)[:500]])
        raise
    latency = time.perf_counter() - t0
    con.execute(_INSERT, [run_id, accession, purpose, resp.provider or provider, resp.model or model,
                          resp.usage.input_tokens, resp.usage.output_tokens, latency, True, None])
    log(logger, "llm_call", purpose=purpose, accession=accession, provider=resp.provider or provider,
        model=resp.model or model, latency=round(latency, 2),
        input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens)
    return resp
