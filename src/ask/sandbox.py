"""Read-only SQL for the Ask tab.

The model's SQL never touches the pipeline's database. It runs in a sandbox: a separate in-memory DuckDB
holding a snapshot of the analytics tables, copied in through Parquet (types kept exactly), after which file,
network and extension access is switched off and the setting is locked. On top of that, only a single SELECT
statement is accepted, results are capped, and a slow query is interrupted. So a question can read the data
but not change it, read files on the machine, or reach the network.
"""
from __future__ import annotations

import shutil
import tempfile
import threading
from pathlib import Path

import duckdb

from src.agent.tools import fit_json

# What the model may query, with a line on each (shown by describe_tables). Large raw text (filing_chunks)
# and inline XBRL stay out; the agent tools read those with fixed, parameterized queries.
TABLES = {
    "companies": "one row per company: ticker, name, CIK, SEC industry (sic, sic_description)",
    "filings": "one row per ingested SEC filing: ticker, cik, form_type (10-K annual / 10-Q quarterly), filing_date, "
               "period_end (end of the reporting period), source_url",
    "xbrl_facts": "the company's own XBRL value per filing and metric (value in USD, period_start/period_end, "
                  "fiscal_year, fiscal_period, xbrl_tag); join filings on accession for ticker",
    "current_extracted_facts": "latest LLM-extracted value per filing and metric: value (USD), source_text "
                               "(verbatim quote), citation_found, confidence, not_found, run_id, model",
    "current_reconciliation_results": "latest comparison of each extracted value with XBRL: llm_value, xbrl_value, "
                                      "difference_percentage, tolerance_absolute (printed-precision allowance), materiality, status "
                                      "(match, minor_difference, mismatch, missing_llm, "
                                      "missing_xbrl, missing_both), needs_review, review_status, grounding "
                                      "(cited_row = the quoted row carries the value), cited_concepts, restated_later",
    "identity_checks": "relationship checks per run and filing: rule, category (identity = within a statement, "
                       "tie_out = across statements), status (pass, pass_explained, fail, not_checkable), lhs_value, "
                       "rhs_value, difference, explanation",
    "validation_results": "checks per extracted value beyond XBRL: category (sign, period, analytical, comparative, second_source = the earnings release), "
                          "check_name, severity, status (pass, fail, flag, not_checkable), value, expected, explanation",
    "investigations": "the finding per flagged reconciliation_id: cause, explanation, citations, method (rules = "
                      "proven by the data without a model; agent), citations_verified, recommended_value",
    "earnings_releases": "per 10-K/10-Q (filing_accession): the company's earnings press release, an 8-K with Item "
                         "2.02 (release_accession, release_date, document_url); status found / none / failed",
    "release_facts": "the metrics as the earnings release shows them, per filing_accession and metric: value (USD), "
                     "period_end, period_months, source_text; compared with the filing in validation_results "
                     "(category second_source)",
    "human_reviews": "reviewer decisions on flagged rows",
    "restatements": "XBRL values a later filing changed: ticker, concept, period, value, previous_value, change, "
                    "change_pct, first_accession, valid_from",
    "xbrl_fact_history": "every version of each tracked XBRL value (SCD type 2): valid_from/valid_to (filing dates), "
                         "is_current, change_type (original, revision)",
    "peer_metrics": "one row per company from its latest 10-K (SEC XBRL, all ingested companies): peer_group, revenue, "
                    "revenue_growth, operating_margin, net_margin, free_cash_flow, fcf_margin, cash_conversion, "
                    "return_on_assets, liabilities_to_assets and the inputs",
    "run_metrics": "one row per pipeline run: steps (step:status), duration_seconds, filings_extracted, rows_extracted, "
                   "rows_flagged, llm_calls, input/output tokens, cost_usd, quality_errors, lake_partitions_written",
    "pipeline_runs": "the step-level run log: run_id is '<run>:<step>', status (success, failed, skipped), detail JSON",
    "llm_calls": "every model call: run_id, purpose (extraction, investigation, ask), model, tokens, latency, success",
    "quality_results": "quality check results per run and engine (duckdb, athena): check_name, severity, failing_rows",
    "data_issues": "exceptions for a person: issue_type (e.g. restatement_detected, possible_successor_entity), status",
    "alerts": "alerts raised by monitoring: rule, severity, title, sent_at",
}

NOTES = ("Money is in US dollars (not thousands or millions). Ratios, margins and growth are fractions "
         "(0.25 = 25%). Dates are ISO dates; timestamps are UTC. A company's latest 10-K is its 10-K with the "
         "latest period_end. 'The latest run' means the latest run in run_metrics with rows_extracted > 0 "
         "unless the question says otherwise. Metric names: revenue, net_income, operating_income, total_assets, "
         "total_liabilities, cash_and_equivalents, inventory, accounts_receivable, operating_cash_flow, "
         "capital_expenditures, stockholders_equity, total_liabilities_and_equity.")

MAX_ROWS = 200
TIMEOUT_SECONDS = 20


def build_sandbox(con, tables: dict[str, str] | None = None) -> duckdb.DuckDBPyConnection:
    """Snapshot the tables into a locked, in-memory DuckDB."""
    box = duckdb.connect(":memory:")
    box.execute("SET TimeZone = 'UTC'")
    tmp = Path(tempfile.mkdtemp(prefix="fin-recon-ask-"))
    try:
        for name in tables or TABLES:
            path = tmp / f"{name}.parquet"
            con.execute(f"COPY (SELECT * FROM {name}) TO '{path}' (FORMAT parquet)")
            box.execute(f"CREATE TABLE {name} AS SELECT * FROM read_parquet('{path}')")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    box.execute("SET enable_external_access = false")  # no files, network, ATTACH or extension installs
    box.execute("SET lock_configuration = true")       # and no way to switch it back on
    return box


def describe_tables(box) -> str:
    out = {"notes": NOTES, "tables": {}}
    for name, about in TABLES.items():
        try:
            cols = [f"{r[0]} {r[1]}" for r in box.execute(f"DESCRIBE {name}").fetchall()]
        except duckdb.Error:
            continue
        out["tables"][name] = {"about": about, "columns": cols}
    return fit_json(out, limit=12000)


def run_sql(box, sql: str, max_rows: int = MAX_ROWS, timeout: float = TIMEOUT_SECONDS) -> str:
    """Run one read-only query in the sandbox. Returns JSON: columns, rows, row_count, truncated; or an error the
    model can read and correct."""
    sql = (sql or "").strip().rstrip(";")
    try:
        statements = box.extract_statements(sql)
    except duckdb.Error as e:
        return fit_json({"error": f"SQL could not be parsed: {e}"})
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        return fit_json({"error": "only one SELECT statement is allowed; the data is read-only"})
    timer = threading.Timer(timeout, box.interrupt)
    timer.start()
    try:
        cur = box.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
    except duckdb.Error as e:
        return fit_json({"error": str(e).split("\n")[0][:500]})
    finally:
        timer.cancel()
    return fit_json({"columns": cols, "rows": [list(r) for r in rows[:max_rows]],
                     "row_count": min(len(rows), max_rows), "truncated": len(rows) > max_rows})
