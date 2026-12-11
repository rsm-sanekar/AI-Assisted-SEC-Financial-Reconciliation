"""Run the named SQL data-quality checks for one pipeline run and report pass/fail."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from src.config import ROOT
from src.db import upsert

SEVERITIES = ("error", "warn")


@dataclass(frozen=True)
class Check:
    name: str
    severity: str
    sql: str

    @property
    def run_scoped(self) -> bool:
        return "$run_id" in self.sql


def load_checks(path=None) -> list[Check]:
    text = (path or ROOT / "sql" / "quality_checks.sql").read_text()
    parts = re.split(r"^--\s*name:\s*(\w+)\s*$", text, flags=re.M)
    checks = []
    for i in range(1, len(parts), 2):
        name, body = parts[i], parts[i + 1]
        m = re.search(r"^--\s*severity:\s*(\w+)\s*$", body, flags=re.M)
        severity = m.group(1).lower() if m else "error"
        if severity not in SEVERITIES:
            raise ValueError(f"quality check {name}: unknown severity {severity!r}")
        checks.append(Check(name, severity, body.strip().rstrip(";")))
    names = [c.name for c in checks]
    if len(names) != len(set(names)):
        raise ValueError("quality_checks.sql has duplicate check names")
    return checks


def run_checks(con, run_id: str) -> list[dict]:
    results = []
    for c in load_checks():
        failing = con.execute(c.sql, {"run_id": run_id} if c.run_scoped else None).fetchone()[0]
        results.append({"check": c.name, "severity": c.severity, "scope": "run" if c.run_scoped else "shared",
                        "failing_rows": failing, "passed": failing == 0})
    return results


def blocking_failures(results: list[dict]) -> list[str]:
    """Names of failed error-severity checks; these fail the quality step."""
    return [r["check"] for r in results if not r["passed"] and r["severity"] == "error"]


def store_results(con, run_id: str, engine: str, results: list[dict]) -> None:
    """Keep each check's result per run and engine, so DuckDB and Athena results can be compared and published."""
    now = datetime.now(timezone.utc)
    upsert(con, "quality_results", [
        {"run_id": run_id, "engine": engine, "check_name": r["check"], "severity": r["severity"], "scope": r["scope"],
         "failing_rows": r["failing_rows"], "passed": r["passed"], "checked_at": now} for r in results],
        ["run_id", "engine", "check_name"])
