"""Investigation of flagged reconciliation results: rules first, the tool-calling agent only where they run out.

A flagged row whose cause the data already proves (scale, sign, another period, a value the model missed; see
src/agent/rules.py) gets a finding from code, with citations from the database and no model call. The rest go
to the agent, which gathers evidence with read-only tools and returns a cause, a plain-language explanation and
citations. Either way the citations are then checked against the database (src/agent/citations.py); a finding
whose citations don't check out is kept but marked unverified. Nothing here changes a value or a status: a
person makes the final call.

A finding is reused while the row's evidence fingerprint is unchanged, so re-running reconcile with new rules
doesn't pay for the same investigation twice.
"""
from __future__ import annotations

import json
import time

from src.agent.citations import validate_citations
from src.agent.rules import rule_finding
from src.agent.tools import FINDING_TOOL, TOOL_SPECS, run_tool
from src.db import upsert
from src.llm import LLM, tracked_call
from src.logging_utils import get_logger, log

logger = get_logger(__name__)

SYSTEM = """You investigate a reconciliation row that was flagged for human review. It was flagged because the value
extracted from an SEC filing differs from the XBRL fact for the same filing, one side has no value, the XBRL
concept is a broader fallback, an accounting identity across the extracted values failed, or the extraction had
low confidence. Its review_reasons say which.
Work step by step:
1. Read the reconciliation result, including review_reasons, and the metric's definition (get_metric_definition).
   The definition, including what it excludes, is the standard. A number being on the page does not make it
   the metric, and when there is no XBRL fact the definition is the only thing to judge against.
2. Check reporting period and unit/scale on both sides.
3. Read the extracted source evidence and search the filing text around it. The result's grounding field says
   where the extracted value is tagged in the filing's inline XBRL: cited_row (the quoted row carries it, and
   cited_concepts is the concept the company put there), other_row (tagged, but on a different row than quoted),
   row_value_differs (the quoted row is tagged, but not with this value for this period), not_tagged, or
   no_inline_xbrl. xbrl_row_label is the printed row that carries the XBRL fact. Use find_tagged_facts to see
   which concept sits on a line, or what a number is tagged as (including company extension concepts).
   If review_reasons include identity_failed:<rule>, read get_identity_checks: the model's values do not add up
   (for example total assets differ from total liabilities and equity), so at least one of them is wrong.
   Find which one, using XBRL and the filing text.
4. Read the XBRL fact, and the metric history if a restatement is possible.
5. Decide the most likely cause and call report_finding with citations to the filing text and, where an XBRL
   fact exists, to XBRL. Every citation is checked against the database afterwards, so make each one exact:
   filing_text with the chunk_id and a quote copied verbatim from that chunk; xbrl with the concept (for example
   us-gaap:Revenues), period_end, period_start for a duration, and the value. A finding whose citations don't
   check out is shown to the reviewer as unverified. Use value_confirmed only if the source line meets the definition, including its
   exclusions. If the value came from a line the definition excludes (a combined line, a different total, a
   different item), the cause is llm_extraction_error, even when the number itself was read correctly.
   Your explanation must agree with your cause: if you note that the line doesn't fit the definition, do not
   report value_confirmed.
Never do arithmetic in your head beyond reading the precomputed differences. Do not guess: use 'unclear' if evidence is insufficient."""

MAX_TURNS = 8
# room for the model's own reasoning (some models think by default) plus the tool call; only used tokens are billed
AGENT_MAX_TOKENS = 8000


def investigate(con, llm: LLM, run_id: str, reconciliation_id: str) -> dict:
    rec = con.execute("SELECT accession, metric FROM reconciliation_results WHERE reconciliation_id = ?",
                      [reconciliation_id]).fetchone()
    if not rec:
        raise ValueError(f"no reconciliation result {reconciliation_id}")
    accession, metric = rec
    messages = [{"role": "user", "content":
                 f"Investigate reconciliation_id={reconciliation_id} (accession {accession}, metric {metric})."}]
    tools = TOOL_SPECS + [FINDING_TOOL]
    t0, calls, tin, tout = time.perf_counter(), 0, 0, 0
    finding = None

    for turn in range(MAX_TURNS):
        force = turn == MAX_TURNS - 1
        resp = tracked_call(con, llm, run_id, accession, "investigation", max_tokens=AGENT_MAX_TOKENS, system=SYSTEM,
                            tools=tools, messages=messages,
                            tool_choice={"name": "report_finding"} if force else "auto")
        tin += resp.usage.input_tokens
        tout += resp.usage.output_tokens
        messages.append(resp.as_message())
        results = []
        for call in resp.tool_calls:
            calls += 1
            if call.name == "report_finding":
                finding = call.input
                break
            results.append({"role": "tool", "tool_call_id": call.id, "content": run_tool(con, call.name, call.input)})
        if finding:
            break
        if not results:  # model answered in text without tools; ask it to report
            messages.append({"role": "user", "content": "Call report_finding with your conclusion and citations."})
        else:
            messages.extend(results)

    finding = finding or {"cause": "unclear", "explanation": "Agent did not reach a conclusion.", "citations": []}
    return _save(con, reconciliation_id, accession, finding, "agent", calls, tin, tout, time.perf_counter() - t0)


def _save(con, reconciliation_id: str, accession: str, finding: dict, method: str, calls: int = 0, tin: int = 0,
          tout: int = 0, seconds: float = 0.0) -> dict:
    citations = finding.get("citations") or []
    verified, checks = validate_citations(con, accession, citations)
    fp = con.execute("SELECT evidence_fingerprint FROM reconciliation_results WHERE reconciliation_id = ?",
                     [reconciliation_id]).fetchone()
    row = {
        "reconciliation_id": reconciliation_id, "cause": finding["cause"], "explanation": finding["explanation"],
        "citations": json.dumps(citations, default=str), "tool_calls": calls,
        "input_tokens": tin, "output_tokens": tout, "latency_seconds": seconds,
        "method": method, "citations_verified": verified, "citation_checks": json.dumps(checks, default=str),
        "recommended_value": finding.get("recommended_value"), "evidence_fingerprint": fp[0] if fp else None,
    }
    upsert(con, "investigations", [row], ["reconciliation_id"])
    log(logger, "investigation_done", reconciliation_id=reconciliation_id, cause=row["cause"], method=method,
        tool_calls=calls, citations_verified=verified)
    return row


_ROW = """
    SELECT r.reconciliation_id, r.accession, r.metric, r.review_reasons, r.status, r.reason, r.llm_value,
           r.xbrl_value, r.xbrl_row_label, coalesce(r.xbrl_concept, x.xbrl_tag) AS xbrl_tag, x.period_start AS x_start, x.period_end AS x_end,
           e.period_end AS llm_end, e.period_months AS llm_months, e.source_text, e.citation_found, e.chunk_id
    FROM reconciliation_results r
    LEFT JOIN xbrl_facts x ON x.accession = r.accession AND x.metric = r.metric
    LEFT JOIN extracted_facts e ON e.run_id = r.run_id AND e.accession = r.accession AND e.metric = r.metric
    WHERE r.reconciliation_id = ?"""


def investigate_by_rules(con, reconciliation_id: str) -> dict | None:
    """Write a rule finding for the row if its cause is proven; None when the agent is needed."""
    cur = con.execute(_ROW, [reconciliation_id])
    values = cur.fetchone()
    if values is None:
        return None
    row = dict(zip([d[0] for d in cur.description], values))
    finding = rule_finding(con, row)
    return None if finding is None else _save(con, reconciliation_id, row["accession"], finding, "rules")


def pending_investigations(con, run_id: str, limit: int = 50, redo: bool = False) -> list[str]:
    """Rows that need review and have no current investigation, most severe first.

    An investigation is current while the row's evidence fingerprint (values, status, reasons, grounding) is
    the one it was made for; re-running reconcile only makes a row due again if that changed. redo=True
    investigates every flagged row again.
    """
    return [r[0] for r in con.execute(f"""
        SELECT r.reconciliation_id FROM reconciliation_results r
        LEFT JOIN investigations i USING (reconciliation_id)
        WHERE r.run_id = ? AND r.needs_review
          {"" if redo else "AND (i.reconciliation_id IS NULL OR i.evidence_fingerprint IS DISTINCT FROM r.evidence_fingerprint)"}
        ORDER BY CASE r.severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END,
                 r.reconciliation_id
        LIMIT ?""", [run_id, limit]).fetchall()]


def triage(con, ids: list[str]) -> tuple[int, list[str]]:
    """Rule findings for the rows they explain. Returns (rows explained, rows left for the agent)."""
    explained, left = 0, []
    for rid in ids:
        if investigate_by_rules(con, rid):
            explained += 1
        else:
            left.append(rid)
    return explained, left


def investigate_flagged(con, llm: LLM | None, run_id: str, limit: int = 50, redo: bool = False,
                        ids: list[str] | None = None, stats: dict | None = None, llm_factory=None) -> int:
    """Investigate pending rows (see pending_investigations): rules first, then the agent. One failure is
    logged, not fatal. Counts per path go into `stats` when given. With llm_factory, a model client is only
    created if some row is left for the agent."""
    ids = pending_investigations(con, run_id, limit, redo) if ids is None else ids
    by_rules, left = triage(con, ids)
    if left and llm is None and llm_factory is not None:
        llm = llm_factory()
    n = by_rules
    for rid in left:
        try:
            investigate(con, llm, run_id, rid)
            n += 1
        except Exception as e:
            log(logger, "investigation_failed", reconciliation_id=rid, error=str(e)[:300])
    if stats is not None:
        stats.update(by_rules=by_rules, by_agent=n - by_rules, failed=len(ids) - n)
    return n
