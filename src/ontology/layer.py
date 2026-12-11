"""The financial ontology as data the pipeline and its users can query.

1. Reference tables from the versioned YAML: ref_metrics (each metric's definition, statement, concepts and
   rules) and ref_relationships (the identities and tie-outs every filing is checked against).
2. Company concept mappings, learned from evidence: for each company and metric, which XBRL concept and which
   printed label the company uses. The evidence is a value whose quoted line carried the company's tag
   (grounding cited_row) and matched XBRL. A mapping is accepted once it holds in min_filings filings with no
   competing concept as well supported; a person's decision in company_mappings.yaml overrides either way.
   Reconciliation then trusts an accepted fallback concept without sending it to review: the evidence that
   the company uses that concept for that line is already there, from its own earlier filings.
3. A semantic layer, semantic_facts: one row per company, metric and period, with the value as of today
   (restatements applied), the value as filed, the concept used and whether it came from the company's own
   mapping. The peer comparison and the Ask tab read it, so every page uses the same definitions.

No company is named in code. Everything is rebuilt from the database and the YAML, so it can't drift.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone

from src.config import METRICS
from src.db import upsert
from src.reference_data import company_mappings, metric_definitions, ontology


def _rebuild(con, table: str, rows: list[dict], key: list[str]) -> int:
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute(f"DELETE FROM {table}")
        upsert(con, table, rows, key, atomic=False)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(rows)


def refresh_reference_tables(con) -> dict:
    o, d = ontology(), metric_definitions()
    metrics = [{"metric": m, "statement": md.statement, "period_type": md.period_type,
                "interim_period": md.interim_period, "definition": md.definition, "excludes": md.excludes,
                "labels": ", ".join(md.labels), "xbrl_concepts": ", ".join(md.xbrl_concepts),
                "fallback_concepts": ", ".join(md.fallback_concepts), "role": md.role,
                "non_negative": o.metrics.get(m).non_negative if m in o.metrics else None,
                "yoy_band": o.metrics.get(m).yoy_band if m in o.metrics else None,
                "definitions_version": d.version, "ontology_version": o.version}
               for m, md in d.metrics.items()]

    def side(terms):
        return " + ".join(("-" if t.sign < 0 else "") + (t.metric or f"[{t.concept}]") for t in terms).replace("+ -", "- ")

    rels = [{"rule": r.name, "category": r.category, "kind": r.kind, "severity": r.severity,
             "description": " ".join(r.description.split()), "lhs": side(r.lhs), "rhs": side(r.rhs),
             "explained_by": ", ".join(r.explained_by), "ontology_version": o.version} for r in o.relationships]
    return {"metrics": _rebuild(con, "ref_metrics", metrics, ["metric"]),
            "relationships": _rebuild(con, "ref_relationships", rels, ["rule"])}


def _label(quote: str | None, fallback: str | None) -> str | None:
    first = (quote or "").split("|")[0].strip()
    return first or fallback


def learn_mappings(con) -> dict:
    """Rebuild company_concept_mappings from the latest reconciliation evidence and the person's overrides."""
    policy = ontology().mapping_policy
    evidence = con.execute("""
        SELECT f.cik, f.ticker, r.metric, r.cited_concepts, r.accession, f.filing_date, e.source_text, r.xbrl_row_label
        FROM current_reconciliation_results r
        JOIN filings f ON f.accession = r.accession
        LEFT JOIN current_extracted_facts e ON e.accession = r.accession AND e.metric = r.metric
        WHERE r.grounding = 'cited_row' AND r.status = 'match' AND r.cited_concepts IS NOT NULL
          AND strpos(r.cited_concepts, ',') = 0""").fetchall()
    groups: dict = defaultdict(lambda: {"filings": set(), "labels": Counter(), "dates": []})
    for cik, ticker, metric, concept, acc, filed, quote, row_label in evidence:
        g = groups[(cik, ticker, metric, concept)]
        g["filings"].add(acc)
        g["dates"].append(filed)
        label = _label(quote, row_label)
        if label:
            g["labels"][label] += 1
    by_metric: dict = defaultdict(list)
    for (cik, ticker, metric, concept), g in groups.items():
        by_metric[(cik, ticker, metric)].append((concept, g))
    overrides = {(o.ticker.upper(), o.metric, o.concept): o for o in company_mappings().overrides}
    now, version = datetime.now(timezone.utc), ontology().version
    rows = []
    for (cik, ticker, metric), cands in by_metric.items():
        cands.sort(key=lambda c: (-len(c[1]["filings"]), c[0]))
        top = len(cands[0][1]["filings"])
        runner_up = len(cands[1][1]["filings"]) if len(cands) > 1 else 0
        for i, (concept, g) in enumerate(cands):
            n = len(g["filings"])
            status = "accepted" if i == 0 and n >= policy.min_filings and runner_up < top else "candidate"
            decided_by, note = "evidence_rule", None
            o = overrides.get((ticker, metric, concept))
            if o:
                status, decided_by, note = ("accepted" if o.decision == "accept" else "rejected"), "person", o.note
            rows.append({"cik": cik, "ticker": ticker, "metric": metric, "concept": concept,
                         "printed_label": g["labels"].most_common(1)[0][0] if g["labels"] else None,
                         "filings_supporting": n, "first_filed": min(g["dates"]), "last_filed": max(g["dates"]),
                         "status": status, "decided_by": decided_by, "note": note,
                         "evidence": json.dumps(sorted(g["filings"])), "ontology_version": version,
                         "refreshed_at": now})
    # a person's acceptance of a mapping the evidence never showed still counts
    seen = {(r["ticker"], r["metric"], r["concept"]) for r in rows}
    ciks = dict(con.execute("SELECT ticker, any_value(cik) FROM companies GROUP BY 1").fetchall())
    for (ticker, metric, concept), o in overrides.items():
        if (ticker, metric, concept) not in seen and o.decision == "accept" and ticker in ciks:
            rows.append({"cik": ciks[ticker], "ticker": ticker, "metric": metric, "concept": concept,
                         "printed_label": None, "filings_supporting": 0, "first_filed": None, "last_filed": None,
                         "status": "accepted", "decided_by": "person", "note": o.note, "evidence": "[]",
                         "ontology_version": version, "refreshed_at": now})
    _rebuild(con, "company_concept_mappings", rows, ["cik", "metric", "concept"])
    return {"mappings": len(rows), "accepted": sum(r["status"] == "accepted" for r in rows),
            "candidates": sum(r["status"] == "candidate" for r in rows)}


def accepted_concepts(con) -> set[tuple[str, str, str]]:
    """(ticker, metric, concept) the company is known to use, from evidence or a person's decision."""
    return {tuple(r) for r in con.execute(
        "SELECT ticker, metric, concept FROM company_concept_mappings WHERE status = 'accepted'").fetchall()}


def build_semantic_facts(con) -> int:
    """One row per company, metric and period from each ingested filing's own figure: the value as filed, the
    value as of today (a later restatement applied, from the XBRL history), and the concept behind it. Where the
    company's accepted mapping names a different concept than the one the filing's figure used, the mapped
    concept's value is taken from the history, so the series follows what the company itself reports."""
    accepted = {(cik, metric): concept.split(":", 1)[1] for cik, metric, concept in con.execute("""
        SELECT cik, metric, concept FROM company_concept_mappings
        WHERE status = 'accepted' AND concept LIKE 'us-gaap:%'""").fetchall()}
    rows_in = con.execute("""
        SELECT f.cik, f.ticker, x.metric, x.xbrl_tag, x.value, x.period_start, x.period_end, x.fiscal_year,
               x.fiscal_period, f.form_type, f.accession, f.filing_date
        FROM xbrl_facts x JOIN filings f ON f.accession = x.accession
        WHERE x.unit = 'USD' OR x.unit IS NULL
        ORDER BY f.filing_date""").fetchall()
    current = {(cik, concept, start, end): value for cik, concept, start, end, value in con.execute("""
        SELECT cik, concept, period_start, period_end, value FROM xbrl_fact_history
        WHERE is_current AND removed_from_source_at IS NULL AND unit = 'USD'""").fetchall()}
    out: dict = {}
    for cik, ticker, metric, tag, value, start, end, fy, fp, form, acc, filed in rows_in:
        concept, origin, as_filed = tag, "ontology_default", value
        mapped = accepted.get((cik, metric))
        if mapped and mapped != tag and (cik, mapped, start, end) in current:
            concept, origin, as_filed = mapped, "company_mapping", current[(cik, mapped, start, end)]
        elif mapped == tag:
            origin = "company_mapping"
        today = current.get((cik, concept, start, end), as_filed)
        months = None
        if start and end:
            months = max(1, round(((end - start).days + 1) / 30.44))
        key = (ticker, metric, end, months)
        out[key] = {"cik": cik, "ticker": ticker, "metric": metric,
                    "statement": METRICS[metric]["statement"] if metric in METRICS else None,
                    "period_start": start, "period_end": end, "period_months": months, "fiscal_year": fy,
                    "fiscal_period": fp, "form_type": form, "source_accession": acc, "filed": filed,
                    "concept": f"us-gaap:{concept}", "value": today, "as_filed_value": as_filed,
                    "restated": today is not None and as_filed is not None and abs(today - as_filed) >= 0.5,
                    "mapping": origin, "ontology_version": ontology().version}
    return _rebuild(con, "semantic_facts", list(out.values()), ["ticker", "metric", "period_end", "period_months"])


def refresh_ontology(con) -> dict:
    """Reference tables, learned mappings and the semantic layer, in that order."""
    out = refresh_reference_tables(con)
    # checks written before categories existed get theirs from the rule
    con.execute("""UPDATE identity_checks SET category = r.category FROM ref_relationships r
                   WHERE identity_checks.rule = r.rule AND identity_checks.category IS NULL""")
    out.update(learn_mappings(con))
    out["semantic_facts"] = build_semantic_facts(con)
    return out
