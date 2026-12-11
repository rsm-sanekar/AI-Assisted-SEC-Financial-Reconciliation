"""Checks on each extracted value beyond the XBRL comparison, the way a financial data team validates a number
before publishing it. Rules and thresholds come from reference_data/ontology.yaml.

  sign         a metric that can't be negative isn't (like XBRL US DQC_0015)
  period       the value fits the company's other filings:
                 quarterly_additivity    this quarter + the earlier quarters of the fiscal year (each from its
                                         own 10-Q) = the year-to-date figure in this filing
                 implied_fourth_quarter  full year - nine months year to date leaves a fourth quarter that
                                         respects the sign rule
                 cumulative_ytd_grows    an amount paid year to date can't shrink from one quarter to the next
  analytical   the change against the same period a year earlier is within the metric's usual band
               (a flag for a person to look, not an error)
  comparative  the prior-year column in this filing still shows what was originally reported; if not, the
               company restated it (a flag, with both values)
  second_source  the company's earnings release (a separate document, published before the filing) shows the
               same number as the filed statements (a flag when it doesn't; see src/ingestion/earnings_release.py)

Everything reads the company's own XBRL: the history of every tracked value (xbrl_fact_history, current and
original versions) and the facts tagged in this filing. Values are compared at the printed precision.
Statuses: pass | fail | flag | not_checkable. A failed error-severity check sends the value to review.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from src.config import METRICS
from src.db import upsert
from src.ingestion.xbrl import months_between
from src.reconciliation.grounding import fact_unit, printed_unit, value_unit
from src.reconciliation.statements import prefixed
from src.reference_data import ontology

YEAR = timedelta(days=365)
DATE_SLACK = timedelta(days=10)  # fiscal years end on a weekday: 52/53-week years move the date a few days


def _near(a: date | None, b: date | None, slack: timedelta = DATE_SLACK) -> bool:
    return a is not None and b is not None and abs(a - b) <= slack


def _months(start, end) -> int | None:
    return months_between(start, end)


def _close(a: float, b: float, unit: float, n: int = 2) -> bool:
    return abs(a - b) <= max(2, n) * unit


def _history(con, keys: set[tuple[str, str]]) -> tuple[dict, dict]:
    """(cik, concept) -> current versions, and -> original versions: lists of (start, end, value, accession)."""
    current: dict = {}
    original: dict = {}
    if not keys:
        return current, original
    ciks = sorted({k[0] for k in keys})
    rows = con.execute(f"""
        SELECT cik, concept, period_start, period_end, value, first_accession, is_current, change_type, valid_from
        FROM xbrl_fact_history
        WHERE unit = 'USD' AND removed_from_source_at IS NULL AND cik IN ({', '.join('?' * len(ciks))})
        ORDER BY valid_from""", ciks).fetchall()
    for cik, concept, start, end, value, acc, is_current, change, _ in rows:
        if (cik, concept) not in keys:
            continue
        if is_current:
            current.setdefault((cik, concept), []).append((start, end, value, acc))
        if change == "original":
            original.setdefault((cik, concept), []).append((start, end, value, acc))
    return current, original


def _find(versions: list, start: date | None, end: date, months: int | None) -> tuple | None:
    """The version for a period: same end (within slack), and for a duration the same length."""
    for v in versions:
        if not _near(v[1], end):
            continue
        if months is None and v[0] is None:
            return v
        if months is not None and v[0] is not None:
            m = _months(v[0], v[1])
            if m is not None and abs(m - months) <= 1 and (start is None or _near(v[0], start, timedelta(days=20))):
                return v
    return None


def _fact(facts: list[dict], concept: str, end: date, months: int | None, kind: str) -> dict | None:
    """The filing's tagged fact for a concept and period (end within a few days, same length)."""
    for f in facts:
        if f["concept"] != prefixed(concept) or not _near(f["period_end"], end):
            continue
        if kind == "instant" and f["is_instant"]:
            return f
        if kind == "duration" and not f["is_instant"]:
            m = _months(f["period_start"], f["period_end"])
            if m is not None and months is not None and abs(m - months) <= 1:
                return f
    return None


def prior_periods_recast(values: list[dict], original: dict, facts: list[dict] | None) -> list[str]:
    """Metrics whose prior-year figure in this filing differs from what was originally reported: the company
    recast earlier periods (a spin-off or other discontinued operations, a restatement, a change in
    accounting). values: this filing's extracted values with cik, concept, period_end, period_months, metric."""
    if not facts:
        return []
    out = []
    for x in values:
        concept, kind = x.get("concept"), METRICS[x["metric"]]["kind"]
        if not concept or x["period_end"] is None:
            continue
        shown = _fact(facts, concept, x["period_end"] - YEAR, x["period_months"], kind)
        if shown is None:
            continue
        orig = _find(original.get((x["cik"], concept), []), shown["period_start"], shown["period_end"],
                     None if kind == "instant" else _months(shown["period_start"], shown["period_end"]))
        if orig is not None and abs(shown["value"] - orig[2]) > 0.5 * max(fact_unit(shown), 1.0):
            out.append(x["metric"])
    return out


# a recast of a statement's headline figure means the whole statement changed basis (discontinued operations,
# a restatement); a recast of one line only affects that line
BASIS_ANCHORS = {"revenue", "net_income", "total_assets"}


def _recast_applies(metric: str, recast: list[str] | None) -> list[str]:
    recast = recast or []
    return recast if metric in recast or BASIS_ANCHORS & set(recast) else []


def check_value(x: dict, current: list, original: list, facts: list[dict] | None,
                recast: list[str] | None = None) -> list[dict]:
    """All checks for one extracted value. x: metric, value, period_end, period_months, form_type, concept
    (the company's XBRL concept for it), fy_start (the XBRL period start of the filing's figure)."""
    rules = ontology()
    mr = rules.metrics.get(x["metric"])
    kind = METRICS[x["metric"]]["kind"]
    interim = METRICS[x["metric"]].get("interim_period")
    v, end, months = x["value"], x["period_end"], x["period_months"]
    unit = value_unit(v)
    out = []

    def add(category, name, severity, status, expected=None, explanation=None):
        out.append({"category": category, "check_name": name, "severity": severity, "status": status,
                    "value": v, "expected": expected,
                    "difference": None if expected is None else v - expected,
                    "tolerance": 2 * unit, "explanation": explanation})

    # sign
    if mr and mr.non_negative:
        add("sign", "non_negative", "error", "fail" if v < -0.5 * unit else "pass",
            explanation="a negative value for a metric that can't be negative" if v < -0.5 * unit else None)

    concept = x.get("concept")
    is_10q = (x.get("form_type") or "").startswith("10-Q")
    is_10k = (x.get("form_type") or "").startswith("10-K")
    # figures from different filings only add up on the same basis: when this filing shows its earlier periods
    # differently from how they were first reported, earlier filings' figures are on another basis
    recast = _recast_applies(x["metric"], recast)
    if recast:
        why = (f"prior periods recast in this filing ({', '.join(m.replace('_', ' ') for m in recast[:3])} "
               "differ from what was first reported), so earlier filings' figures are on another basis")
        for name, applies in (("quarterly_additivity", rules.periods.quarterly_additivity and interim == "quarter"
                               and is_10q and kind == "duration"),
                              ("implied_fourth_quarter", rules.periods.implied_fourth_quarter and is_10k
                               and kind == "duration" and bool(mr and mr.non_negative)),
                              ("cumulative_ytd_grows", rules.periods.cumulative_ytd_grows and bool(mr and mr.cumulative)
                               and is_10q)):
            if applies:
                add("period", name, "error", "not_checkable", explanation=why)

    # period: quarters add up to this filing's year-to-date figure
    if not recast and rules.periods.quarterly_additivity and kind == "duration" and interim == "quarter" and is_10q and concept \
            and months is not None and abs(months - 3) <= 1 and facts:
        ytd = next((f for f in facts if f["concept"] == f"us-gaap:{concept}" and not f["is_instant"]
                    and f["period_end"] == end and (_months(f["period_start"], f["period_end"]) or 0) >= 5), None)
        if ytd is not None:  # Q1 has no year to date beyond the quarter
            fy_start = ytd["period_start"]
            ytd_m = _months(fy_start, end)
            quarter_start = end - timedelta(days=95)
            earlier = sorted({(s, e): val for s, e, val, _ in current
                              if s is not None and e is not None and s >= fy_start - timedelta(days=5)
                              and e < quarter_start + timedelta(days=10) and abs((_months(s, e) or 0) - 3) <= 1
                              }.items())
            needed = round(ytd_m / 3) - 1
            if len(earlier) < needed:
                add("period", "quarterly_additivity", "error", "not_checkable",
                    explanation=f"{needed} earlier quarter(s) of this fiscal year not in the company's XBRL history")
            else:
                total = v + sum(val for _, val in earlier[-needed:])
                ok = _close(total, ytd["value"], max(unit, fact_unit(ytd)), needed + 2)
                add("period", "quarterly_additivity", "error", "pass" if ok else "fail", ytd["value"],
                    None if ok else f"this quarter plus the {needed} earlier quarter(s) = {total:,.0f}, "
                                    f"but the filing's {ytd_m}-month figure is {ytd['value']:,.0f}")

    fy_start = x.get("fy_start")
    # period: full year minus nine months year to date (from the Q3 10-Q) leaves a sensible fourth quarter
    if not recast and rules.periods.implied_fourth_quarter and kind == "duration" and is_10k and mr and mr.non_negative \
            and fy_start and months is not None and abs(months - 12) <= 1:
        nine = next((val for s, e, val, _ in current if s is not None and _near(s, fy_start, timedelta(days=5))
                     and abs((_months(s, e) or 0) - 9) <= 1), None)
        if nine is not None:
            q4 = v - nine
            ok = q4 >= -2 * unit
            add("period", "implied_fourth_quarter", "error", "pass" if ok else "fail", nine,
                f"full year {v:,.0f} - nine months {nine:,.0f} = fourth quarter {q4:,.0f}"
                + ("" if ok else ", which can't be negative"))

    # period: amounts paid year to date only grow through the year
    if not recast and rules.periods.cumulative_ytd_grows and mr and mr.cumulative and is_10q and fy_start \
            and months is not None and months >= 5:
        prev = next((val for s, e, val, _ in current if s is not None and _near(s, fy_start, timedelta(days=5))
                     and abs((_months(s, e) or 0) - (months - 3)) <= 1), None)
        if prev is not None:
            ok = v >= prev - 2 * unit
            add("period", "cumulative_ytd_grows", "error", "pass" if ok else "fail", prev,
                None if ok else f"{months}-month amount {v:,.0f} is below the {months - 3}-month amount {prev:,.0f}")

    # analytical review: change against the same period a year earlier
    if mr and concept and (kind == "instant" or months):
        prior = _find(current, None, end - YEAR, None if kind == "instant" else months)
        if prior is not None and prior[2]:
            change = (v - prior[2]) / abs(prior[2])
            band = mr.yoy_band
            add("analytical", "year_over_year", "warn", "flag" if abs(change) > band else "pass", prior[2],
                f"{change:+.0%} against the same period a year earlier (usual band ±{band:.0%})"
                if abs(change) > band else None)

    # comparative: the prior-year column in this filing against what was originally reported
    if rules.periods.comparatives and concept and facts:
        shown = _fact(facts, concept, end - YEAR, months, kind)
        if shown is not None:
            orig = _find(original, shown["period_start"], shown["period_end"],
                         None if kind == "instant" else _months(shown["period_start"], shown["period_end"]))
            if orig is not None:
                same = abs(shown["value"] - orig[2]) <= 0.5 * max(fact_unit(shown), 1.0)
                out.append({"category": "comparative", "check_name": "prior_year_as_originally_reported",
                            "severity": "warn", "status": "pass" if same else "flag", "value": shown["value"],
                            "expected": orig[2], "difference": shown["value"] - orig[2], "tolerance": fact_unit(shown),
                            "explanation": None if same else
                            f"prior-year figure shown as {shown['value']:,.0f}; originally reported as "
                            f"{orig[2]:,.0f} in {orig[3]} (restated)"})
    return out


def release_check(rel: dict, filed: dict | None, llm: dict | None, kind: str, rel_unit: float | None = None) -> dict:
    """The earnings release against the filed statements (the company's own tagged figure for the same period),
    or, with no tagged figure for that period, against the model's reading of the filing.

    rel / llm: value, period_end, period_months. filed: value, decimals (a tagged fact), or None. rel_unit: the
    step the release printed its figure with ($57.0 billion is to the hundred million), when known."""
    v = rel["value"]
    rel_unit = rel_unit or value_unit(v)
    row = {"category": "second_source", "check_name": "agrees_with_earnings_release", "severity": "warn",
           "value": v, "expected": None, "difference": None, "tolerance": None}
    if filed is not None:
        unit = max(rel_unit, fact_unit(filed))
        same = abs(v - filed["value"]) <= 2 * unit
        note = None
        if not same:
            note = (f"the earnings release reported {v:,.0f}; the filed statements show {filed['value']:,.0f}")
            if llm and llm.get("value") is not None:
                note += ("; the model's reading of the filing agrees with the release" if abs(llm["value"] - v) <= 2 * unit
                         else "; the model's reading of the filing agrees with the filed statements"
                         if abs(llm["value"] - filed["value"]) <= 2 * unit else "")
        return {**row, "status": "pass" if same else "flag", "expected": filed["value"],
                "difference": v - filed["value"], "tolerance": 2 * unit, "explanation": note}
    if llm and llm.get("value") is not None and llm.get("period_end") == rel["period_end"] and (
            kind == "instant" or llm.get("period_months") == rel["period_months"]):
        unit = max(rel_unit, value_unit(llm["value"]))
        same = abs(v - llm["value"]) <= 2 * unit
        return {**row, "status": "pass" if same else "flag", "expected": llm["value"],
                "difference": v - llm["value"], "tolerance": 2 * unit,
                "explanation": "compared with the model's reading of the filing (no tagged figure for this period)"
                + ("" if same else f": the release shows {v:,.0f}, the filing {llm['value']:,.0f}")}
    return {**row, "status": "not_checkable",
            "explanation": f"no figure for the release's period ({rel['period_end']}) to compare with"}


def run_release_checks(con, run_id: str, filing_facts: dict[str, list[dict] | None],
                       compared: dict[tuple[str, str], tuple[str | None, str | None]] | None = None) -> list[dict]:
    """Second source: each metric the earnings release shows, for the filings reconciled in this run.

    compared: (accession, metric) -> (concept, basis) that reconciliation compared the filing's value with (the
    line on the face of the statement), so the release is checked against the same line for its own period."""
    compared = compared or {}
    rows = con.execute("""
        SELECT r.filing_accession, r.ticker, r.metric, r.value, r.period_end, r.period_months, r.raw_value, r.unit_scale,
               x.xbrl_tag, x.value, x.period_start, x.period_end, e.value, e.period_end, e.period_months
        FROM release_facts r
        JOIN (SELECT DISTINCT accession FROM extracted_facts WHERE run_id = ?) run ON run.accession = r.filing_accession
        LEFT JOIN xbrl_facts x ON x.accession = r.filing_accession AND x.metric = r.metric
        LEFT JOIN extracted_facts e ON e.run_id = ? AND e.accession = r.filing_accession AND e.metric = r.metric
        WHERE NOT r.not_found AND r.value IS NOT NULL""", [run_id, run_id]).fetchall()
    version, now = ontology().version, datetime.now(timezone.utc)
    out = []
    for acc, ticker, metric, v, end, months, raw, scale, tag, x_v, x_start, x_end, l_v, l_end, l_months in rows:
        kind = METRICS[metric]["kind"]
        facts = filing_facts.get(acc)
        concept, basis = compared.get((acc, metric), (tag, None))
        if basis == "notes_only":
            out.append({"run_id": run_id, "accession": acc, "ticker": ticker, "metric": metric,
                        "category": "second_source", "check_name": "agrees_with_earnings_release", "severity": "warn",
                        "status": "not_checkable", "value": v, "expected": None, "difference": None, "tolerance": None,
                        "explanation": "the filed statements don't present this line (it is tagged only in the notes)",
                        "ontology_version": version, "created_at": now})
            continue
        filed = _fact(facts, concept, end, months, kind) if (facts and concept and end) else None
        if filed is None and concept == tag and x_v is not None and x_end == end and (
                kind == "instant" or (months is not None and abs((_months(x_start, x_end) or 0) - months) <= 1)):
            filed = {"value": x_v, "decimals": None}  # the filing's selected XBRL fact, same period
        c = release_check({"value": v, "period_end": end, "period_months": months}, filed,
                          {"value": l_v, "period_end": l_end, "period_months": l_months}, kind,
                          printed_unit(raw, scale, v))
        out.append({"run_id": run_id, "accession": acc, "ticker": ticker, "metric": metric, **c,
                    "ontology_version": version, "created_at": now})
    upsert(con, "validation_results", out, ["run_id", "accession", "metric", "check_name"])
    return out


def run_checks(con, run_id: str, filing_facts: dict[str, list[dict] | None],
               compared: dict[tuple[str, str], tuple[str | None, str | None]] | None = None) -> list[dict]:
    """Run every check on every value extracted in the run. Writes validation_results; returns the rows."""
    values = con.execute("""
        SELECT e.accession, e.ticker, f.cik, e.form_type, e.metric, e.value, e.period_end, e.period_months,
               x.xbrl_tag, x.period_start
        FROM extracted_facts e JOIN filings f ON f.accession = e.accession
        LEFT JOIN xbrl_facts x ON x.accession = e.accession AND x.metric = e.metric
        WHERE e.run_id = ? AND NOT e.not_found AND e.value IS NOT NULL""", [run_id]).fetchall()
    current, original = _history(con, {(r[2], r[8]) for r in values if r[8]})
    version, now = ontology().version, datetime.now(timezone.utc)
    by_filing: dict[str, list[dict]] = {}
    for acc, ticker, cik, form, metric, value, end, months, concept, x_start in values:
        by_filing.setdefault(acc, []).append({"cik": cik, "concept": concept, "metric": metric, "period_end": end,
                                              "period_months": months})
    recast = {acc: prior_periods_recast(vals, original, filing_facts.get(acc)) for acc, vals in by_filing.items()}
    rows = []
    for acc, ticker, cik, form, metric, value, end, months, concept, x_start in values:
        x = {"metric": metric, "value": value, "period_end": end, "period_months": months, "form_type": form,
             "concept": concept, "fy_start": x_start}
        for c in check_value(x, current.get((cik, concept), []), original.get((cik, concept), []),
                             filing_facts.get(acc), recast.get(acc)):
            rows.append({"run_id": run_id, "accession": acc, "ticker": ticker, "metric": metric, **c,
                         "ontology_version": version, "created_at": now})
    con.execute("DELETE FROM validation_results WHERE run_id = ?", [run_id])
    upsert(con, "validation_results", rows, ["run_id", "accession", "metric", "check_name"])
    return rows + run_release_checks(con, run_id, filing_facts, compared)


def failed_checks(rows: list[dict]) -> dict[tuple[str, str], list[str]]:
    """(accession, metric) -> names of error-severity checks that failed for that value."""
    out: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        if r["status"] == "fail" and r["severity"] == "error":
            out.setdefault((r["accession"], r["metric"]), []).append(r["check_name"])
    return out
