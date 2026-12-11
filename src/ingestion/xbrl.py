"""Select the XBRL Company Facts value that corresponds to one filing + metric.

Deterministic rules (no LLM):
- Fact must be reported in the same filing (accession number match) and in USD.
- Balance-sheet ("instant") metrics: fact end date == filing period end.
- Income/cash-flow ("duration") metrics: fact end date == filing period end, and
  for 10-K the duration is ~12 months; for 10-Q it follows the metric's interim_period in
  reference_data/metrics.yaml (quarter, or year-to-date worked out from the fiscal period).
"""
from __future__ import annotations

from datetime import date

from src.config import METRICS


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def months_between(start: date | None, end: date | None) -> int | None:
    if not start or not end:
        return None
    days = (end - start).days + 1
    return max(1, round(days / 30.44))


def ytd_months(fiscal_period: str | None) -> int | None:
    """Months from the start of the fiscal year to the end of a fiscal quarter: 'Q3' -> 9."""
    if fiscal_period and len(fiscal_period) == 2 and fiscal_period[0] == "Q" and fiscal_period[1] in "123":
        return 3 * int(fiscal_period[1])
    return None


def select_fact(company_facts: dict, metric: str, accession: str, period_end: date, form_type: str,
                tags: list[str] | None = None) -> dict | None:
    spec = METRICS[metric]
    us_gaap = company_facts.get("facts", {}).get("us-gaap", {})
    for tag in tags or spec["tags"]:
        units = us_gaap.get(tag, {}).get("units", {})
        facts = units.get("USD", [])
        candidates = []
        for f in facts:
            if f.get("accn") != accession:
                continue
            end = _d(f.get("end"))
            if end != period_end:
                continue
            start = _d(f.get("start"))
            if spec["kind"] == "instant":
                if start is not None:
                    continue
                candidates.append((0, f, None))
            else:
                if start is None:
                    continue
                m = months_between(start, end)
                if form_type == "10-K":
                    if m and 11 <= m <= 13:
                        candidates.append((0, f, m))
                elif spec["interim_period"] == "quarter":  # 10-Q, three months ended
                    if m and 2 <= m <= 4:
                        candidates.append((0, f, m))
                else:  # 10-Q, year to date: Q1 -> 3 months, Q2 -> 6, Q3 -> 9 (never a trailing 12 months)
                    want = ytd_months(f.get("fp"))
                    if want and m and abs(m - want) <= 1:
                        candidates.append((0, f, m))
                    elif not want and m and 2 <= m <= 11:  # fiscal period unknown: longest span under a year
                        candidates.append((1, f, m))
        if candidates:
            candidates.sort(key=lambda c: (c[0], -(c[2] or 0)))
            _, f, m = candidates[0]
            return {
                "xbrl_tag": tag,
                "unit": "USD",
                "value": float(f["val"]),
                "period_start": _d(f.get("start")),
                "period_end": _d(f.get("end")),
                "period_months": m,
                "fiscal_year": f.get("fy"),
                "fiscal_period": f.get("fp"),
                "form_type": f.get("form"),
            }
    return None
