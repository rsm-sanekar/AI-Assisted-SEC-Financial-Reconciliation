"""Run the SQL quality checks on Athena, against the published lake, and compare with DuckDB.

The checks in sql/quality_checks.sql are written once. On Athena each table name is qualified with the Glue
database of its layer (from sql/lake_datasets.sql) and $run_id becomes an execution parameter. When both engines
count the same failing rows for every check, the lake holds the same data as DuckDB; a difference means the
lake is stale (publish again) or a type or rounding changed on the way.
"""
from __future__ import annotations

import re
import time

from src.lake.datasets import load_datasets
from src.quality.checks import load_checks

_RUN_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")
_TABLE_REF = re.compile(r"\b(FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.I)


def table_databases(databases: dict[str, str]) -> dict[str, str]:
    """Published table name -> Glue database, e.g. {'extracted_facts': 'fin_recon_silver'}."""
    return {d.name: databases[d.layer] for d in load_datasets()}


def athena_sql(sql: str, tables: dict[str, str]) -> tuple[str, int]:
    """Check SQL for Athena: comments dropped, tables qualified, $run_id as '?'. Returns (sql, parameter count)."""
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))

    def qualify(m):
        name = m.group(2)
        if name.lower() not in tables:
            raise ValueError(f"quality check reads {name}, which is not published to the lake (sql/lake_datasets.sql)")
        return f"{m.group(1)} {tables[name.lower()]}.{name.lower()}"

    body = _TABLE_REF.sub(qualify, body)
    return body.replace("$run_id", "?"), body.count("$run_id")


class Athena:
    """Minimal Athena client: one query at a time, waits for it, returns a scalar."""

    def __init__(self, client, workgroup: str, database: str, poll_seconds: float = 0.5, timeout_seconds: float = 300):
        self.client, self.workgroup, self.database = client, workgroup, database
        self.poll, self.timeout = poll_seconds, timeout_seconds
        self.bytes_scanned = 0
        self.queries = 0

    def scalar(self, sql: str, params: list[str] | None = None) -> int:
        kw = {"QueryString": sql, "WorkGroup": self.workgroup, "QueryExecutionContext": {"Database": self.database}}
        if params:
            kw["ExecutionParameters"] = params
        qid = self.client.start_query_execution(**kw)["QueryExecutionId"]
        deadline = time.monotonic() + self.timeout
        while True:
            q = self.client.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
            state = q["Status"]["State"]
            if state == "SUCCEEDED":
                break
            if state in ("FAILED", "CANCELLED"):
                raise RuntimeError(f"Athena query {state.lower()}: {q['Status'].get('StateChangeReason', '')}")
            if time.monotonic() > deadline:
                self.client.stop_query_execution(QueryExecutionId=qid)
                raise TimeoutError(f"Athena query {qid} took longer than {self.timeout} s")
            time.sleep(self.poll)
        self.queries += 1
        self.bytes_scanned += q.get("Statistics", {}).get("DataScannedInBytes", 0) or 0
        rows = self.client.get_query_results(QueryExecutionId=qid, MaxResults=2)["ResultSet"]["Rows"]
        return int(rows[1]["Data"][0]["VarCharValue"])  # row 0 is the header


def run_checks_athena(athena: Athena, run_id: str, databases: dict[str, str]) -> list[dict]:
    if not _RUN_ID.match(run_id or ""):
        raise ValueError(f"unexpected run id {run_id!r}")
    tables = table_databases(databases)
    results = []
    for c in load_checks():
        sql, n = athena_sql(c.sql, tables)
        failing = athena.scalar(sql, [f"'{run_id}'"] * n)  # Athena takes string parameters as SQL literals
        results.append({"check": c.name, "severity": c.severity, "scope": "run" if c.run_scoped else "shared",
                        "failing_rows": failing, "passed": failing == 0})
    return results


def compare_engines(duckdb_results: list[dict], athena_results: list[dict]) -> list[dict]:
    """Checks where the two engines counted different failing rows."""
    local = {r["check"]: r["failing_rows"] for r in duckdb_results}
    return [{"check": r["check"], "duckdb": local.get(r["check"]), "athena": r["failing_rows"]}
            for r in athena_results if local.get(r["check"]) != r["failing_rows"]]
