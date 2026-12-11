"""Relationship checks on extracted values: accounting identities and cross-statement tie-outs
(the `relationships` in reference_data/ontology.yaml).

These look at the model's numbers together, and against other lines of the company's statements as it tagged
them, not one at a time against XBRL, so they catch a total read from the wrong line, a scale slip or a number
from the wrong statement even where XBRL has no fact for the metric itself.

Tolerances follow the printed precision (XBRL US DQC_0004 does the same): numbers printed in millions must
agree to a few million, whatever the size of the totals, so a large error can't hide inside a percentage.

Statuses:
  pass            the identity holds within tolerance
  pass_explained  an equality is off by exactly items the company itself tagged in the same table for the
                  same date (e.g. noncontrolling interests shown between liabilities and equity)
  fail            the identity does not hold, and the filing's own tags do not account for the difference
  not_checkable   a term was not extracted (the filing does not report that line), so nothing can be said
"""
from __future__ import annotations

import re
from itertools import combinations

from src.config import METRICS
from src.db import upsert
from src.reconciliation.grounding import fact_unit, same_period, value_unit
from src.reconciliation.materiality import filing_materiality
from src.reference_data import IdentityRule, identity_rules, ontology

MAX_EXPLAINING_ITEMS = 10  # subsets of up to this many tagged items are tried (2^10 sums at most)


def concept_fact(facts: list[dict], concept: str, period_end, period_months: int | None) -> dict | None:
    """The company's tagged fact for an ontology concept and period: the first alternative it tags."""
    c = ontology().concepts[concept]
    for name in c.xbrl:
        for f in facts:
            if f["concept"] == f"us-gaap:{name}" and same_period(f, period_end, period_months, c.period_type):
                return f
    return None


def rounding_unit(facts: list[dict]) -> float:
    """Largest rounding step among tagged numbers: decimals="-6" means rounded to the million."""
    steps = [10 ** -int(f["decimals"]) for f in facts if str(f.get("decimals") or "").lstrip("-").isdigit()]
    return max(steps, default=1.0)


def explains(rule, concept: str, term_concepts: set[str]) -> bool:
    """Is this tagged concept one of the rule's families of explaining items? Matched on the local name, so a
    company's own extension concept (orcl:...MinorityInterest) counts like its us-gaap equivalent."""
    if concept in term_concepts:
        return False
    local = concept.split(":", 1)[-1]
    if rule.explained_by_exclude and re.fullmatch(rule.explained_by_exclude, local):
        return False
    return any(re.fullmatch(p, local) for p in rule.explained_by)


def explain_difference(difference: float, n_terms: int, candidates: list[dict],
                       terms_unit: float = 1.0) -> list[dict] | None:
    """Set of tagged items, all from one table, whose values sum to `difference`, or None.

    The match must be exact up to the rounding of the printed numbers (one rounding step per number
    involved), not up to the rule's tolerance: a tolerance meant for "the totals agree" would otherwise
    let part of the gap pass as explained. candidates: inline facts already limited to the rule's
    explained_by concepts, the right date, no dimensions; one value per concept per table.
    """
    by_table: dict = {}
    for f in candidates:
        by_table.setdefault(f["table_index"], {}).setdefault(f["concept"], f)
    best = None
    for table, items in by_table.items():
        items = list(items.values())[:MAX_EXPLAINING_ITEMS]
        for size in range(1, len(items) + 1):
            for combo in combinations(items, size):
                gap = abs(sum(f["value"] for f in combo) - difference)
                # every printed number in the relationship carries its own rounding: the totals' and the items'
                allowed = max(rounding_unit(list(combo)), terms_unit) * (n_terms + size)
                if gap <= allowed and (best is None or gap < best[0]):
                    best = (gap, list(combo))
    return best[1] if best else None


def check_rule(rule: IdentityRule, values: dict, filing_facts: list[dict] | None,
               materiality: float | None = None) -> dict:
    """values: metric -> {"value", "period_end", "period_months"} for one filing (extracted, found only).
    filing_facts: the filing's non-dimensional USD tagged facts (None without inline XBRL)."""
    missing = [m for m in rule.metrics if m not in values]
    base = {"rule": rule.name, "category": rule.category, "kind": rule.kind, "severity": rule.severity,
            "lhs_value": None, "rhs_value": None, "difference": None, "difference_pct": None,
            "missing_metrics": ",".join(missing) or None, "explanation": None}
    if missing:
        return {**base, "status": "not_checkable", "explanation": "not extracted: " + ", ".join(missing)}
    periods = {(values[m]["period_end"], values[m]["period_months"]) for m in rule.metrics}
    if len(periods) > 1:
        return {**base, "status": "fail", "explanation": "terms were extracted for different periods: "
                + ", ".join(f"{m} {values[m]['period_end']}" for m in rule.metrics)}
    period_end, months = next(iter(periods))
    kind = METRICS[rule.metrics[0]]["kind"]

    def term(t) -> tuple[float, float, str] | str:
        """(signed value, rounding unit, label), or why the term has no value."""
        if t.metric:
            v = values[t.metric]["value"]
            return t.sign * v, value_unit(v), t.metric
        if filing_facts is None:
            return "no inline XBRL to read " + t.concept.replace("_", " ") + " from"
        f = concept_fact(filing_facts, t.concept, period_end, months)
        if f is None:
            return "the filing doesn't tag " + t.concept.replace("_", " ") + " for this period"
        return t.sign * f["value"], fact_unit(f), f["concept"]

    lhs_t, rhs_t = [term(t) for t in rule.lhs], [term(t) for t in rule.rhs]
    absent = [x for x in lhs_t + rhs_t if isinstance(x, str)]
    if absent:
        return {**base, "status": "not_checkable", "explanation": absent[0]}
    lhs, rhs = sum(x[0] for x in lhs_t), sum(x[0] for x in rhs_t)
    diff = lhs - rhs
    scale = max(abs(lhs), abs(rhs), 1.0)
    n = len(lhs_t) + len(rhs_t)
    tol = max(x[1] for x in lhs_t + rhs_t) * max(2, n) + rule.tolerance * scale
    out = {**base, "lhs_value": lhs, "rhs_value": rhs, "difference": diff, "difference_pct": abs(diff) / scale}
    if rule.kind == "less_or_equal":
        return {**out, "status": "pass" if diff <= tol else ("fail" if rule.severity == "error" else "flag")}
    if abs(diff) <= tol:
        return {**out, "status": "pass"}
    # a warn rule that fails is worth a look, not an error
    unexplained = "fail" if rule.severity == "error" else "flag"
    if rule.explained_by and filing_facts is not None:
        used = {x[2] for x in lhs_t + rhs_t}
        candidates = [f for f in filing_facts if explains(rule, f["concept"], used)
                      and same_period(f, period_end, months, kind)]
        terms_unit = max(x[1] for x in lhs_t + rhs_t)
        # what sits on the right side but not the left
        combo = explain_difference(rhs - lhs, n, candidates, terms_unit)
        if combo:
            parts = "; ".join(f"{f['concept']} {f['value']:,.0f} ({f['row_label'] or 'untitled row'})" for f in combo)
            return {**out, "status": "pass_explained", "explanation": f"difference equals items tagged in the filing: {parts}"}
    if rule.ignore_clearly_trivial and materiality:
        trivial = ontology().materiality.clearly_trivial * materiality
        if abs(diff) < trivial:
            return {**out, "status": "pass_explained",
                    "explanation": f"difference of {abs(diff):,.0f} is clearly trivial for this company (under {trivial:,.0f})"}
    if rule.explained_by and filing_facts is not None:
        return {**out, "status": unexplained, "explanation": "difference is not accounted for by items the filing tags "
                "between the two sides"}
    if rule.explained_by:
        return {**out, "status": unexplained, "explanation": "no inline XBRL to look for items that explain the difference"}
    return {**out, "status": unexplained}


def check_identities(con, run_id: str, filing_facts: dict[str, list[dict] | None]) -> list[dict]:
    """Run every rule on every filing in the run. Writes identity_checks; returns the rows."""
    rules = identity_rules()
    values: dict[str, dict] = {}
    for acc, metric, value, period_end, months in con.execute("""
            SELECT accession, metric, value, period_end, period_months FROM extracted_facts
            WHERE run_id = ? AND NOT not_found AND value IS NOT NULL""", [run_id]).fetchall():
        values.setdefault(acc, {})[metric] = {"value": value, "period_end": period_end, "period_months": months}
    accessions = [a for (a,) in con.execute(
        "SELECT DISTINCT accession FROM extracted_facts WHERE run_id = ? ORDER BY 1", [run_id]).fetchall()]
    benchmarks: dict[str, dict[str, float]] = {}
    for acc, metric, value in con.execute("""
            SELECT accession, metric, value FROM xbrl_facts
            WHERE accession IN (SELECT accession FROM extracted_facts WHERE run_id = ?)""", [run_id]).fetchall():
        benchmarks.setdefault(acc, {})[metric] = value
    rows = []
    for acc in accessions:
        materiality = filing_materiality(benchmarks.get(acc, {}))
        for rule in rules.rules:
            r = check_rule(rule, values.get(acc, {}), filing_facts.get(acc), materiality)
            rows.append({"run_id": run_id, "accession": acc, "rules_version": rules.version, **r})
    con.execute("DELETE FROM identity_checks WHERE run_id = ?", [run_id])
    upsert(con, "identity_checks", rows, ["run_id", "accession", "rule"])
    return rows


def failed_metrics(rows: list[dict]) -> dict[tuple[str, str], list[str]]:
    """(accession, metric) -> names of error-severity rules that failed and involve that metric."""
    by_rule = {r.name: r for r in identity_rules().rules}
    out: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        if row["status"] == "fail" and row["severity"] == "error":
            for m in by_rule[row["rule"]].metrics:
                out.setdefault((row["accession"], m), []).append(row["rule"])
    return out
