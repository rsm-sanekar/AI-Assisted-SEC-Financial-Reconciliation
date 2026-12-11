"""Agreement between two independent labelers (for example two different LLMs, or a model and a person).

Rows where both say the same thing (found or not reported, and the same value within rounding and the same
period) need less attention; every disagreement goes to a person to settle. This is the usual way to get
reliable labels without checking every row by hand.
"""
from __future__ import annotations

from pathlib import Path

from src.reconciliation.grounding import value_unit
from src.evaluation.dataset import load_labels


def _same(a: dict, b: dict) -> tuple[bool, str]:
    if a["not_reported"] != b["not_reported"]:
        return False, "one says not reported"
    if a["not_reported"]:
        return True, ""
    va, vb = a["true_value"], b["true_value"]
    if va is None or vb is None or abs(va - vb) > 0.5 * max(value_unit(va), value_unit(vb)):
        return False, "different value"
    if a["true_period_end"] and b["true_period_end"] and a["true_period_end"] != b["true_period_end"]:
        return False, "different period end"
    if a["true_period_months"] and b["true_period_months"] and a["true_period_months"] != b["true_period_months"]:
        return False, "different period length"
    return True, ""


def compare_labels(path_a: Path, path_b: Path) -> dict:
    a = {(r["accession"], r["metric"]): r for r in load_labels(path_a, require_verified=False)}
    b = {(r["accession"], r["metric"]): r for r in load_labels(path_b, require_verified=False)}
    both = sorted(set(a) & set(b))
    disagreements = []
    for k in both:
        ok, why = _same(a[k], b[k])
        if not ok:
            ra, rb = a[k], b[k]
            disagreements.append({
                "ticker": ra["ticker"], "form_type": ra["form_type"], "metric": ra["metric"], "why": why,
                "a": "not reported" if ra["not_reported"] else ra["true_value"],
                "b": "not reported" if rb["not_reported"] else rb["true_value"],
                "line_in_a": ra["line"], "line_in_b": rb["line"]})
    return {"rows_in_both": len(both), "only_in_a": len(set(a) - set(b)), "only_in_b": len(set(b) - set(a)),
            "agreement_rate": round(1 - len(disagreements) / len(both), 4) if both else None,
            "disagreements": disagreements}


def format_agreement(result: dict, name_a: str, name_b: str) -> str:
    lines = [f"Rows compared: {result['rows_in_both']} (only in {name_a}: {result['only_in_a']}, "
             f"only in {name_b}: {result['only_in_b']})",
             f"Agreement: {result['agreement_rate']:.1%}" if result["agreement_rate"] is not None else "Agreement: n/a"]
    if result["disagreements"]:
        lines.append("\nDisagreements (settle these by reading the filing):")
        for d in result["disagreements"]:
            lines.append(f"  {d['ticker']} {d['form_type']} {d['metric']}: {name_a}={d['a']} {name_b}={d['b']} "
                         f"({d['why']}; line {d['line_in_a']} in {name_a})")
    return "\n".join(lines)
