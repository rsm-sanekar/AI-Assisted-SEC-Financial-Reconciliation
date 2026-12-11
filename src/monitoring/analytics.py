"""Tables behind the dashboards: per-run metrics (pipeline health and cost) and the peer groups that the
peer_metrics view joins to. Both are rebuilt from the run log and reference data, so they can't drift."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone

from src.db import upsert
from src.evaluation.metrics import call_costs
from src.reference_data import peer_groups


def refresh_peer_groups(con) -> int:
    pg = peer_groups()
    rows = [{"peer_group": g.name, "sic_from": lo, "sic_to": hi, "priority": i, "version": pg.version}
            for i, g in enumerate(pg.groups) for lo, hi in g.sic]
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("DELETE FROM ref_peer_groups")
        upsert(con, "ref_peer_groups", rows, ["peer_group", "sic_from", "sic_to"], atomic=False)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(rows)


def _partitions_written(detail: str | None) -> int:
    try:
        return int((json.loads(detail or "{}").get("totals") or {}).get("partitions_written") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def refresh_run_metrics(con) -> int:
    """One row per pipeline run, from pipeline_runs, extracted_facts, reconciliation_results, llm_calls and
    quality_results. Rebuilt in full: it is small (one row per run)."""
    steps = defaultdict(list)
    for run, step, status, started, finished, detail in con.execute("""
            SELECT split_part(run_id, ':', 1), step, status, started_at, finished_at, detail FROM pipeline_runs
            WHERE run_id LIKE '%:%' AND split_part(run_id, ':', 1) <> 'none'
            ORDER BY started_at""").fetchall():
        steps[run].append((step, status, started, finished, detail))
    now = datetime.now(timezone.utc)
    rows = []
    for run, ss in steps.items():
        starts = [s[2] for s in ss if s[2]]
        ends = [s[3] for s in ss if s[3]]
        filings, extracted = con.execute(
            "SELECT count(DISTINCT accession), count(*) FROM extracted_facts WHERE run_id = ?", [run]).fetchone()
        flagged = con.execute("SELECT count(*) FROM reconciliation_results WHERE run_id = ? AND needs_review",
                              [run]).fetchone()[0]
        calls = con.execute("""SELECT purpose, latency_seconds, input_tokens, output_tokens, success, model
                               FROM llm_calls WHERE run_id = ?""", [run]).fetchall()
        cost, priced = call_costs(calls)
        q_err, q_warn = con.execute("""
            SELECT count(*) FILTER (WHERE NOT passed AND severity = 'error'),
                   count(*) FILTER (WHERE NOT passed AND severity = 'warn')
            FROM quality_results WHERE run_id = ? AND engine = 'duckdb'""", [run]).fetchone()
        rows.append({
            "run_id": run, "started_at": min(starts) if starts else None, "finished_at": max(ends) if ends else None,
            "duration_seconds": (max(ends) - min(starts)).total_seconds() if starts and ends else None,
            "steps": ", ".join(f"{s[0]}:{s[1]}" for s in ss),
            "steps_failed": sum(s[1] == "failed" for s in ss), "steps_skipped": sum(s[1] == "skipped" for s in ss),
            "filings_extracted": filings, "rows_extracted": extracted, "rows_flagged": flagged,
            "llm_calls": len(calls), "llm_failures": sum(1 for c in calls if not c[4]),
            "input_tokens": sum(c[2] or 0 for c in calls), "output_tokens": sum(c[3] or 0 for c in calls),
            "cost_usd": round(cost, 4) if priced else (0.0 if not calls else None),
            "quality_errors": q_err, "quality_warnings": q_warn,
            "lake_partitions_written": sum(_partitions_written(s[4]) for s in ss if s[0] == "publish"),
            "refreshed_at": now,
        })
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("DELETE FROM run_metrics")
        upsert(con, "run_metrics", rows, ["run_id"], atomic=False)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(rows)


def refresh_analytics(con) -> dict:
    from src.ontology.layer import refresh_ontology
    return {"peer_group_ranges": refresh_peer_groups(con), "runs": refresh_run_metrics(con),
            "ontology": refresh_ontology(con)}
