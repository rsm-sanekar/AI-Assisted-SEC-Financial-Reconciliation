"""Command-line entry point.

python -m src.cli ingest            # new SEC filings since each company's watermark (+ XBRL facts) -> DuckDB
python -m src.cli ingest --backfill-from 2024-01-01   # every 10-K/10-Q filed since a date
python -m src.cli ingest --full-refresh               # the latest window again, whatever the watermark
python -m src.cli xbrl-facts        # re-select XBRL facts from cached Company Facts (no network)
python -m src.cli extract           # Claude structured extraction
python -m src.cli releases          # each extracted filing's earnings release (8-K exhibit 99.1), read the same way
python -m src.cli reconcile         # deterministic reconciliation
python -m src.cli investigate       # tool-calling agent on flagged results
python -m src.cli quality           # SQL data-quality checks for the run (fails on error-severity checks)
python -m src.cli evaluate          # metrics report (labels + operational)
python -m src.cli label-template    # write labels/labels_template.csv
python -m src.cli label-agreement A.csv B.csv   # compare two independent labelers
python -m src.cli inline-facts      # parse inline XBRL tags from downloaded filings (no network, incremental)
python -m src.cli xbrl-gaps         # metrics with no XBRL match, and the tags the company used instead
python -m src.cli publish           # bronze files + silver / gold Parquet to the lake (LAKE_URI), Glue tables
python -m src.cli publish --lake data/lake            # local dry run: same files in a folder, no AWS
python -m src.cli lake-quality      # the same quality checks on Athena, compared with DuckDB
python -m src.cli ontology          # rebuild the ontology tables, learned company mappings and semantic layer
python -m src.cli scorecard         # current results, development set vs other companies; saved under reports/
python -m src.cli monitor           # refresh run metrics and peer groups, raise alerts (Slack if configured)
python -m src.cli ask "Which company had the highest operating margin?"   # one question, answered from the data
python -m src.cli ask-eval --limit 5                # score the Ask tab on reference_data/ask_questions.yaml
python -m src.cli all               # ingest -> extract -> releases -> reconcile -> investigate -> quality -> evaluate
                                    #   (-> publish -> lake-quality when LAKE_URI is set) -> monitor
python -m src.cli recheck           # today's rules on every filing already extracted: releases, reconcile,
                                    #   investigate (rules first, findings reused), quality, evaluate; no re-extraction
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import date, datetime, timezone

from src.config import LAKE_URI
from src.db import connect, upsert
from src.orchestration import StepPrerequisiteError, check_prerequisites, nothing_to_do


def _latest_run(con) -> str | None:
    """The most recent successful extract, from the run log. An incremental run that found nothing new still
    counts, so the steps after it see that run (and skip), not an older one."""
    r = con.execute("""SELECT split_part(run_id, ':', 1) FROM pipeline_runs
                       WHERE step = 'extract' AND status = 'success' ORDER BY started_at DESC LIMIT 1""").fetchone()
    if r:
        return r[0]
    r = con.execute("SELECT run_id FROM extracted_facts ORDER BY extracted_at DESC LIMIT 1").fetchone()
    return r[0] if r else None


def _record(con, run_id: str, step: str, status: str, detail, started):
    upsert(con, "pipeline_runs", [{
        "run_id": f"{run_id}:{step}", "step": step, "status": status, "detail": json.dumps(detail, default=str),
        "started_at": started, "finished_at": datetime.now(timezone.utc)}], ["run_id"])


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["ingest", "extract", "releases", "reconcile", "investigate", "quality", "recheck",
                                       "evaluate", "label-template", "label-agreement", "xbrl-gaps", "inline-facts", "xbrl-facts",
                                       "publish", "lake-quality", "monitor", "ontology", "scorecard", "ask", "ask-eval", "all"])
    p.add_argument("paths", nargs="*", help="label-agreement: two label files to compare; ask: the question")
    p.add_argument("--run-id")
    p.add_argument("--limit", type=int, default=None,
                   help="extract: max filings (cheap test runs); investigate: max flagged rows (default INVESTIGATE_LIMIT, 200); "
                        "ask-eval: max questions")
    p.add_argument("--only", help="ask-eval: comma-separated question ids")
    p.add_argument("--test-alert", action="store_true",
                   help="monitor: also send one test message through the configured alert channels")
    p.add_argument("--force", action="store_true", help="inline-facts: re-parse filings even if unchanged")
    p.add_argument("--full-refresh", action="store_true",
                   help="ingest: the latest window again, ignoring watermarks; extract: re-extract filings already done; "
                        "investigate: redo rows that already have a current investigation; "
                        "publish: rewrite every partition, changed or not")
    p.add_argument("--backfill-from", type=date.fromisoformat, metavar="YYYY-MM-DD",
                   help="ingest: every 10-K and 10-Q filed on or after this date")
    p.add_argument("--lake", help="publish / lake-quality: s3://bucket or a local folder (default: LAKE_URI)")
    p.add_argument("--tickers", help="comma-separated tickers: ingest any SEC filer, or limit extract / xbrl-gaps; 'ALL' for every company")
    a = p.parse_args(argv)
    con = connect()
    if a.command == "label-agreement":  # compares two label files, writes nothing
        from pathlib import Path
        from src.evaluation.agreement import compare_labels, format_agreement
        if len(a.paths) != 2:
            p.error("label-agreement needs two label files")
        print(format_agreement(compare_labels(Path(a.paths[0]), Path(a.paths[1])),
                               Path(a.paths[0]).stem, Path(a.paths[1]).stem))
        return
    if a.command == "inline-facts":  # rebuilds a derived table from files on disk; not part of a run
        from src.ingestion.inline_xbrl import load_inline_facts
        tickers = None if not a.tickers or a.tickers.strip().upper() == "ALL" else [
            t.strip().upper() for t in a.tickers.split(",") if t.strip()]
        print(json.dumps({"step": "inline-facts", "result": load_inline_facts(con, tickers, force=a.force)}, indent=2))
        return
    if a.command == "ontology":  # no model calls; also runs inside reconcile, publish and monitor
        from src.ontology.layer import refresh_ontology
        print(json.dumps(refresh_ontology(con), indent=2, default=str))
        return
    if a.command == "scorecard":  # reads current results only: no labels, no model calls
        from src.evaluation.scorecard import save, scorecard, to_markdown
        card = scorecard(con)
        print(to_markdown(card))
        json_path, md_path = save(card)
        print(f"saved {md_path.relative_to(md_path.parents[1])} and {json_path.name}")
        return
    if a.command == "ask":  # one question; logged in ask_log, not a pipeline step
        from src.ask.engine import ask
        from src.ask.sandbox import build_sandbox
        from src.llm import get_llm
        if not a.paths:
            p.error('ask needs a question: python -m src.cli ask "..."')
        r = ask(con, build_sandbox(con), get_llm(), " ".join(a.paths))
        print(json.dumps({k: r[k] for k in ("answerable", "answer", "citations", "sql_queries", "input_tokens",
                                             "output_tokens", "latency_seconds", "error")}, indent=2, default=str))
        return
    if a.command == "ask-eval":  # costs model calls: --limit to try a few first
        from src.ask.evaluate import run_eval
        from src.ask.sandbox import build_sandbox
        from src.llm import get_llm
        from src.monitoring.analytics import refresh_analytics
        refresh_analytics(con)  # questions read run_metrics and peer_metrics
        print(json.dumps(run_eval(con, build_sandbox(con), get_llm(), limit=a.limit,
                                  ids=[i.strip() for i in a.only.split(",")] if a.only else None),
                         indent=2, default=str))
        return
    if a.full_refresh and a.backfill_from:
        p.error("use either --full-refresh or --backfill-from")
    if a.command == "xbrl-facts":  # derived table rebuilt from files on disk; not part of a run
        from src.ingestion.filing_downloader import reselect_xbrl_facts
        tickers = None if not a.tickers or a.tickers.strip().upper() == "ALL" else [
            t.strip().upper() for t in a.tickers.split(",") if t.strip()]
        print(json.dumps({"step": "xbrl-facts", "result": reselect_xbrl_facts(con, tickers)}, indent=2))
        return
    if a.command == "xbrl-gaps":  # diagnostic only: prints a readable list, writes nothing
        from src.ingestion.tag_discovery import format_gaps, xbrl_gaps
        tickers = None if not a.tickers or a.tickers.strip().upper() == "ALL" else [
            t.strip().upper() for t in a.tickers.split(",") if t.strip()]
        print(format_gaps(xbrl_gaps(con, tickers)))
        return
    if a.command == "recheck":
        _recheck(con, a)
        return
    cmds = (["ingest", "extract", "releases", "reconcile", "investigate", "quality", "evaluate"]
            if a.command == "all" else [a.command])
    if a.command == "all" and (a.lake or LAKE_URI):
        cmds += ["publish"] + (["lake-quality"] if (a.lake or LAKE_URI).startswith("s3://") else [])
    if a.command == "all":
        cmds.append("monitor")
    # ingest and extract start a new run (in `all` they share it); later steps work on the latest run.
    # A standalone ingest gets its own id so each ingest keeps its own entry in the run log.
    run_id = a.run_id or (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
                          if {"ingest", "extract"} & set(cmds) else _latest_run(con))

    attempted: list[str] = []
    try:
        _run_chain(con, cmds, run_id, a, attempted)
    except (SystemExit, Exception):
        if a.command == "all" and "monitor" not in attempted:  # alert on the failure, then stop as before
            try:
                _run_chain(con, ["monitor"], run_id, a, attempted)
            except (SystemExit, Exception) as e:
                print(f"monitor: {e}", file=sys.stderr)
        raise


def _recheck(con, a) -> None:
    """Apply the current rules to everything already extracted, run by run, without reading any filing again:
    the XBRL figures chosen again from saved Company Facts, earnings releases (looked up and read only where missing), reconcile, investigate (rules first; a finding
    is reused while its evidence is unchanged), quality and evaluate. Then publish and monitor once."""
    runs = [r for (r,) in con.execute(
        "SELECT DISTINCT run_id FROM current_extracted_facts ORDER BY run_id").fetchall()]
    if not runs:
        print("recheck: nothing extracted yet; run `all` first", file=sys.stderr)
        raise SystemExit(2)
    # the XBRL figure for each metric, chosen again with the current concept lists (offline, from saved files)
    from src.ingestion.filing_downloader import reselect_xbrl_facts
    print(json.dumps({"step": "xbrl-facts", "result": reselect_xbrl_facts(con)}, default=str))
    attempted: list[str] = []
    for run_id in runs:
        _run_chain(con, ["releases", "reconcile", "investigate", "quality", "evaluate"], run_id, a, attempted)
    tail = ["publish"] + (["lake-quality"] if (a.lake or LAKE_URI).startswith("s3://") else []) if (a.lake or LAKE_URI) else []
    _run_chain(con, tail + ["monitor"], runs[-1], a, attempted)


def _run_chain(con, cmds: list[str], run_id: str | None, a, attempted: list[str] | None = None) -> None:
    for cmd in cmds:
        if attempted is not None:
            attempted.append(cmd)
        started = datetime.now(timezone.utc)
        skip = nothing_to_do(con, cmd, run_id)
        if skip:
            print(json.dumps({"step": cmd, "run_id": run_id, "status": "skipped", "result": {"reason": skip}}, indent=2))
            _record(con, run_id, cmd, "skipped", {"reason": skip}, started)
            continue
        try:
            check_prerequisites(con, cmd, run_id)
            detail, status = _run_step(con, cmd, run_id, a)
        except StepPrerequisiteError as e:
            _record(con, run_id or "none", cmd, "failed", {"error": str(e)}, started)
            print(f"{cmd}: {e}", file=sys.stderr)
            raise SystemExit(2)
        except Exception as e:
            _record(con, run_id or "none", cmd, "failed", {"error": f"{type(e).__name__}: {e}"}, started)
            raise
        print(json.dumps({"step": cmd, "run_id": run_id, "status": status, "result": detail}, indent=2, default=str))
        if run_id:
            _record(con, run_id, cmd, status, detail, started)
        if status == "failed":  # a failed quality gate stops the chain, like a failed task in a DAG
            print(f"{cmd}: failed; later steps not run", file=sys.stderr)
            raise SystemExit(1)


def _run_step(con, cmd: str, run_id: str | None, a) -> tuple[object, str]:
    """Run one step. Returns (detail, status) where status is 'success' or 'failed'."""
    if cmd == "ingest":
        from src.ingestion.filing_downloader import ingest
        mode = "backfill" if a.backfill_from else "full_refresh" if a.full_refresh else "incremental"
        detail = ingest(con, tickers=[t.strip().upper() for t in a.tickers.split(",") if t.strip()]
                        if a.tickers and a.tickers.strip().upper() != "ALL" else None, mode=mode, since=a.backfill_from)
        return detail, ("failed" if detail["failed_companies"] and not detail["companies"] else "success")
    if cmd == "extract":
        from src.extraction.structured_extractor import extract_all
        from src.llm import get_llm
        kwargs = {"limit": a.limit}
        if a.tickers:
            kwargs["tickers"] = None if a.tickers.strip().upper() == "ALL" else [
                t.strip().upper() for t in a.tickers.split(",") if t.strip()]
        stats: dict = {}
        records = extract_all(con, get_llm(), run_id, full_refresh=a.full_refresh, stats=stats, **kwargs)
        # some filings failing is reported and retried next run; all of them failing fails the step
        return {"records": records, **stats}, ("failed" if stats["filings"] and stats["failed"] == stats["filings"]
                                               else "success")
    if cmd == "releases":
        from src.config import EARNINGS_RELEASES
        if not EARNINGS_RELEASES:
            return {"skipped": "EARNINGS_RELEASES=off"}, "success"
        from src.extraction.structured_extractor import extract_releases
        from src.ingestion.earnings_release import find_releases
        from src.ingestion.sec_client import SecClient
        from src.llm import get_llm
        accessions = [r for (r,) in con.execute(
            "SELECT DISTINCT accession FROM extracted_facts WHERE run_id = ?", [run_id]).fetchall()]
        lookup = find_releases(con, SecClient(), accessions, refresh=a.full_refresh)
        stats: dict = {}
        records = extract_releases(con, get_llm(), run_id, accessions, full_refresh=a.full_refresh, stats=stats)
        # a missing or unreadable release leaves that filing without a second source; it never fails the run
        return {"lookup": lookup, "records": records, **stats}, "success"
    if cmd == "reconcile":
        from src.reconciliation.reconciler import reconcile
        return {"results": reconcile(con, run_id)}, "success"
    if cmd == "investigate":
        from src.agent.investigator import investigate_flagged, pending_investigations
        from src.config import INVESTIGATE_LIMIT
        from src.llm import get_llm
        ids = pending_investigations(con, run_id, a.limit or INVESTIGATE_LIMIT, redo=a.full_refresh)
        if not ids:  # nothing flagged, or every finding still current
            return {"investigated": 0, "pending": 0}, "success"
        stats: dict = {}
        done = investigate_flagged(con, None, run_id, ids=ids, stats=stats, llm_factory=get_llm)
        return {"investigated": done, "pending": len(ids), **stats}, "success"
    if cmd == "quality":
        from src.quality.checks import blocking_failures, run_checks, store_results
        results = run_checks(con, run_id)
        store_results(con, run_id, "duckdb", results)
        return results, ("failed" if blocking_failures(results) else "success")
    if cmd == "publish":
        from src.lake.publish import publish
        from src.monitoring.analytics import refresh_analytics
        store, catalog, _ = _lake(a)
        refresh_analytics(con)  # run metrics and peer groups go out with this publish
        return publish(con, store, catalog, run_id, full_refresh=a.full_refresh), "success"
    if cmd == "monitor":
        from src.config import ALERT_SNS_TOPIC_ARN, SLACK_WEBHOOK_URL
        from src.monitoring.alerts import deliver, run_alerts
        from src.monitoring.analytics import refresh_analytics
        refreshed = refresh_analytics(con)
        sns = None
        if ALERT_SNS_TOPIC_ARN:
            from src.lake.aws import session as aws_session
            sns = aws_session().client("sns")
        try:
            test = None
            if a.test_alert:
                test = deliver([{"severity": "info", "title": "test alert: delivery works", "detail": "no action needed"}],
                               SLACK_WEBHOOK_URL, sns_client=sns, topic_arn=ALERT_SNS_TOPIC_ARN)
            result = run_alerts(con, SLACK_WEBHOOK_URL, sns_client=sns, topic_arn=ALERT_SNS_TOPIC_ARN)
        except Exception as e:  # a channel refused or is unreachable: alerts stay unsent and are retried next time
            return {"refreshed": refreshed, "error": f"alert delivery failed: {type(e).__name__}: {e}"[:400]}, "failed"
        return {"refreshed": refreshed, **({"test_alert_sent_to": test} if test else {}), **result}, "success"
    if cmd == "lake-quality":
        from src.config import ATHENA_WORKGROUP, GLUE_DATABASES
        from src.lake.athena import Athena, compare_engines, run_checks_athena
        from src.quality.checks import blocking_failures, run_checks, store_results
        _, _, session = _lake(a, athena=True)
        athena = Athena(session.client("athena"), ATHENA_WORKGROUP, GLUE_DATABASES["gold"])
        local = run_checks(con, run_id)  # now, so both engines are compared on the same data
        remote = run_checks_athena(athena, run_id, GLUE_DATABASES)
        store_results(con, run_id, "duckdb", local)
        store_results(con, run_id, "athena", remote)
        differ, blocking = compare_engines(local, remote), blocking_failures(remote)
        detail = {"checks": len(remote), "passed": sum(r["passed"] for r in remote), "blocking_failures": blocking,
                  "engines_disagree": differ, "athena_queries": athena.queries,
                  "athena_bytes_scanned": athena.bytes_scanned, "results": remote}
        return detail, ("failed" if blocking or differ else "success")
    if cmd == "evaluate":
        from src.evaluation.metrics import evaluate
        return evaluate(con, run_id), "success"
    if cmd == "label-template":
        from src.evaluation.dataset import write_template
        return {"path": str(write_template(con))}, "success"
    raise ValueError(f"unknown step {cmd}")

def _lake(a, athena: bool = False):
    """(store, Glue catalog or None, AWS session or None) for --lake or LAKE_URI."""
    from src.lake.store import open_store
    uri = a.lake or LAKE_URI
    if not uri:
        raise StepPrerequisiteError(
            "No lake configured. Set LAKE_URI=s3://<bucket> in .env (the bucket is "
            "`terraform -chdir=infra/lake output -raw lake_bucket`), or pass --lake data/lake for a local dry run.")
    if not uri.startswith("s3://"):
        if athena:
            raise StepPrerequisiteError("lake-quality queries the lake with Athena, so it needs an s3:// lake.")
        return open_store(uri), None, None
    from src.config import GLUE_DATABASES
    from src.lake.aws import session as aws_session
    from src.lake.catalog import GlueCatalog
    session = aws_session()
    return open_store(uri, session), GlueCatalog(session.client("glue"), GLUE_DATABASES), session


if __name__ == "__main__":
    main()
