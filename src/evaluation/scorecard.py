"""Scorecard: how the current results look, split into the development set and the validation set.

The metric definitions were refined on the development set (reference_data/evaluation_sets.yaml), so its
numbers are a development-set result. Every other company is the validation set: checks and concept lists were
adjusted after reviewing its results, so it is not a held-out test. This reads the latest result per
filing and metric, with no labels and no model calls, and reports each group side by side:

    agreement with the company's XBRL at printed precision, and why the rest differ
    values the company tagged that the model missed
    values tied to the exact row the model quoted
    accounting identities and tie-outs, value checks, the earnings-release cross-check
    what went to review, and how the findings were made (rules or agent, citations verified)
    model cost and time per filing, from the model calls behind the current results (earlier runs that were
    replaced are not counted)

`python -m src.cli scorecard` prints it and saves it under reports/ with the versions and git commit it was
measured on. A saved scorecard is never overwritten, so the first one after a run is the record to quote.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from src.config import ROOT
from src.evaluation.metrics import call_costs
from src.reference_data import evaluation_sets, ontology

REPORTS_DIR = ROOT / "reports"


def _ratio(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


GROUPS = (("development", "Development set"), ("validation", "Validation set"), ("all", "All"))


def _group_accessions(con) -> dict[str, list[str]]:
    dev = set(evaluation_sets().development.tickers)
    groups: dict[str, list[str]] = {"development": [], "validation": []}
    for acc, ticker in con.execute(
            "SELECT DISTINCT accession, ticker FROM current_reconciliation_results ORDER BY 2, 1").fetchall():
        groups["development" if ticker in dev else "validation"].append(acc)
    groups["all"] = groups["development"] + groups["validation"]
    return groups


def _counts(con, sql: str, accessions: list[str]) -> dict:
    return {k: v for k, v in con.execute(sql, [accessions]).fetchall() if k is not None}


def group_scores(con, accessions: list[str]) -> dict:
    if not accessions:
        return {"filings": 0}
    a = [accessions]
    rec = "FROM current_reconciliation_results r WHERE list_contains(?, r.accession)"
    n = con.execute(f"""
        SELECT count(DISTINCT r.ticker), count(DISTINCT r.accession),
               count(*) FILTER (WHERE r.llm_value IS NOT NULL),
               count(*) FILTER (WHERE r.llm_value IS NOT NULL AND r.xbrl_value IS NOT NULL),
               count(*) FILTER (WHERE r.status = 'match'),
               count(*) FILTER (WHERE r.status = 'missing_llm'),
               count(*) FILTER (WHERE r.status = 'missing_xbrl'),
               count(*) FILTER (WHERE r.status = 'missing_both'),
               count(*) FILTER (WHERE r.needs_review),
               count(*) FILTER (WHERE r.grounding = 'cited_row'),
               count(*) FILTER (WHERE r.grounding IS NOT NULL AND r.grounding <> 'no_inline_xbrl'
                                AND r.llm_value IS NOT NULL)
        {rec}""", a).fetchone()
    companies, filings, extracted, compared, matched, missed, no_xbrl, neither, flagged, cited, groundable = n
    # runs behind the latest results, for the run-scoped checks
    runs = "(SELECT DISTINCT accession, run_id FROM current_reconciliation_results WHERE list_contains(?, accession))"
    relationships = {}
    for cat, status, k in con.execute(f"""
            SELECT coalesce(i.category, 'identity'), i.status, count(*) FROM identity_checks i
            JOIN {runs} c USING (accession, run_id) GROUP BY 1, 2 ORDER BY 1, 2""", a).fetchall():
        relationships.setdefault(cat, {})[status] = k
    checks = {}
    for cat, status, k in con.execute(f"""
            SELECT v.category, v.status, count(*) FROM validation_results v
            JOIN {runs} c USING (accession, run_id) GROUP BY 1, 2 ORDER BY 1, 2""", a).fetchall():
        checks.setdefault(cat, {})[status] = k
    releases = _counts(con, """SELECT status, count(*) FROM earnings_releases
                               WHERE list_contains(?, filing_accession) GROUP BY 1""", accessions)
    findings = con.execute("""
        SELECT i.method, i.citations_verified, count(*) FROM current_reconciliation_results r
        JOIN investigations i USING (reconciliation_id)
        WHERE list_contains(?, r.accession) AND r.needs_review GROUP BY 1, 2""", a).fetchall()
    by_method = {}
    verified = total_findings = 0
    for method, ok, k in findings:
        by_method[method or "agent"] = by_method.get(method or "agent", 0) + k
        total_findings += k
        verified += k if ok else 0
    # the model calls behind the current results: the run that produced each filing's latest result (its
    # extraction and investigations) and the run that read its earnings release; replaced runs are not counted
    calls = con.execute("""
        SELECT c.purpose, c.latency_seconds, c.input_tokens, c.output_tokens, c.success, c.model FROM llm_calls c
        WHERE EXISTS (SELECT 1 FROM current_reconciliation_results r
                      WHERE list_contains(?, r.accession) AND r.accession = c.accession AND r.run_id = c.run_id)
           OR EXISTS (SELECT 1 FROM release_facts f
                      WHERE list_contains(?, f.filing_accession) AND f.release_accession = c.accession
                        AND f.run_id = c.run_id)""",
        [accessions, accessions]).fetchall()
    cost, priced = call_costs(calls)
    extraction_s = [c[1] for c in calls if c[0] == "extraction" and c[4] and c[1] is not None]
    return {
        "companies": companies, "filings": filings,
        "figures_extracted": extracted,
        "xbrl": {"compared": compared, "matched": matched, "agreement": _ratio(matched, compared),
                 "how_matched": _counts(con, f"SELECT r.reason, count(*) {rec} AND r.status = 'match' GROUP BY 1",
                                        accessions),
                 "why_not": _counts(con, f"""SELECT r.reason, count(*) {rec} AND r.status IN ('mismatch', 'minor_difference')
                                            GROUP BY 1 ORDER BY 2 DESC""", accessions)},
        "model_missed_a_tagged_value": missed,
        "model_value_with_no_xbrl": no_xbrl,
        "not_reported_by_company": neither,
        "grounding": {"tied_to_quoted_row": cited, "groundable": groundable, "rate": _ratio(cited, groundable)},
        "relationships": relationships,
        "value_checks": checks,
        "earnings_releases": releases,
        "review": {"flagged": flagged, "rate": _ratio(flagged, extracted + missed),
                   "findings_by_method": by_method, "findings_with_verified_citations": verified,
                   "findings": total_findings},
        "cost_usd": round(cost, 4) if priced else None,
        "cost_per_filing_usd": round(cost / filings, 4) if priced and filings else None,
        "extraction_seconds_per_filing": round(sum(extraction_s) / len(extraction_s), 1) if extraction_s else None,
        "model_calls": len(calls),
    }


def _commit() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                             timeout=5)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, timeout=5)
        return out.stdout.strip() + ("+uncommitted changes" if dirty.stdout.strip() else "") if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def scorecard(con) -> dict:
    from src.config import DEFINITIONS_VERSION
    from src.extraction.structured_extractor import PROMPT_VERSION
    groups = _group_accessions(con)
    sets = evaluation_sets()
    return {
        "measured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _commit(),
        "definitions_version": DEFINITIONS_VERSION, "prompt_version": PROMPT_VERSION,
        "ontology_version": ontology().version, "evaluation_sets_version": sets.version,
        "models": sorted(m for (m,) in con.execute(
            "SELECT DISTINCT model FROM current_extracted_facts WHERE model IS NOT NULL").fetchall()),
        "development_tickers": sets.development.tickers,
        "groups": {name: group_scores(con, accs) for name, accs in groups.items()},
    }


def _pct(v) -> str:
    return "n/a" if v is None else f"{v:.1%}"


def to_markdown(card: dict) -> str:
    g = card["groups"]
    cols = [(label, g[key]) for key, label in GROUPS if key in g]

    def row(label, fn):
        cells = []
        for _, s in cols:
            try:
                cells.append(fn(s) if s.get("filings") else "")
            except (KeyError, TypeError):
                cells.append("")
        return f"| {label} | " + " | ".join(cells) + " |"

    def checks(s, section, cat):
        c = s[section].get(cat, {})
        return ", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "none"

    lines = [
        f"# Scorecard, {card['measured_at']}",
        "",
        f"Commit {card['git_commit']} · definitions {card['definitions_version']} · ontology "
        f"{card['ontology_version']} · models {', '.join(card['models']) or 'n/a'}",
        f"Development set (definitions refined on these): {', '.join(card['development_tickers'])}. "
        "Every other company is the validation set (checks were adjusted after reviewing its results).",
        "",
        "| | " + " | ".join(name for name, _ in cols) + " |",
        "|---|" + "---|" * len(cols),
        row("Companies / filings", lambda s: f"{s['companies']} / {s['filings']}"),
        row("Figures extracted", lambda s: f"{s['figures_extracted']:,}"),
        row("Match XBRL at printed precision", lambda s: f"{s['xbrl']['matched']:,} / {s['xbrl']['compared']:,} "
                                                         f"({_pct(s['xbrl']['agreement'])})"),
        row("Why the rest differ", lambda s: ", ".join(f"{k} {v}" for k, v in s["xbrl"]["why_not"].items()) or "none"),
        row("Tagged by the company, missed by the model", lambda s: str(s["model_missed_a_tagged_value"])),
        row("Tied to the exact row quoted", lambda s: f"{s['grounding']['tied_to_quoted_row']:,} / "
                                                      f"{s['grounding']['groundable']:,} ({_pct(s['grounding']['rate'])})"),
        row("Accounting identities", lambda s: checks(s, "relationships", "identity")),
        row("Cross-statement tie-outs", lambda s: checks(s, "relationships", "tie_out")),
        row("Period checks", lambda s: checks(s, "value_checks", "period")),
        row("Earnings release found", lambda s: ", ".join(f"{k} {v}" for k, v in s["earnings_releases"].items())
            or "not looked up yet"),
        row("Agrees with the earnings release", lambda s: checks(s, "value_checks", "second_source")),
        row("Sent to review", lambda s: f"{s['review']['flagged']} ({_pct(s['review']['rate'])})"),
        row("Findings: rules / agent", lambda s: f"{s['review']['findings_by_method'].get('rules', 0)} / "
                                                 f"{s['review']['findings_by_method'].get('agent', 0)}"),
        row("Findings with verified citations", lambda s: f"{s['review']['findings_with_verified_citations']} / "
                                                          f"{s['review']['findings']}"),
        row("Model cost per filing (calls behind these results)", lambda s: "" if s["cost_per_filing_usd"] is None else f"${s['cost_per_filing_usd']:.3f}"),
        row("Extraction time per filing", lambda s: "" if s["extraction_seconds_per_filing"] is None
            else f"{s['extraction_seconds_per_filing']} s"),
        "",
        "Matching is at the precision each figure was printed (rounding of at most two units, as in XBRL US DQC_0004). "
        "XBRL is the company's own tagging of the same filing: agreement shows the model read the filing correctly, "
        "not that the company's numbers are right. The earnings release is a separate document.",
    ]
    return "\n".join(lines) + "\n"


def save(card: dict, directory: Path = REPORTS_DIR) -> tuple[Path, Path]:
    """Write scorecard-<time>.json and .md; never overwrites an earlier one."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = "scorecard-" + card["measured_at"].replace(":", "").replace("-", "")
    json_path, md_path = directory / f"{stem}.json", directory / f"{stem}.md"
    if json_path.exists() or md_path.exists():
        raise FileExistsError(f"{json_path.name} already exists; scorecards are never overwritten")
    json_path.write_text(json.dumps(card, indent=2, default=str) + "\n")
    md_path.write_text(to_markdown(card))
    return json_path, md_path
