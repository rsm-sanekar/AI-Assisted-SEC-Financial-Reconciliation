"""Findings that need no model: causes reconciliation has already proven from the data.

The investigation agent costs a model call per step. When the numbers themselves show the cause, code writes the
finding instead, with citations taken from the database:

    unit_mismatch           the extracted value is the XBRL value times 10^3, 10^6 or 10^9
    sign_error              the same amount with the opposite sign
    wrong_reporting_period  the model's column ends on another date or covers another length than the XBRL fact,
                            or its value is exactly what the company tagged for another period of the same concept
    llm_extraction_error    the company tagged the metric's exact concept for this period, on a line that was in the
                            excerpts the model was given; the model found nothing
    not_in_excerpts         the same, but that line was not in the excerpts: the excerpt selection missed it, so it
                            is not counted against the model

A rule applies only when every reason the row was flagged is explained by that cause (a wrong value also breaks
the identities and checks it takes part in, and isn't tagged anywhere, so those follow from it). Anything else,
such as an unexplained difference, a quote that isn't in the filing, or a broader XBRL concept, goes to the agent.
"""
from __future__ import annotations

from src.config import METRICS
from src.ingestion.xbrl import months_between
from src.extraction.filing_parser import normalize_ws, select_statement_chunks
from src.reconciliation.grounding import fact_unit, value_unit
from src.reconciliation.statements import prefixed

CONSEQUENCES = {"low_confidence", "value_not_tagged_in_filing"}
RULE_REASONS = {
    "unit_mismatch": {"unit_mismatch"},
    "sign_error": {"sign_mismatch"},
    "wrong_reporting_period": {"period_mismatch", "value_differs_from_xbrl"},
    "llm_extraction_error": {"not_extracted", "omitted_by_model"},
}


def _explained(reasons: str | None, allowed: set[str]) -> bool:
    for r in (reasons or "").split(","):
        if r and r not in allowed | CONSEQUENCES and not r.startswith(("identity_failed:", "check_failed:")):
            return False
    return True


def _usd(v: float) -> str:
    return f"${v:,.0f}"


def _xbrl_citation(tag: str, start, end, value) -> dict:
    return {"source": "xbrl", "concept": prefixed(tag), "period_start": str(start) if start else None,
            "period_end": str(end), "value": value}


def _quote_citation(row: dict) -> list[dict]:
    if row["source_text"] and row["citation_found"]:
        return [{"source": "filing_text", "chunk_id": row["chunk_id"], "quote": row["source_text"]}]
    return []


def _other_period(con, row: dict) -> dict | None:
    """A fact of the same concept, for a different period, carrying exactly the model's value."""
    llm, tag = row["llm_value"], row["xbrl_tag"]
    if llm is None or not tag:
        return None
    for start, end, value, decimals in con.execute("""
            SELECT period_start, period_end, value, decimals FROM inline_facts
            WHERE accession = ? AND concept = ? AND NOT dimensional AND unit = 'USD'
            UNION ALL
            SELECT h.period_start, h.period_end, h.value, NULL FROM xbrl_fact_history h JOIN filings f ON f.cik = h.cik
            WHERE f.accession = ? AND h.concept = ? AND h.unit = 'USD' AND h.period_end <= f.period_end""",
            [row["accession"], prefixed(tag), row["accession"], tag]).fetchall():
        if (end, start) == (row["x_end"], row["x_start"]):
            continue
        unit = max(fact_unit({"decimals": decimals, "value": value}), value_unit(llm))
        if abs(value - llm) <= 0.5 * unit:
            return {"period_start": start, "period_end": end, "value": value}
    return None


def _printed_forms(value: float) -> set[str]:
    """How a dollar amount can be printed in a statement table: in ones, thousands, millions or billions."""
    out = set()
    for scale in (1, 1e3, 1e6, 1e9):
        shown = abs(value) / scale
        if shown >= 1 and abs(shown - round(shown)) < 1e-6:
            out.add(f"{round(shown):,}")
    return out


def line_was_shown(con, accession: str, row_label: str | None, value: float) -> bool | None:
    """Whether the printed line (its label with the amount in the same excerpt; the amount alone when the row
    isn't known, as for a filing without inline XBRL) was in the excerpts the extraction model read. The excerpts
    are recomputed from the stored chunks with the same selection. None when the chunks aren't stored."""
    chunks = [{"chunk_id": i, "text": t} for i, t in con.execute(
        "SELECT chunk_id, text FROM filing_chunks WHERE accession = ? ORDER BY chunk_id", [accession]).fetchall()]
    if not chunks:
        return None
    label, forms = normalize_ws(row_label or ""), _printed_forms(value)
    return any(label in normalize_ws(c["text"]) and any(f in c["text"] for f in forms)
               for c in select_statement_chunks(chunks))


def rule_finding(con, row: dict) -> dict | None:
    """A finding for a flagged row whose cause the data proves, or None (the agent decides)."""
    reasons, x, llm, tag = row["review_reasons"], row["xbrl_value"], row["llm_value"], row["xbrl_tag"]
    if x is None or not tag:
        return None
    cite_x = _xbrl_citation(tag, row["x_start"], row["x_end"], x)
    name = row["metric"].replace("_", " ")

    if row["reason"] == "unit_scale_mismatch" and _explained(reasons, RULE_REASONS["unit_mismatch"]):
        ratio = abs(llm / x)
        factor = f"{ratio:,.0f} times" if ratio >= 1 else f"1/{1 / ratio:,.0f} of"
        return {"cause": "unit_mismatch", "recommended_value": x, "citations": [cite_x] + _quote_citation(row),
                "explanation": f"The extracted {name}, {_usd(llm)}, is {factor} the company's XBRL value {_usd(x)} "
                               f"for the same period: the same digits with the table's scale (thousands, millions) "
                               f"applied wrongly."}
    if row["reason"] == "sign_flip" and _explained(reasons, RULE_REASONS["sign_error"]):
        return {"cause": "sign_error", "recommended_value": x, "citations": [cite_x] + _quote_citation(row),
                "explanation": f"The extracted {name}, {_usd(llm)}, has the opposite sign of the company's XBRL value "
                               f"{_usd(x)}; the amount is the same. Parentheses or the line's sign convention were "
                               f"read the wrong way."}
    if _explained(reasons, RULE_REASONS["wrong_reporting_period"]):
        if row["reason"] == "period_mismatch":
            months = months_between(row["x_start"], row["x_end"])
            return {"cause": "wrong_reporting_period", "recommended_value": x,
                    "citations": [cite_x] + _quote_citation(row),
                    "explanation": f"The model reported {name} for the column ending {row['llm_end']}"
                                   + (f" ({row['llm_months']} months)" if row["llm_months"] else "")
                                   + f"; the company's XBRL value {_usd(x)} is for the period ending {row['x_end']}"
                                   + (f" ({months} months)" if months else "") + "."}
        other = _other_period(con, row) if row["reason"] in (
            "material_difference", "immaterial_difference", "clearly_trivial_difference", "value_mismatch") else None
        if other:
            return {"cause": "wrong_reporting_period", "recommended_value": x,
                    "citations": [cite_x, _xbrl_citation(tag, other["period_start"], other["period_end"],
                                                          other["value"])] + _quote_citation(row),
                    "explanation": f"The extracted {name}, {_usd(llm)}, is what the company tagged for the period "
                                   f"ending {other['period_end']}, another column of the same table. For this "
                                   f"filing's period the company reports {_usd(x)}."}
    if (row["status"] == "missing_llm" and tag in METRICS[row["metric"]]["exact_tags"]
            and _explained(reasons, RULE_REASONS["llm_extraction_error"])):
        where = f' on the printed row "{row["xbrl_row_label"]}"' if row["xbrl_row_label"] else ""
        shown = line_was_shown(con, row["accession"], row["xbrl_row_label"], x)
        if shown is None:  # what the model was shown is unknown: the agent looks
            return None
        if not shown:
            return {"cause": "not_in_excerpts", "recommended_value": x, "citations": [cite_x],
                    "explanation": f"The company reports {name} as {_usd(x)} for this period, tagged with the metric's "
                                   f"own concept {tag}{where}. That line was not among the excerpts the model was "
                                   f"given, so the excerpt selection missed it, not the model's reading."}
        return {"cause": "llm_extraction_error", "recommended_value": x, "citations": [cite_x],
                "explanation": f"The company reports {name} as {_usd(x)} for this period, tagged with the metric's own "
                               f"concept {tag}{where}. The model didn't extract it."}
    return None
