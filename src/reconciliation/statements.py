"""Which tagged figure a value is compared with: the one on the face of the primary statement.

A filing tags the same concept in many places: the statements, the notes, segment and quarterly tables. A
metric here is the figure on the face of its statement, so the comparison figure is chosen in this order:

  1. the concept the company tagged on the very statement row the model quoted, if it is one of the metric's
     concepts (a company's own line, read by the model and tagged by the company, is the like-for-like figure)
  2. the metric's concepts in order of preference, where they appear on the statement
  3. when none of them is on the statement, a company's own (extension) concept on the quoted statement row:
     some companies tag their statement lines with concepts of their own (Chevron's cash line)
  4. otherwise none on the face: the figure exists only in the notes (an insurer's inventory, trade
     receivables broken out in a credit-risk note), and the metric is not presented on the statement

The primary statements are found from the filing's own tags, not from titles: the first table holding each
statement's anchor totals (total assets for the balance sheet, net income for the income statement, operating
cash flow for the cash flow statement). Statements come before the notes in a filing, so the first such table
is the statement itself. Net income also opens the cash flow statement (Amazon presents that statement first),
so the income statement is the first table with net income that is not the cash flow statement or the
balance sheet; and a small summary table that repeats a total (a liquidity table in the MD&A carrying operating
cash flow) is not a statement, so a statement table carries at least MIN_STATEMENT_LINES tagged lines.
Each anchor group is a set of alternatives (a company tags its net income with one
of them); a group's table is the earliest in which any of them appears.
"""
from __future__ import annotations

from datetime import date

from src.config import METRICS
from src.reconciliation.grounding import _same_value, quote_is_row, same_period

ANCHORS = {  # statement -> anchor groups (a balance sheet can be split into two tables)
    "balance_sheet": [("us-gaap:Assets",), ("us-gaap:LiabilitiesAndStockholdersEquity",)],
    "income_statement": [("us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss",
                          "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest")],
    "cash_flow_statement": [("us-gaap:NetCashProvidedByUsedInOperatingActivities",
                             "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")],
}


MIN_STATEMENT_LINES = 8


def statement_tables(facts: list[dict] | None) -> dict[str, set[int]]:
    """statement -> table indexes that hold it: the first table carrying each of its anchor totals (a balance
    sheet can be split into an assets table and a liabilities-and-equity table)."""
    out: dict[str, set[int]] = {s: set() for s in ANCHORS}
    if not facts:
        return out
    by_table: dict[int, set[str]] = {}
    for f in facts:
        if f.get("table_index") is not None:
            by_table.setdefault(f["table_index"], set()).add(f["concept"])
    taken: set[int] = set()
    for statement in ("cash_flow_statement", "balance_sheet", "income_statement"):
        for group in ANCHORS[statement]:
            tables = [t for t, concepts in by_table.items()
                      if concepts & set(group) and t not in taken and len(concepts) >= MIN_STATEMENT_LINES]
            if tables:
                out[statement].add(min(tables))
        taken |= out[statement]
    return out


def short_tag(concept: str) -> str:
    """Concept as stored in xbrl_tag: us-gaap concepts without their prefix, a company's own with it."""
    return concept.split(":", 1)[1] if concept.startswith("us-gaap:") else concept


def prefixed(tag: str) -> str:
    return tag if ":" in tag else f"us-gaap:{tag}"


def allowed_concepts(metric: str) -> list[str]:
    """The metric's concepts, exact ones first, as prefixed names."""
    return [f"us-gaap:{c}" for c in METRICS[metric]["tags"]]


def face_fact(facts: list[dict] | None, metric: str, period_end: date | None, months: int | None,
              quote: str | None = None, model_value: float | None = None,
              tables: dict[str, set[int]] | None = None) -> tuple[dict | None, str]:
    """(fact, basis) for the comparison figure on the face of the metric's statement.

    basis: 'quoted_row' (step 1), 'statement' (step 2), 'quoted_row_extension' (step 3), 'notes_only' (tagged,
    but not on the statement),
    'no_statement' (the filing's statement tables weren't found), or 'no_inline_xbrl'."""
    if facts is None:
        return None, "no_inline_xbrl"
    kind = METRICS[metric]["kind"]
    tables = tables if tables is not None else statement_tables(facts)
    on_face = tables.get(METRICS[metric]["statement"]) or set()
    if not on_face:
        return None, "no_statement"
    allowed = allowed_concepts(metric)
    period = [f for f in facts if f.get("table_index") in on_face and same_period(f, period_end, months, kind)]
    face = [f for f in period if f["concept"] in allowed]
    quoted = ([f for f in period if quote_is_row(quote, f["row_label"], f["row_text"]) and _same_value(f, model_value)]
              if quote and model_value is not None else [])
    if [f for f in quoted if f in face]:
        return min((f for f in quoted if f in face), key=lambda f: allowed.index(f["concept"])), "quoted_row"
    if face:
        return min(face, key=lambda f: allowed.index(f["concept"])), "statement"
    extension = [f for f in quoted if not f["concept"].startswith("us-gaap:")]
    if extension:
        return extension[0], "quoted_row_extension"
    tagged = any(f["concept"] in allowed and same_period(f, period_end, months, kind) for f in facts)
    return None, "notes_only" if tagged else "not_tagged"
