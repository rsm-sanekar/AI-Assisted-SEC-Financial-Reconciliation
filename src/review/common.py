"""Shared pieces of the Streamlit app: one plain-language vocabulary for every page, so a status or a check reads
the same everywhere. Where the data comes from is src/review/source.py."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from src.reference_data import identity_rules


def usd(v) -> str:
    """$394.3B, $612.0M, $0.67: money at a glance."""
    if v is None or (isinstance(v, float) and v != v) or v is pd.NA:
        return ""
    a = abs(v)
    for div, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return f"{'-' if v < 0 else ''}${a / div:,.1f}{suffix}"
    return f"{'-' if v < 0 else ''}${a:,.2f}"


def pct(v) -> str:
    return "" if v is None or v != v else f"{v * 100:.1f}%"


def metric_name(m: str | None) -> str:
    return "" if not m else m.replace("_", " ").capitalize()


STATUS = {
    "match": "Matches XBRL",
    "minor_difference": "Small difference",
    "mismatch": "Doesn't match XBRL",
    "missing_llm": "Model didn't find it",
    "missing_xbrl": "No XBRL value to compare",
    "missing_both": "Not reported by the company",
}

GROUNDING = {
    "cited_row": "The quoted line carries this value",
    "other_row": "Tagged, but on another line",
    "row_value_differs": "The quoted line has a different value",
    "not_tagged": "Not tagged in the filing",
    "no_inline_xbrl": "No tags to check against",
}

CHECK_STATUS = {
    "pass": "Pass",
    "pass_explained": "Pass (gap explained by the company's own tagged items, or clearly trivial)",
    "fail": "Fail",
    "flag": "Worth a look",
    "not_checkable": "Not checkable",
}

REASONS = {
    "low_confidence": "the model wasn't sure",
    "value_differs_from_xbrl": "differs from XBRL beyond rounding",
    "unit_mismatch": "scale looks off (thousands vs millions)",
    "period_mismatch": "a different period than XBRL",
    "no_verified_citation": "the quote wasn't found in the filing",
    "fallback_xbrl_concept": "checked against a broader XBRL concept, not yet shown to fit",
    "ambiguous_xbrl_tag": "checked against a broader XBRL concept, not yet shown to fit",  # name before Dec 2026
    "sign_mismatch": "the sign is the opposite of XBRL's",
    "not_extracted": "the model didn't find a value",
    "omitted_by_model": "the model gave no answer",
    "no_xbrl_to_verify": "no XBRL value to check against",
    "value_not_tagged_in_filing": "the number isn't tagged in the filing",
}

CHECK_CATEGORIES = {
    "identity": ("Accounting identities", "Numbers on one statement must fit together: assets = liabilities + equity, "
                 "parts within totals, revenue - cost of revenue = gross profit."),
    "tie_out": ("Cross-statement tie-outs", "Numbers must agree across statements: net income with the cash flow "
                "statement, operating + investing + financing cash flows with the change in cash, balance sheet cash "
                "with cash flow cash."),
    "sign": ("Sign rules", "Values that can't be negative (revenue, assets, cash, capex) aren't."),
    "period": ("Periods across filings", "This quarter plus earlier quarters (each from its own 10-Q) equals the "
               "year-to-date figure; the full year minus nine months leaves a sensible fourth quarter; amounts paid "
               "year to date only grow."),
    "analytical": ("Year-over-year review", "A change against the same period a year earlier outside the metric's "
                   "usual band is flagged for a person to look at. Not an error."),
    "second_source": ("Earnings release", "The company's own earnings press release, a separate document published "
                      "before the filing, shows the same number as the filed statements."),
    "comparative": ("Restated comparatives", "The prior-year column in this filing still shows what was originally "
                    "reported; if not, the company restated it."),
}


def reasons_text(review_reasons: str | None) -> str:
    """'value_differs_from_xbrl,identity_failed:balance_sheet_balances' -> plain words."""
    if not review_reasons or review_reasons != review_reasons:
        return ""
    out = []
    for r in review_reasons.split(","):
        if r.startswith("identity_failed:"):
            out.append("accounting check failed: " + r.split(":", 1)[1].replace("_", " "))
        elif r.startswith("check_failed:"):
            out.append("value check failed: " + r.split(":", 1)[1].replace("_", " "))
        elif r:
            out.append(REASONS.get(r, r.replace("_", " ")))
    return "; ".join(out)


def intro(text: str) -> None:
    """One line under a page title saying what question the page answers."""
    st.caption(text)


def readable(df):
    """Column names as words and dates without a time, for display."""
    out = df.copy()
    for c in out.select_dtypes("datetime").columns:
        if (out[c].dropna().dt.normalize() == out[c].dropna()).all():
            out[c] = out[c].dt.date
    return out.rename(columns=lambda c: c.replace("_", " ").capitalize().replace("Fcf", "FCF") if c.islower() else c)


def with_categories(df, rule_col: str):
    """Fill a missing check category from the ontology (rows written before categories existed)."""
    if df.empty:
        return df
    cats = {r.name: r.category for r in identity_rules().rules}
    out = df.copy()
    out["category"] = out["category"].fillna(out[rule_col].map(cats)).fillna("identity").astype(str)
    return out
