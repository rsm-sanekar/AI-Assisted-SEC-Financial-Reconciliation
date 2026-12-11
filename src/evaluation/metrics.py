"""Evaluation metrics: accuracy against hand-labeled cases, plus operational metrics.

Two kinds of numbers, kept separate on purpose:
- Label-based accuracy (only rows you verified by hand).
- Agreement with XBRL (automatic, but XBRL comes from the same filing, so it is a
  cross-representation check, not independent ground truth).
"""
from __future__ import annotations

import json
import statistics
from datetime import date

from src.config import DATA_DIR, LLM_INPUT_COST_PER_MTOK, LLM_OUTPUT_COST_PER_MTOK
from src.normalization.financial_normalizer import SCALE
from src.reconciliation.grounding import value_unit
from src.reference_data import price_for
from src.evaluation.dataset import load_labels
from src.extraction.filing_parser import normalize_ws


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))], 3)


def _num_in_quote(true_value: float | None, quote: str | None) -> bool:
    if true_value is None or not quote:
        return False
    q = normalize_ws(quote).replace(",", "")
    v = abs(true_value)
    for scale in (1, 1e3, 1e6, 1e9):
        s = v / scale
        cand = {f"{s:.0f}", f"{s:.1f}", f"{s:.2f}"}
        if any(c in q for c in cand if c not in ("0", "0.0", "0.00")):
            return True
    return False


def label_metrics(con, run_id: str, labels: list[dict]) -> dict:
    """Accuracy against hand labels, and whether review caught the extractions that were wrong.

    A case is correct when the model found the metric exactly when the filing reports it, and, if found, the
    value (within rounding) and the period are right. A wrong case is "caught" when its row was sent to review.
    """
    if not labels:
        return {"labeled_cases": 0, "note": "No verified labels yet. Fill labels/labels.csv (verified=yes)."}
    ext = {(r[0], r[1]): r for r in con.execute("""
        SELECT accession, metric, value, unit_scale, period_end, period_months, source_text, citation_found, not_found
        FROM extracted_facts WHERE run_id = ?""", [run_id]).fetchall()}
    # only labels for filings this run extracted: an incremental run covers new filings, and a filing that was
    # not in the run is not a miss
    in_run = {a for a, _ in ext}
    out_of_run = sum(1 for l in labels if l["accession"] not in in_run)
    labels = [l for l in labels if l["accession"] in in_run]
    if not labels:
        return {"labeled_cases": 0, "labels_for_filings_not_in_run": out_of_run,
                "note": "None of the labeled filings were extracted in this run (an incremental run extracts only "
                        "new filings). Run `extract --full-refresh` to evaluate the labeled set."}
    review = {(r[0], r[1]): bool(r[2]) for r in con.execute(
        "SELECT accession, metric, needs_review FROM reconciliation_results WHERE run_id = ?", [run_id]).fetchall()}

    n = len(labels)
    case_ok = field_ok = numeric_ok = numeric_n = unit_ok = unit_n = period_ok = period_n = cite_ok = cite_n = 0
    caught = missed = false_alarms = 0
    errors, missed_cases = [], []
    for lab in labels:
        key = (lab["accession"], lab["metric"])
        e = ext.get(key)
        found = bool(e) and not e[8]
        expected = not lab["not_reported"]
        field_ok += int(found == expected)
        value_ok = period_is_ok = True
        if expected and found:
            numeric_n += 1
            # right means the printed number: equal to the label at the scale it was printed in
            unit = SCALE.get(lab["true_unit_scale"]) or value_unit(lab["true_value"])
            value_ok = abs(e[2] - lab["true_value"]) <= 0.5 * unit
            numeric_ok += int(value_ok)
            if lab["true_unit_scale"]:
                unit_n += 1
                unit_ok += int((e[3] or "ones") == lab["true_unit_scale"])
            if lab["true_period_end"]:
                period_n += 1
                period_is_ok = e[4] == date.fromisoformat(lab["true_period_end"]) and (
                    lab["true_period_months"] is None or e[5] == lab["true_period_months"])
                period_ok += int(period_is_ok)
            cite_n += 1
            cite_ok += int(bool(e[7]) and _num_in_quote(lab["true_value"], e[6]))
        correct = found == expected and (not found or (value_ok and period_is_ok))
        case_ok += int(correct)
        flagged = review.get(key, False)
        if not correct:
            errors.append(f"{lab.get('ticker')} {lab.get('form_type')} {lab['metric']}")
            caught += int(flagged)
            missed += int(not flagged)
            if not flagged:
                missed_cases.append(errors[-1])
        else:
            false_alarms += int(flagged)
    return {
        "labeled_cases": n,
        "labels_for_filings_not_in_run": out_of_run,
        "case_accuracy": _ratio(case_ok, n),
        "field_detection_accuracy": _ratio(field_ok, n),
        "numeric_accuracy": _ratio(numeric_ok, numeric_n),
        "unit_accuracy": _ratio(unit_ok, unit_n),
        "period_accuracy": _ratio(period_ok, period_n),
        "citation_accuracy": _ratio(cite_ok, cite_n),
        "extraction_errors": len(errors),
        "error_detection_recall": _ratio(caught, caught + missed),        # wrong extractions sent to review
        "error_detection_precision": _ratio(caught, caught + false_alarms),  # reviewed rows that were wrong
        "errors": errors,
        "missed_errors": missed_cases,
        "label_definitions_versions": sorted({l.get("definitions_version") or "unknown" for l in labels}),
        # how many of the scored labels a person checked against the filing (provenance, not accuracy)
        "labels_human_checked": sum(1 for l in labels if l.get("human_checked")),
    }


def call_costs(calls) -> tuple[float, bool]:
    """Sum cost per call using that call's model price (reference_data/model_prices.yaml), or the .env
    override when set. Returns (cost, priced); priced is False if any call's model has no known price."""
    total, priced = 0.0, bool(calls)
    for c in calls:
        tin, tout, model = c[2] or 0, c[3] or 0, c[5]
        if LLM_INPUT_COST_PER_MTOK or LLM_OUTPUT_COST_PER_MTOK:
            pin, pout = LLM_INPUT_COST_PER_MTOK, LLM_OUTPUT_COST_PER_MTOK
        elif (p := price_for(model)) is not None:
            pin, pout = p.input_per_mtok, p.output_per_mtok
        else:
            priced = False
            continue
        total += tin / 1e6 * pin + tout / 1e6 * pout
    return total, priced


def operational_metrics(con, run_id: str) -> dict:
    calls = con.execute("""SELECT purpose, latency_seconds, input_tokens, output_tokens, success, model
                           FROM llm_calls WHERE run_id = ?""", [run_id]).fetchall()
    records = con.execute("SELECT count(*) FROM extracted_facts WHERE run_id = ?", [run_id]).fetchone()[0]
    recon = con.execute("""SELECT count(*), sum(CASE WHEN needs_review THEN 1 ELSE 0 END),
                                  sum(CASE WHEN status='match' THEN 1 ELSE 0 END),
                                  sum(CASE WHEN llm_value IS NOT NULL AND xbrl_value IS NOT NULL THEN 1 ELSE 0 END)
                           FROM reconciliation_results WHERE run_id = ?""", [run_id]).fetchone()
    grounding = dict(con.execute("""SELECT grounding, count(*) FROM reconciliation_results
                                    WHERE run_id = ? AND grounding IS NOT NULL GROUP BY 1""", [run_id]).fetchall())
    groundable = sum(n for g, n in grounding.items() if g != "no_inline_xbrl")
    ext_lat = [c[1] for c in calls if c[0] == "extraction" and c[4]]
    tin = sum(c[2] or 0 for c in calls)
    tout = sum(c[3] or 0 for c in calls)
    cost, priced = call_costs(calls)
    return {
        "records_extracted": records,
        "llm_calls": len(calls),
        "llm_failure_rate": _ratio(sum(1 for c in calls if not c[4]), len(calls)),
        "extraction_latency_avg_s_per_filing": round(statistics.mean(ext_lat), 3) if ext_lat else None,
        "extraction_latency_p95_s_per_filing": _p95(ext_lat),
        "input_tokens": tin, "output_tokens": tout,
        "models": sorted({c[5] for c in calls if c[5]}),
        "total_cost_usd": round(cost, 4) if priced else None,
        "cost_per_record_usd": round(cost / records, 5) if records and priced else None,
        "human_review_rate": _ratio(recon[1] or 0, recon[0] or 0),
        "xbrl_agreement_rate": _ratio(recon[2] or 0, recon[3] or 0),
        # extracted values tied to the exact row the model quoted, among filings with inline XBRL
        "quoted_row_grounding_rate": _ratio(grounding.get("cited_row", 0), groundable),
        "grounding": grounding,
        "identity_checks": dict(con.execute("""SELECT status, count(*) FROM identity_checks WHERE run_id = ?
                                               GROUP BY 1 ORDER BY 1""", [run_id]).fetchall()),
    }


def evaluate(con, run_id: str) -> dict:
    report = {"run_id": run_id, **operational_metrics(con, run_id), **label_metrics(con, run_id, load_labels())}
    out = DATA_DIR / "evaluation_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    return report
