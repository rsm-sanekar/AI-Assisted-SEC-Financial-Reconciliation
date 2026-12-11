"""Check that a finding's citations are real, against the database, after the finding is written.

A citation the agent (or a rule) gives must be something code can look up:
    filing_text   {"source": "filing_text", "chunk_id": 3, "quote": "Total revenues | 97,690 | 96,773"}
                  the quote must appear in that chunk of this filing (or, without a chunk_id, in the filing)
    xbrl          {"source": "xbrl", "concept": "us-gaap:Revenues", "period_end": "2025-12-31",
                   "period_start": "2025-01-01", "value": 97690000000}
                  the concept must be tagged in this filing (or the company's XBRL history) for that period,
                  with that value when one is given
A finding is verified only when it cites something and every citation checks out. One that doesn't is kept, so
the reviewer sees what the agent claimed, but it is marked unverified.
"""
from __future__ import annotations

from datetime import date

from src.extraction.filing_parser import quote_in_text
from src.reconciliation.grounding import value_unit


def _date(v):
    if v in (None, ""):
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return "invalid"


def _concept(c: str | None) -> str | None:
    c = (c or "").strip()
    return None if not c else c if ":" in c else f"us-gaap:{c}"


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= 2 * max(value_unit(a), value_unit(b), 1)


def check_filing_text(con, accession: str, c: dict) -> dict:
    quote = (c.get("quote") or "").strip()
    if not quote:
        return {"valid": False, "why": "no quote to check" + (" (free-text reference only)" if c.get("reference") else "")}
    chunk_id = c.get("chunk_id")
    if chunk_id is not None:
        row = con.execute("SELECT text FROM filing_chunks WHERE accession = ? AND chunk_id = ?",
                          [accession, int(chunk_id)]).fetchone()
        if row is None:
            return {"valid": False, "why": f"chunk {chunk_id} doesn't exist in this filing"}
        if quote_in_text(quote, row[0]):
            return {"valid": True, "why": f"quote found in chunk {chunk_id}"}
    texts = [t for (t,) in con.execute("SELECT text FROM filing_chunks WHERE accession = ? ORDER BY chunk_id",
                                       [accession]).fetchall()]
    if any(quote_in_text(quote, t) for t in texts):
        return {"valid": chunk_id is None, "why": "quote found in the filing" +
                ("" if chunk_id is None else f", but not in chunk {chunk_id}")}
    return {"valid": False, "why": "quote not found in the filing"}


def check_xbrl(con, accession: str, c: dict) -> dict:
    concept, end, start = _concept(c.get("concept")), _date(c.get("period_end")), _date(c.get("period_start"))
    if not concept or end is None:
        return {"valid": False, "why": "an XBRL citation needs a concept and a period_end"}
    if "invalid" in (end, start):
        return {"valid": False, "why": "unreadable date"}
    value = c.get("value")
    candidates = con.execute("""
        SELECT value, period_start FROM inline_facts
        WHERE accession = ? AND concept = ? AND period_end = ? AND NOT dimensional
        UNION ALL
        SELECT value, period_start FROM xbrl_facts WHERE accession = ? AND 'us-gaap:' || xbrl_tag = ? AND period_end = ?
        UNION ALL
        SELECT h.value, h.period_start FROM xbrl_fact_history h JOIN filings f ON f.cik = h.cik
        WHERE f.accession = ? AND h.concept = ? AND h.period_end = ? AND h.unit = 'USD'
    """, [accession, concept, end, accession, concept, end, accession, concept.split(":", 1)[1], end]).fetchall()
    if start is not None:
        candidates = [r for r in candidates if r[1] is None or r[1] == start]
    if not candidates:
        return {"valid": False, "why": f"{concept} has no fact for the period ending {end}"}
    if value is None:
        return {"valid": True, "why": f"{concept} is tagged for the period ending {end}"}
    try:
        v = float(value)
    except (TypeError, ValueError):
        return {"valid": False, "why": "unreadable value"}
    if any(r[0] is not None and _close(v, r[0]) for r in candidates):
        return {"valid": True, "why": f"{concept} = {v:,.0f} for the period ending {end}"}
    return {"valid": False, "why": f"{concept} for the period ending {end} is {candidates[0][0]:,.0f}, not {v:,.0f}"}


def validate_citations(con, accession: str, citations: list[dict]) -> tuple[bool, list[dict]]:
    """(verified, one check per citation)."""
    checks = []
    for c in citations or []:
        src = c.get("source")
        if src == "filing_text":
            r = check_filing_text(con, accession, c)
        elif src == "xbrl":
            r = check_xbrl(con, accession, c)
        else:
            r = {"valid": False, "why": f"unknown source {src!r}"}
        checks.append({**c, **r})
    return bool(checks) and all(c["valid"] for c in checks), checks
