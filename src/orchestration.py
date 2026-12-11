"""Step ordering rules for one pipeline run.

Every step after `extract` works on one run_id. A step that runs before the step it depends on
does not fail on its own: `investigate` finds no flagged rows and reports 0, `evaluate` finds no
review flags and reports recall as if nothing was caught. Both look like success. So each step
checks, before it starts, that the data it reads exists and is complete for that run, and stops
with a clear message when it is not.

The same checks are what an orchestrator (Airflow, later) relies on: a step that cannot do its
job exits non-zero and is recorded as failed in pipeline_runs.
"""
from __future__ import annotations

import json


class StepPrerequisiteError(RuntimeError):
    """A step was asked to run before the data it reads was ready."""


def _extracted(con, run_id: str) -> int:
    return con.execute("SELECT count(*) FROM extracted_facts WHERE run_id = ?", [run_id]).fetchone()[0]


def _unreconciled(con, run_id: str) -> int:
    """Extracted facts in this run with no reconciliation row in this run."""
    return con.execute("""
        SELECT count(*) FROM extracted_facts e
        WHERE e.run_id = ?
          AND NOT EXISTS (SELECT 1 FROM reconciliation_results r
                          WHERE r.run_id = e.run_id AND r.accession = e.accession AND r.metric = e.metric)
    """, [run_id]).fetchone()[0]


def prerequisite_problems(con, step: str, run_id: str | None) -> list[str]:
    """What is missing before `step` can run on `run_id`. Empty list means it can run."""
    if step in ("ingest", "extract", "label-template", "publish", "monitor"):
        return []
    if not run_id:
        return ["No extraction run found. Run `extract` first."]
    n = _extracted(con, run_id)
    if n == 0:
        return [f"Run {run_id} has no extracted facts. Run `extract` first, or pass the right --run-id."]
    if step in ("investigate", "evaluate"):
        missing = _unreconciled(con, run_id)
        if missing == n:
            return [f"Run {run_id} has not been reconciled. Run `reconcile` before `{step}`."]
        if missing:
            return [f"Run {run_id}: {missing} of {n} extracted facts have no reconciliation result. "
                    f"Run `reconcile` again before `{step}`."]
    return []


def nothing_to_do(con, step: str, run_id: str | None) -> str | None:
    """A reason to skip `step`, or None. An incremental extract that found no new filings is a successful run
    with no rows; the steps after it have nothing to work on, which is not an error."""
    # publish always runs: it compares fingerprints and uploads only what changed (ingest alone changes the lake)
    # monitor always runs too: a day with nothing new can still be a day with something wrong
    if step in ("ingest", "extract", "label-template", "publish", "monitor") or not run_id or _extracted(con, run_id):
        return None
    r = con.execute("SELECT status, detail FROM pipeline_runs WHERE run_id = ?", [f"{run_id}:extract"]).fetchone()
    if r and r[0] == "success":
        try:
            records = json.loads(r[1]).get("records")
        except (TypeError, ValueError):
            records = None
        if records == 0:
            return f"run {run_id} extracted nothing new"
    return None


def check_prerequisites(con, step: str, run_id: str | None) -> None:
    problems = prerequisite_problems(con, step, run_id)
    if problems:
        raise StepPrerequisiteError(" ".join(problems))
