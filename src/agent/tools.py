"""Read-only tools the investigation agent can call. Every tool reads the database or the versioned
reference data; none writes."""
from __future__ import annotations

import json

from src.config import DEFINITIONS_VERSION, METRICS
from src.reconciliation.grounding import value_unit
from src.extraction.filing_parser import normalize_ws

TOOL_SPECS = [
    {
        "name": "get_metric_definition",
        "description": "Get the canonical definition of a metric from the versioned reference data: what it means, "
                       "what it excludes, its statement, 10-Q period, sign convention, and exact vs fallback XBRL "
                       "concepts. This is the standard a value is judged against.",
        "parameters": {"type": "object", "properties": {"metric": {"type": "string"}}, "required": ["metric"]},
    },
    {
        "name": "get_reconciliation_result",
        "description": "Get the reconciliation row being investigated: values, differences, status, reason flags.",
        "parameters": {"type": "object", "properties": {"reconciliation_id": {"type": "string"}},
                         "required": ["reconciliation_id"]},
    },
    {
        "name": "get_xbrl_fact",
        "description": "Get the XBRL fact (tag, value, period start/end, fiscal period) for a filing and metric.",
        "parameters": {"type": "object", "properties": {"accession": {"type": "string"}, "metric": {"type": "string"}},
                         "required": ["accession", "metric"]},
    },
    {
        "name": "get_filing_metadata",
        "description": "Get filing metadata: company, form type, filing date, reporting period end, source URL.",
        "parameters": {"type": "object", "properties": {"accession": {"type": "string"}}, "required": ["accession"]},
    },
    {
        "name": "search_filing_text",
        "description": "Case-insensitive search of the filing text. Returns up to 5 snippets with their chunk_id.",
        "parameters": {"type": "object", "properties": {"accession": {"type": "string"}, "query": {"type": "string"}},
                         "required": ["accession", "query"]},
    },
    {
        "name": "get_source_evidence",
        "description": "Get the LLM-extracted value with its verbatim source quote, chunk id and whether the quote was verified in the filing.",
        "parameters": {"type": "object", "properties": {"accession": {"type": "string"}, "metric": {"type": "string"}},
                         "required": ["accession", "metric"]},
    },
    {
        "name": "find_tagged_facts",
        "description": "Search the numbers the company tagged in this filing's inline XBRL (consolidated, no segment "
                       "breakdowns). Filter by concept (e.g. 'us-gaap:Liabilities' or a company extension like "
                       "'jpm:...'), by value in dollars (matches either sign, within rounding), and/or by text in the "
                       "printed row label. Returns concept, period, value and the printed row each fact is on. Use it "
                       "to see which concept sits on a line, or what concept a number is tagged with.",
        "parameters": {"type": "object", "properties": {
            "accession": {"type": "string"},
            "concept": {"type": "string"},
            "value": {"type": "number"},
            "row_label_contains": {"type": "string"}},
            "required": ["accession"]},
    },
    {
        "name": "get_identity_checks",
        "description": "Get the relationship checks for this filing in the run being investigated: accounting identities "
                       "(balance sheet balances, liabilities + equity, components within totals, gross profit) and tie-outs "
                       "to other statements (net income to the cash flow statement, the cash flow statement to the change "
                       "in cash, balance sheet cash to cash flow cash): status, both sides, the difference, and which lines "
                       "were missing. A failed check means at least one value in it is wrong.",
        "parameters": {"type": "object", "properties": {"reconciliation_id": {"type": "string"}},
                       "required": ["reconciliation_id"]},
    },
    {
        "name": "get_value_checks",
        "description": "Get the checks on one extracted value beyond the XBRL comparison: sign rule, whether this quarter "
                       "and the earlier quarters add up to the year-to-date figure, the implied fourth quarter, the change "
                       "against a year earlier, and whether the prior-year column was restated. Each with status, the value "
                       "it was compared with, and an explanation.",
        "parameters": {"type": "object", "properties": {"reconciliation_id": {"type": "string"}},
                       "required": ["reconciliation_id"]},
    },
    {
        "name": "get_metric_history",
        "description": "Get this metric's history for the company: the XBRL value as filed in each ingested filing, and "
                       "the restatement history (every version of a value for a period, which filing first reported "
                       "it, when SEC received it, and whether a later filing changed it).",
        "parameters": {"type": "object", "properties": {"accession": {"type": "string"}, "metric": {"type": "string"}},
                         "required": ["accession", "metric"]},
    },
]

FINDING_TOOL = {
    "name": "report_finding",
    "description": "Report the root cause of the discrepancy once you have enough evidence.",
    "parameters": {
        "type": "object",
        "properties": {
            "cause": {"type": "string", "enum": [
                "wrong_reporting_period", "unit_mismatch", "sign_error", "wrong_company", "table_extraction_error",
                "xbrl_tag_mismatch", "restatement", "llm_extraction_error", "not_in_excerpts", "rounding", "not_reported",
                "value_confirmed", "unclear"]},
            "explanation": {"type": "string", "description": "2-4 sentences, plain language"},
            "citations": {"type": "array", "description": "Each is checked against the database afterwards.",
                          "items": {"type": "object", "properties": {
                "source": {"type": "string", "enum": ["filing_text", "xbrl"]},
                "chunk_id": {"type": ["integer", "null"], "description": "filing_text: the chunk the quote is in"},
                "quote": {"type": ["string", "null"], "description": "filing_text: copied verbatim from that chunk"},
                "concept": {"type": ["string", "null"], "description": "xbrl: e.g. us-gaap:Revenues"},
                "period_start": {"type": ["string", "null"], "description": "xbrl: YYYY-MM-DD, durations only"},
                "period_end": {"type": ["string", "null"], "description": "xbrl: YYYY-MM-DD"},
                "value": {"type": ["number", "null"], "description": "xbrl: the tagged value in dollars"}},
                "required": ["source"]}},
            "recommended_value": {"type": ["number", "null"]},
        },
        "required": ["cause", "explanation", "citations"],
    },
}


MAX_TOOL_RESULT_CHARS = 8000


def _rows(con, sql: str, params: list) -> list[dict]:
    cur = con.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def metric_definition(metric: str) -> dict:
    m = METRICS.get(metric)
    if m is None:
        return {"error": f"unknown metric {metric}"}
    return {"metric": metric, "definitions_version": DEFINITIONS_VERSION, "definition": m["definition"],
            "excludes": m["excludes"], "statement": m["statement"], "period_type": m["kind"],
            "interim_period": m["interim_period"], "sign": m["sign"], "usual_labels": m["synonyms"],
            "exact_xbrl_concepts": m["exact_tags"],
            "fallback_xbrl_concepts": [t for t in m["tags"] if t not in m["exact_tags"]]}


def find_tagged_facts(con, accession: str, concept: str | None = None, value: float | None = None,
                      row_label_contains: str | None = None, limit: int = 25) -> list[dict] | dict:
    if not (concept or value is not None or row_label_contains):
        return {"error": "give at least one of concept, value, row_label_contains"}
    sql = ["""SELECT concept, period_start, period_end, is_instant, value, row_label, row_text, table_index
              FROM inline_facts WHERE accession = ? AND NOT dimensional AND unit = 'USD'"""]
    params: list = [accession]
    if concept:
        sql.append("AND lower(concept) = lower(?)")
        params.append(concept)
    if value is not None:
        sql.append("AND abs(abs(value) - abs(?)) <= ?")  # the same printed number, to its rounding
        params += [value, 2 * value_unit(value)]
    if row_label_contains:
        sql.append("AND row_label ILIKE ?")
        params.append(f"%{row_label_contains}%")
    sql.append(f"ORDER BY fact_seq LIMIT {int(limit)}")
    rows = _rows(con, " ".join(sql), params)
    if not rows and not con.execute("SELECT 1 FROM inline_parse_log WHERE accession = ? AND status = 'parsed'",
                                    [accession]).fetchone():
        return {"error": "no parsed inline XBRL for this filing"}
    return rows


def run_tool(con, name: str, args: dict) -> str:
    if name == "get_metric_definition":
        out = metric_definition(args["metric"])
    elif name == "get_reconciliation_result":
        out = _rows(con, "SELECT * FROM reconciliation_results WHERE reconciliation_id = ?", [args["reconciliation_id"]])
    elif name == "get_xbrl_fact":
        out = _rows(con, "SELECT * FROM xbrl_facts WHERE accession = ? AND metric = ?", [args["accession"], args["metric"]])
    elif name == "get_filing_metadata":
        out = _rows(con, "SELECT f.*, c.name, c.sic_description AS industry FROM filings f LEFT JOIN companies c ON c.ticker = f.ticker WHERE accession = ?", [args["accession"]])
    elif name == "search_filing_text":
        q = normalize_ws(args["query"])
        out = []
        for chunk_id, text in con.execute(
                "SELECT chunk_id, text FROM filing_chunks WHERE accession = ? ORDER BY chunk_id", [args["accession"]]).fetchall():
            t = normalize_ws(text)
            i = t.find(q)
            while i != -1 and len(out) < 5:
                out.append({"chunk_id": chunk_id, "snippet": t[max(0, i - 200): i + 300]})
                i = t.find(q, i + len(q))
            if len(out) >= 5:
                break
    elif name == "get_source_evidence":
        out = _rows(con, """SELECT value, raw_value, unit_scale, period_end, period_months, source_text, chunk_id,
                                   citation_found, confidence FROM extracted_facts
                            WHERE accession = ? AND metric = ? ORDER BY extracted_at DESC LIMIT 1""",
                    [args["accession"], args["metric"]])
    elif name == "get_identity_checks":
        out = _rows(con, """SELECT i.rule, i.category, i.kind, i.severity, i.status, i.lhs_value, i.rhs_value, i.difference,
                                   i.missing_metrics, i.explanation, i.rules_version
                            FROM identity_checks i JOIN reconciliation_results r
                              ON r.run_id = i.run_id AND r.accession = i.accession
                            WHERE r.reconciliation_id = ? ORDER BY i.rule""", [args["reconciliation_id"]])
    elif name == "get_value_checks":
        out = _rows(con, """SELECT v.category, v.check_name, v.severity, v.status, v.value, v.expected, v.difference,
                                   v.explanation, v.ontology_version
                            FROM validation_results v JOIN reconciliation_results r
                              ON r.run_id = v.run_id AND r.accession = v.accession AND r.metric = v.metric
                            WHERE r.reconciliation_id = ? ORDER BY v.category, v.check_name""",
                    [args["reconciliation_id"]])
    elif name == "find_tagged_facts":
        out = find_tagged_facts(con, args["accession"], args.get("concept"), args.get("value"),
                                args.get("row_label_contains"))
    elif name == "get_metric_history":
        as_filed = _rows(con, """SELECT x.accession, x.form_type, x.period_start, x.period_end, x.value, x.xbrl_tag
                                 FROM xbrl_facts x WHERE x.metric = ? AND x.cik =
                                   (SELECT cik FROM filings WHERE accession = ?) ORDER BY x.period_end""",
                         [args["metric"], args["accession"]])
        concepts = METRICS.get(args["metric"], {}).get("tags", [])
        versions = _rows(con, """SELECT concept, period_start, period_end, value, previous_value, change_type,
                                        first_accession, valid_from, valid_to, is_current
                                 FROM xbrl_fact_history
                                 WHERE cik = (SELECT cik FROM filings WHERE accession = ?) AND list_contains(?, concept)
                                   AND removed_from_source_at IS NULL
                                   AND (period_start, period_end) IN (
                                       SELECT DISTINCT period_start, period_end FROM xbrl_fact_history
                                       WHERE cik = (SELECT cik FROM filings WHERE accession = ?)
                                         AND list_contains(?, concept) AND change_type = 'revision'
                                       UNION SELECT period_start, period_end FROM xbrl_facts WHERE accession = ? AND metric = ?)
                                 ORDER BY period_end DESC, concept, valid_from LIMIT 40""",
                         [args["accession"], concepts, args["accession"], concepts, args["accession"], args["metric"]])
        out = {"as_filed_in_ingested_filings": as_filed, "restatement_history": versions}
    else:
        out = {"error": f"unknown tool {name}"}
    return fit_json(out)


def fit_json(out, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    """Serialize a tool result within `limit` characters without breaking the JSON: long lists keep their
    first rows and say how many were dropped. The model must never get a cut-off string it can't parse."""
    text = json.dumps(out, default=str)
    if len(text) <= limit:
        return text

    def shrink(obj, keep: int):
        if isinstance(obj, list) and len(obj) > keep:
            return {"rows": obj[:keep], "rows_omitted": len(obj) - keep, "note": "result shortened to fit"}
        if isinstance(obj, dict):
            return {k: shrink(v, keep) for k, v in obj.items()}
        return obj

    keep = max(len(v) if isinstance(v, list) else 0 for v in (out.values() if isinstance(out, dict) else [out]))
    while keep > 0:
        keep //= 2
        text = json.dumps(shrink(out, keep), default=str)
        if len(text) <= limit:
            return text
    return json.dumps({"error": "result too large to return; narrow the request"})
