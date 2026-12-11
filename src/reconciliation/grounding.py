"""Tie an extracted value to the fact the company tagged in its own filing.

The model quotes the printed row it read (label and all columns). The filing's inline XBRL tags each
printed number with a concept, a period and a unit. Matching the two answers questions that a value
comparison alone cannot:

- cited_row          the quoted row is tagged, and a tagged number on it has this value and period.
                     cited_concepts is the concept the company put on that exact line.
- other_row          this value and period are tagged, but on a different row than the one quoted
                     (e.g. the model quoted a table in management's discussion that repeats the number).
- row_value_differs  the quoted row is tagged, but none of its numbers for this period has this value
                     (wrong column, wrong scale, or a sum the model made up).
- not_tagged         neither the value nor the quoted row is tagged anywhere in the filing.
- no_inline_xbrl     the filing has no parsed inline XBRL, so there is no evidence either way.

All matching is deterministic. Nothing here is specific to a company or a metric.
"""
from __future__ import annotations

import re
from datetime import date

from src.extraction.filing_parser import normalize_ws
from src.ingestion.xbrl import months_between

# footnote markers printed after a label: "Total assets (a)", "Revenue (1)", "Net income*"
_FOOTNOTE = re.compile(r"(\s*\(\s*[a-z0-9]{1,2}\s*\)|\*+)+\s*$")


def _cells(text: str | None) -> list[str]:
    return [normalize_ws(c) for c in (text or "").split("|") if normalize_ws(c)]


def _label(s: str) -> str:
    return _FOOTNOTE.sub("", normalize_ws(s)).rstrip(":").strip()


def _contiguous(needle: list[str], hay: list[str]) -> bool:
    n = len(needle)
    return any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def quote_is_row(quote: str | None, row_label: str | None, row_text: str | None) -> bool:
    """True when the quote is this printed row: same label (ignoring footnote markers), and the quoted
    numbers appear in the row in the same order. A quote of the label alone matches on the label."""
    q, r = _cells(quote), _cells(row_text)
    if not q or not r or not row_label:
        return False
    if _label(q[0]) != _label(row_label):
        return False
    label_at = next((i for i, c in enumerate(r) if _label(c) == _label(row_label)), 0)
    q_nums, r_nums = q[1:], r[label_at + 1:]
    return not q_nums or _contiguous(q_nums, r_nums)


def printed_unit(raw_value: float | None, unit_scale: str | None, value: float) -> float:
    """Rounding step of a number read with its printed form and scale: 57.0 in billions -> 1e9 (stored as a
    number, a printed trailing zero is lost, so the step is never narrower than printed), 4.42 in trillions ->
    1e10. Without the printed form, inferred from the dollar value's digits (value_unit)."""
    from src.normalization.financial_normalizer import SCALE
    if raw_value is None or unit_scale not in SCALE:
        return value_unit(value)
    text = repr(abs(float(raw_value)))
    decimals = len(text.split(".")[1].rstrip("0")) if "." in text and "e" not in text else 0
    return SCALE[unit_scale] * 10.0 ** -decimals


def value_unit(value: float) -> float:
    """Rounding step a number was printed with, from its digits: 394,328,000,000 -> 1e6 (in millions).

    Statements print at least four significant digits, so the step is capped there: 1,000 is a thousand
    dollars to the dollar, not "1" in thousands, and a round number can't widen its own tolerance."""
    a = abs(value)
    if a < 1:
        return 1.0
    cap = 10.0 ** max(0, len(str(int(round(a)))) - 4)
    for unit in (1e6, 1e3, 1.0):
        q = a / unit
        if abs(q - round(q)) < 1e-6:
            return min(unit, cap)
    return 1.0


def fact_unit(f: dict) -> float:
    """Rounding step of a tagged fact: from its XBRL decimals ("-6" = millions), else from its digits."""
    d = str(f.get("decimals") or "")
    if d.lstrip("-").isdigit():
        return 10.0 ** -int(d)
    return value_unit(f["value"])


def precision_match(a: float, b: float, unit: float) -> bool:
    """The same printed number: equal to within half a rounding step (anything more is a different number)."""
    return abs(a - b) <= 0.5 * unit


def _same_value(fact: dict, value: float) -> bool:
    # signs are compared by reconciliation against XBRL; here only "is this the printed number"
    # the finer of the two precisions: a value that lost its scale ("7,076" for $7,076 million) must not pass
    return precision_match(abs(fact["value"]), abs(value), min(fact_unit(fact), value_unit(value)))


def same_period(f: dict, period_end: date | None, period_months: int | None, kind: str) -> bool:
    """A tagged fact is for this balance sheet date (instant) or this period (duration, within a month)."""
    if f["period_end"] != period_end:
        return False
    if kind == "instant":
        return bool(f["is_instant"])
    if f["is_instant"]:
        return False
    m = months_between(f["period_start"], f["period_end"])
    return period_months is None or (m is not None and abs(m - period_months) <= 1)


def ground(facts: list[dict] | None, value: float | None, period_end: date | None, period_months: int | None,
           kind: str, quote: str | None) -> dict:
    """Where `value` sits among a filing's tagged facts. `facts`: the filing's non-dimensional USD facts
    (None when the filing has no parsed inline XBRL)."""
    if value is None:
        return {"grounding": None, "cited_concepts": []}
    if facts is None:
        return {"grounding": "no_inline_xbrl", "cited_concepts": []}
    on_row = [f for f in facts if quote_is_row(quote, f["row_label"], f["row_text"])]
    hits = [f for f in facts if same_period(f, period_end, period_months, kind) and _same_value(f, value)]
    cited = [f for f in hits if f in on_row]
    if cited:
        return {"grounding": "cited_row", "cited_concepts": sorted({f["concept"] for f in cited})}
    if hits:
        return {"grounding": "other_row", "cited_concepts": sorted({f["concept"] for f in hits})}
    if on_row:
        return {"grounding": "row_value_differs", "cited_concepts": sorted({f["concept"] for f in on_row})}
    return {"grounding": "not_tagged", "cited_concepts": []}


def tagged_row_label(facts: list[dict] | None, concept: str, value: float | None, period_end: date | None,
                     period_months: int | None, kind: str, quote: str | None = None) -> str | None:
    """Printed label of the row that carries `concept` with this value and period: the quoted row when the
    concept is on it, otherwise the first such row in the filing (statements, notes and breakdowns can
    all repeat a total, so 'first' is only a pointer for the reviewer)."""
    if not facts or value is None:
        return None
    rows = [f for f in facts if f["concept"] == concept and f["row_label"]
            and same_period(f, period_end, period_months, kind) and _same_value(f, value)]
    quoted = [f for f in rows if quote_is_row(quote, f["row_label"], f["row_text"])]
    return (quoted or rows or [{"row_label": None}])[0]["row_label"]


def load_filing_facts(con, accessions: list[str]) -> dict[str, list[dict] | None]:
    """Consolidated (non-dimensional) USD facts per filing, or None for filings without parsed inline XBRL."""
    if not accessions:
        return {}
    ph = ", ".join("?" * len(accessions))
    parsed = {a for (a,) in con.execute(
        f"SELECT accession FROM inline_parse_log WHERE status = 'parsed' AND accession IN ({ph})", accessions).fetchall()}
    out: dict[str, list[dict] | None] = {a: ([] if a in parsed else None) for a in accessions}
    # A dimensional fact in a table counts too when the filing reports the same concept, period and value
    # without dimensions: it is the consolidated figure, printed on that row (some companies tag the current
    # period of a statement with a dimensional context and report the plain fact elsewhere).
    rows = con.execute(f"""
        SELECT i.accession, i.concept, i.period_start, i.period_end, i.is_instant, i.value, i.row_label, i.row_text,
               i.table_index, i.decimals
        FROM inline_facts i
        WHERE i.accession IN ({ph}) AND i.unit = 'USD' AND (NOT i.dimensional OR (i.table_index IS NOT NULL AND EXISTS (
            SELECT 1 FROM inline_facts p
            WHERE p.accession = i.accession AND p.concept = i.concept AND NOT p.dimensional AND p.unit = 'USD'
              AND p.period_end = i.period_end AND p.period_start IS NOT DISTINCT FROM i.period_start
              AND p.value = i.value)))
        ORDER BY i.accession, i.fact_seq""", accessions).fetchall()
    for acc, concept, start, end, inst, value, label, text, table, decimals in rows:
        if out.get(acc) is not None:
            out[acc].append({"concept": concept, "period_start": start, "period_end": end, "is_instant": inst,
                             "value": value, "row_label": label, "row_text": text, "table_index": table,
                             "decimals": decimals})
    return out
