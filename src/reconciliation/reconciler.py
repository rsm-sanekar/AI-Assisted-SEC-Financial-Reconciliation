"""Deterministic reconciliation of LLM-extracted values against XBRL facts.

All arithmetic, unit checks, period checks and pass/fail decisions live here, in plain Python.

Values are compared at the precision the company printed them, not within a percentage: a number printed in
millions must equal the XBRL value to the million (two rounding steps at most, the allowance XBRL US DQC_0004
uses). A flat 0.5% would let a $2 billion error pass on $400 billion of revenue, and miss a transposed digit.
Anything beyond the rounding is a different number and goes to review; materiality, judged against the
company's own size (ontology.yaml), sets how serious it is.
"""
from __future__ import annotations

import hashlib

from src.config import HIGH_SEVERITY, METRICS, MINOR_TOLERANCE, REVIEW_MIN_CONFIDENCE
from src.db import upsert
from src.ingestion.xbrl import months_between
from src.normalization.financial_normalizer import periods_match
from src.extraction.filing_parser import quote_in_text
from src.reconciliation.grounding import fact_unit, ground, load_filing_facts, same_period, tagged_row_label, value_unit
from src.reconciliation.identities import check_identities, failed_metrics
from src.reconciliation.materiality import filing_materiality
from src.reconciliation.statements import face_fact, prefixed, short_tag, statement_tables
from src.ontology.layer import accepted_concepts, refresh_ontology
from src.reference_data import ontology
from src.validation.checks import failed_checks, run_checks

SCALE_RATIOS = (1e3, 1e6, 1e9, 1e-3, 1e-6, 1e-9)
SCALE_RATIO_TOLERANCE = 0.005  # rounding at two different scales can put the ratio a little off 1,000


def classify(llm_value: float | None, xbrl_value: float | None, period_ok: bool, unit: float | None = None,
             materiality: float | None = None) -> dict:
    """Status, severity, reason and differences for one metric.

    unit: the rounding step the XBRL value was reported with (1e6 for millions); inferred from its digits when
    not given. materiality: the company's overall materiality in dollars, or None when it can't be set.
    """
    if llm_value is None and xbrl_value is None:
        return {"status": "missing_both", "severity": "low", "reason": "not_reported",
                "difference_absolute": None, "difference_percentage": None}
    if llm_value is None:
        return {"status": "missing_llm", "severity": "medium", "reason": "llm_not_found",
                "difference_absolute": None, "difference_percentage": None}
    if xbrl_value is None:
        return {"status": "missing_xbrl", "severity": "low", "reason": "no_matching_xbrl_fact",
                "difference_absolute": None, "difference_percentage": None}

    unit = unit or value_unit(xbrl_value)
    diff = llm_value - xbrl_value
    pct = abs(diff) / abs(xbrl_value) if xbrl_value else (0.0 if llm_value == 0 else float("inf"))
    out = {"difference_absolute": diff, "difference_percentage": pct}

    if not period_ok:
        return {**out, "status": "mismatch", "severity": "high", "reason": "period_mismatch"}
    if abs(diff) <= 0.5 * unit:
        return {**out, "status": "match", "severity": "none", "reason": "exact"}
    if abs(diff) <= 2 * unit:
        return {**out, "status": "match", "severity": "none", "reason": "within_rounding"}
    if abs(abs(llm_value) - abs(xbrl_value)) <= 2 * unit:
        return {**out, "status": "mismatch", "severity": "high", "reason": "sign_flip"}
    if xbrl_value and llm_value:
        ratio = abs(llm_value / xbrl_value)
        for r in SCALE_RATIOS:
            if abs(ratio - r) / r <= SCALE_RATIO_TOLERANCE:
                return {**out, "status": "mismatch", "severity": "high", "reason": "unit_scale_mismatch"}
    # beyond the printed rounding: a different number. How serious depends on the company's size.
    if materiality:
        trivial = ontology().materiality.clearly_trivial * materiality
        if abs(diff) >= materiality:
            return {**out, "status": "mismatch", "severity": "high", "reason": "material_difference"}
        if abs(diff) >= trivial:
            return {**out, "status": "mismatch", "severity": "medium", "reason": "immaterial_difference"}
        return {**out, "status": "minor_difference", "severity": "low", "reason": "clearly_trivial_difference"}
    if pct <= MINOR_TOLERANCE:
        return {**out, "status": "minor_difference", "severity": "low", "reason": "small_difference"}
    return {**out, "status": "mismatch", "severity": "high" if pct > HIGH_SEVERITY else "medium",
            "reason": "value_mismatch"}


def xbrl_unit(facts: list[dict] | None, tag: str | None, value: float | None, period_end, months, kind) -> float | None:
    """Rounding step of the checked XBRL fact, from the filing's inline tags (decimals) when found."""
    if not facts or tag is None or value is None:
        return None
    for f in facts:
        if f["concept"] == f"us-gaap:{tag}" and abs(f["value"] - value) < 1 and same_period(f, period_end, months, kind):
            return fact_unit(f)
    return None


def review_reasons(rec: dict, confidence: float | None, citation_found: bool | None,
                   fallback_unverified: bool, grounding: str | None = None, omitted: bool = False) -> list[str]:
    reasons = []
    # the model's own doubt matters when nothing confirmed its value; an exact XBRL match outweighs it,
    # and when both sides find nothing there is no value to doubt
    if confidence is not None and confidence < REVIEW_MIN_CONFIDENCE and rec["status"] not in ("match", "missing_both"):
        reasons.append("low_confidence")
    if rec["reason"] in ("material_difference", "immaterial_difference", "clearly_trivial_difference",
                         "small_difference", "value_mismatch"):
        reasons.append("value_differs_from_xbrl")  # beyond the printed rounding: the model read another number
    if rec["reason"] == "unit_scale_mismatch":
        reasons.append("unit_mismatch")
    if rec["reason"] == "sign_flip":
        reasons.append("sign_mismatch")
    if rec["reason"] == "period_mismatch":
        reasons.append("period_mismatch")
    if rec["status"] not in ("missing_llm", "missing_both") and not citation_found:
        reasons.append("no_verified_citation")
    if fallback_unverified:
        reasons.append("fallback_xbrl_concept")  # checked against a broader concept, with no evidence it fits
    if rec["status"] == "missing_llm":
        reasons.append("not_extracted")
    if omitted and rec["status"] != "missing_both":
        reasons.append("omitted_by_model")  # the model gave no answer at all for this metric
    if rec["status"] == "missing_xbrl":
        # nothing independent to check the extracted value against, so a person must look
        reasons.append("no_xbrl_to_verify")
    if rec["status"] != "match" and grounding in ("row_value_differs", "not_tagged"):
        # the number the model reported is not a number the company tagged for that period
        reasons.append("value_not_tagged_in_filing")
    return reasons


def fallback_concept_unverified(metric: str, x_tag: str | None, grounding: str | None, cited_concepts: list[str],
                                company_uses_it: bool = False) -> bool:
    """XBRL selection takes the metric's exact concepts first, then fallbacks in priority order. A fallback can
    be broader or narrower than the metric, so by default a person checks a value compared against one.
    The exceptions are evidence: the company tagged the exact row the model quoted with that concept, so the
    model and the XBRL check read the same printed line; or the ontology has learned (or a person decided)
    that this company uses that concept for this metric, from its earlier filings."""
    if x_tag is None or x_tag in METRICS[metric]["exact_tags"] or company_uses_it:
        return False
    return not (grounding == "cited_row" and prefixed(x_tag) in cited_concepts)


def evidence_fingerprint(row: dict) -> str:
    """What an investigation of this row looked at. When a re-run (new rules, a recheck) leaves it unchanged,
    the earlier finding still holds and is reused instead of paying for the same investigation again."""
    keys = ("accession", "metric", "llm_value", "xbrl_value", "status", "reason", "grounding", "restated_later")
    parts = [str(row.get(k)) for k in keys] + sorted(r for r in (row.get("review_reasons") or "").split(",") if r)
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def validate_extraction_citations(con, run_id: str) -> int:
    """Each quote must sit in the chunk the model said it came from, not just somewhere in the filing.
    Deterministic and cheap, so it also covers rows extracted before this check existed."""
    rows = con.execute("""
        SELECT e.accession, e.metric, e.source_text, c.text
        FROM extracted_facts e LEFT JOIN filing_chunks c ON c.accession = e.accession AND c.chunk_id = e.chunk_id
        WHERE e.run_id = ? AND NOT e.not_found AND e.source_text IS NOT NULL""", [run_id]).fetchall()
    for acc, metric, quote, chunk in rows:
        ok = None if chunk is None else quote_in_text(quote, chunk)
        con.execute("UPDATE extracted_facts SET citation_in_chunk = ? WHERE run_id = ? AND accession = ? AND metric = ?",
                    [ok, run_id, acc, metric])
    return len(rows)


def current_xbrl_values(con, accessions: list[str]) -> dict[tuple[str, str], tuple[float, str]]:
    """(accession, metric) -> (current value, accession that set it) from the restatement history, for the
    concept and period the as-filed XBRL fact used."""
    if not accessions:
        return {}
    return {(a, m): (v, fa) for a, m, v, fa in con.execute(f"""
        SELECT x.accession, x.metric, h.value, h.first_accession
        FROM xbrl_facts x JOIN filings f USING (accession)
        JOIN xbrl_fact_history h ON h.cik = x.cik AND h.concept = x.xbrl_tag AND h.unit = 'USD'
             AND h.period_start IS NOT DISTINCT FROM x.period_start AND h.period_end = x.period_end
             AND h.is_current AND h.removed_from_source_at IS NULL
        WHERE x.accession IN ({', '.join('?' * len(accessions))})""", accessions).fetchall()}


def restated(current: tuple[float, str] | None, as_filed: float | None) -> dict:
    """Reconciliation checks the model against the value as this filing reported it. If a later filing has
    since changed that value, say so, so nobody reads the as-filed number as today's."""
    if current is None or as_filed is None or abs(current[0] - as_filed) <= 0.5 * value_unit(as_filed):
        return {"restated_later": False if current else None, "current_xbrl_value": None, "restated_by": None}
    return {"restated_later": True, "current_xbrl_value": current[0], "restated_by": current[1]}


def reconcile(con, run_id: str) -> int:
    rows = con.execute("""
        SELECT f.accession, f.ticker, f.form_type, f.period_end, f.source_url, m.metric,
               e.value, e.period_end, e.period_months, e.confidence, e.citation_found,
               x.value, x.period_start, x.period_end, x.xbrl_tag, e.source_text, coalesce(e.omitted, e.accession IS NULL)
        FROM filings f
        CROSS JOIN (SELECT unnest(?::VARCHAR[]) AS metric) m
        LEFT JOIN extracted_facts e ON e.accession = f.accession AND e.metric = m.metric AND e.run_id = ?
        LEFT JOIN xbrl_facts x ON x.accession = f.accession AND x.metric = m.metric
        WHERE f.accession IN (SELECT DISTINCT accession FROM extracted_facts WHERE run_id = ?)
    """, [list(METRICS), run_id, run_id]).fetchall()

    filing_facts = load_filing_facts(con, sorted({r[0] for r in rows}))
    known = accepted_concepts(con)  # concepts each company is known to use, from the ontology
    benchmarks: dict[str, dict[str, float]] = {}
    for r in rows:
        if r[11] is not None:
            benchmarks.setdefault(r[0], {})[r[5]] = r[11]
    current = current_xbrl_values(con, sorted({r[0] for r in rows}))
    tables = {acc: statement_tables(f) for acc, f in filing_facts.items()}
    out = []
    for (acc, ticker, form, f_end, url, metric, llm_v, llm_end, llm_months, conf, cited,
         x_v, x_start, x_end, x_tag, quote, omitted) in rows:
        kind = METRICS[metric]["kind"]
        facts = filing_facts.get(acc)
        selected_tag = x_tag
        # compare with the figure on the face of the statement (see statements.py), for the filing's own period
        p_end, p_months = ((x_end, months_between(x_start, x_end)) if x_v is not None
                           else (llm_end, llm_months) if llm_v is not None else (f_end, None))
        face, basis = face_fact(facts, metric, p_end, None if kind == "instant" else p_months, quote, llm_v,
                                tables.get(acc))
        unit = None
        if face is not None:
            x_v, x_tag, x_start, x_end = (face["value"], short_tag(face["concept"]), face["period_start"],
                                          face["period_end"])
            unit = fact_unit(face)
        x_months = months_between(x_start, x_end)
        period_ok = periods_match(llm_end, x_end, llm_months, x_months, kind) if (llm_v is not None and x_v is not None) else True
        unit = unit or xbrl_unit(facts, x_tag, x_v, x_end, x_months, kind)
        materiality = filing_materiality(benchmarks.get(acc, {}))
        if llm_v is None and basis == "notes_only":
            # tagged only in the notes: not a line on the statement, so there was nothing on the face to extract
            rec = {"status": "missing_both", "severity": "low", "reason": "only_in_notes",
                   "difference_absolute": None, "difference_percentage": None}
        else:
            rec = classify(llm_v, x_v, period_ok, unit, materiality)
        g = ground(facts, llm_v, llm_end, llm_months, kind, quote)
        fallback = fallback_concept_unverified(metric, x_tag, g["grounding"], g["cited_concepts"],
                                               (ticker, metric, prefixed(x_tag) if x_tag else None) in known)
        reasons = review_reasons(rec, conf, cited, fallback, g["grounding"], omitted)
        rid = hashlib.sha1(f"{run_id}|{acc}|{metric}".encode()).hexdigest()[:16]
        out.append({
            "reconciliation_id": rid, "run_id": run_id, "accession": acc, "ticker": ticker, "metric": metric,
            "llm_value": llm_v, "xbrl_value": x_v,
            "difference_absolute": rec["difference_absolute"], "difference_percentage": rec["difference_percentage"],
            "unit_match": rec["reason"] != "unit_scale_mismatch",
            "tolerance_absolute": 2 * (unit or value_unit(x_v)) if x_v is not None else None,
            "materiality": materiality,
            "period_match": period_ok, "status": rec["status"], "severity": rec["severity"],
            "reason": rec["reason"], "needs_review": bool(reasons), "review_reasons": ",".join(reasons),
            "evidence_url": url, "review_status": "pending" if reasons else "auto_approved",
            "grounding": g["grounding"], "cited_concepts": ",".join(g["cited_concepts"]) or None,
            "xbrl_row_label": tagged_row_label(facts, prefixed(x_tag), x_v, x_end, x_months, kind, quote) if x_tag else None,
            "xbrl_concept": x_tag, "xbrl_basis": basis if facts is not None else "company_facts",
            # restatement history is kept for the concept XBRL selection chose; it applies when that is compared
            **(restated(current.get((acc, metric)), x_v) if x_tag == selected_tag else restated(None, x_v)),
        })
    # the model's values checked together and against the company's other lines and filings: a failed
    # error-severity relationship or check sends the values involved to review
    failed = failed_metrics(check_identities(con, run_id, filing_facts))
    compared = {(r["accession"], r["metric"]): (r["xbrl_concept"], r["xbrl_basis"]) for r in out}
    checks = failed_checks(run_checks(con, run_id, filing_facts, compared))
    for row in out:
        key = (row["accession"], row["metric"])
        extra = [f"identity_failed:{r}" for r in failed.get(key, [])] + [f"check_failed:{c}" for c in checks.get(key, [])]
        if extra:
            reasons = [r for r in row["review_reasons"].split(",") if r] + extra
            row.update(review_reasons=",".join(reasons), needs_review=True, review_status="pending")
    for row in out:
        row["evidence_fingerprint"] = evidence_fingerprint(row)
    validate_extraction_citations(con, run_id)
    n = upsert(con, "reconciliation_results", out, ["reconciliation_id"])
    refresh_ontology(con)  # new evidence for company mappings, and the semantic layer
    return n
