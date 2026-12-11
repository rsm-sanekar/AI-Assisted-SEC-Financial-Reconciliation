"""Find which XBRL tags a company actually used for metrics we couldn't match.

For every (company, metric) with no xbrl_facts row, look in that company's companyfacts JSON for
us-gaap USD facts reported in the same filing, for the filing's own period, whose tag name looks
like the metric. The output is a short list to review by hand before adding a tag to config.METRICS.
Nothing is added automatically: a tag that sounds right can still mean something else.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date

from src.config import METRIC_NAMES, METRICS, RAW_DIR
from src.ingestion.xbrl import months_between

# substrings that suggest a tag is about the metric
HINTS = {
    "revenue": ["Revenue", "Sales"],
    "net_income": ["NetIncome", "ProfitLoss"],
    "operating_income": ["OperatingIncome", "OperatingProfit"],
    "total_assets": ["Assets"],
    "total_liabilities": ["Liabilities"],
    "cash_and_equivalents": ["Cash"],
    "inventory": ["Inventor"],
    "accounts_receivable": ["Receivable"],
    "operating_cash_flow": ["OperatingActivities"],
    "capital_expenditures": ["PaymentsToAcquire", "CapitalExpenditure"],
}


def _d(s):
    return date.fromisoformat(s) if s else None


def candidate_tags(company_facts: dict, metric: str, accession: str, period_end: date, form_type: str) -> list[dict]:
    kind = METRICS[metric]["kind"]
    out = []
    for tag, body in company_facts.get("facts", {}).get("us-gaap", {}).items():
        if not any(h.lower() in tag.lower() for h in HINTS[metric]):
            continue
        for f in body.get("units", {}).get("USD", []):
            if f.get("accn") != accession or _d(f.get("end")) != period_end:
                continue
            start = _d(f.get("start"))
            if kind == "instant" and start is not None:
                continue
            if kind == "duration":
                m = months_between(start, period_end)
                if m is None or (form_type == "10-K" and not 11 <= m <= 13):
                    continue
            out.append({"tag": tag, "value": f["val"]})
            break
    return sorted(out, key=lambda c: c["tag"])


def xbrl_gaps(con, tickers: list[str] | None = None) -> list[dict]:
    """One row per (ticker, metric) that is missing in at least one filing, with candidate tags."""
    sql = """
        SELECT f.ticker, f.accession, f.form_type, f.period_end, m.metric, f.cik
        FROM filings f CROSS JOIN (SELECT unnest(?) AS metric) m
        LEFT JOIN xbrl_facts x ON x.accession = f.accession AND x.metric = m.metric
        WHERE x.metric IS NULL
    """
    params: list = [METRIC_NAMES]
    if tickers:
        sql += " AND list_contains(?, f.ticker)"
        params.append([t.upper() for t in tickers])
    gaps = con.execute(sql + " ORDER BY 1, 5, 3", params).fetchall()

    facts_cache: dict[tuple, dict] = {}
    grouped: dict[tuple, dict] = defaultdict(lambda: {"filings_missing": 0, "candidates": {}})
    for ticker, acc, form, period_end, metric, cik in gaps:
        key = (ticker, cik)
        if key not in facts_cache:
            path = RAW_DIR / f"{ticker}_{cik}_companyfacts.json"
            facts_cache[key] = json.loads(path.read_text()) if path.exists() else {}
        g = grouped[(ticker, metric)]
        g["filings_missing"] += 1
        for c in candidate_tags(facts_cache[key], metric, acc, period_end, form):
            g["candidates"].setdefault(c["tag"], c["value"])
    return [{"ticker": t, "metric": m, "filings_missing": g["filings_missing"],
             "candidate_tags": [f"{tag}={val:,.0f}" for tag, val in list(g["candidates"].items())[:6]]}
            for (t, m), g in sorted(grouped.items())]


def format_gaps(rows: list[dict]) -> str:
    """Two groups, decided only from the data, so it works for any company:
    - similar tags found in the filing: a person decides whether one of them is the metric
    - nothing similar in the filing: the company most likely doesn't report that line
    """
    review = [r for r in rows if r["candidate_tags"]]
    absent = [r for r in rows if not r["candidate_tags"]]
    lines = ["Similar tags found, review whether one is the metric:"] if review else []
    for r in review:
        lines.append(f"  {r['ticker']:<6} {r['metric']:<22} missing in {r['filings_missing']}: {'; '.join(r['candidate_tags'])}")
    if absent:
        lines.append("\nNothing similar in the filing, most likely not reported:")
        lines.append("  " + ", ".join(f"{r['ticker']}.{r['metric']}" for r in absent))
    return "\n".join(lines) if lines else "No XBRL gaps."
