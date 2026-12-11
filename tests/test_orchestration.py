"""Steps refuse to run out of order, failures are recorded, and quality checks stay inside one run."""
import json

import pytest

from conftest import ACCESSION
from src import cli
from src.extraction.structured_extractor import extract_all
from src.orchestration import StepPrerequisiteError, check_prerequisites, prerequisite_problems
from src.quality.checks import blocking_failures, load_checks, run_checks
from src.reconciliation.reconciler import reconcile

RUN = "run-a"


def test_investigate_and_evaluate_refuse_an_unreconciled_run(con, fake_llm):
    extract_all(con, fake_llm, RUN, tickers=["ACME"])
    for step in ("investigate", "evaluate"):
        with pytest.raises(StepPrerequisiteError, match="has not been reconciled"):
            check_prerequisites(con, step, RUN)
    # reconcile and quality only need the extraction
    assert prerequisite_problems(con, "reconcile", RUN) == []
    assert prerequisite_problems(con, "quality", RUN) == []
    reconcile(con, RUN)
    assert prerequisite_problems(con, "investigate", RUN) == []
    assert prerequisite_problems(con, "evaluate", RUN) == []


def test_partial_reconciliation_is_caught(con, fake_llm):
    extract_all(con, fake_llm, RUN, tickers=["ACME"])
    reconcile(con, RUN)
    con.execute("DELETE FROM reconciliation_results WHERE run_id = ? AND metric = 'revenue'", [RUN])
    problems = prerequisite_problems(con, "evaluate", RUN)
    assert len(problems) == 1 and "1 of 12" in problems[0]  # 6 answered + 6 the fake model left out


def test_steps_need_an_extraction_run(con):
    assert "Run `extract` first" in prerequisite_problems(con, "reconcile", None)[0]
    assert "no extracted facts" in prerequisite_problems(con, "reconcile", "no-such-run")[0]
    assert prerequisite_problems(con, "extract", None) == []


def test_quality_checks_only_look_at_the_run(con, fake_llm):
    extract_all(con, fake_llm, RUN, tickers=["ACME"])
    reconcile(con, RUN)
    # a second, unreconciled run with a broken row must not change run-a's results
    extract_all(con, fake_llm, "run-b", tickers=["ACME"])
    con.execute("UPDATE extracted_facts SET source_url = NULL WHERE run_id = 'run-b'")
    a = {r["check"]: r for r in run_checks(con, RUN)}
    b = {r["check"]: r for r in run_checks(con, "run-b")}
    assert a["source_url_present"]["passed"] and a["every_extracted_fact_reconciled"]["passed"]
    assert not b["source_url_present"]["passed"] and not b["every_extracted_fact_reconciled"]["passed"]
    assert set(blocking_failures(list(b.values()))) == {
        "source_url_present", "every_extracted_fact_reconciled", "identity_checks_ran"}
    # an uninvestigated review queue is reported, but does not fail the step
    assert a["flagged_rows_investigated"]["severity"] == "warn" and not a["flagged_rows_investigated"]["passed"]
    assert blocking_failures(list(a.values())) == []


def test_check_file_is_well_formed():
    checks = load_checks()
    assert len({c.name for c in checks}) == len(checks)
    assert {c.severity for c in checks} <= {"error", "warn"}
    assert {c.name for c in checks if not c.run_scoped} == {"valid_reporting_period"}


def test_cli_records_a_refused_step_and_exits_nonzero(con, fake_llm, monkeypatch, capsys):
    extract_all(con, fake_llm, RUN, tickers=["ACME"])
    monkeypatch.setattr(cli, "connect", lambda: con)
    with pytest.raises(SystemExit) as e:
        cli.main(["investigate", "--run-id", RUN])
    assert e.value.code == 2
    assert "Run `reconcile` before `investigate`" in capsys.readouterr().err
    status, detail = con.execute(
        "SELECT status, detail FROM pipeline_runs WHERE run_id = ?", [f"{RUN}:investigate"]).fetchone()
    assert status == "failed" and "not been reconciled" in json.loads(detail)["error"]


def test_cli_quality_gate_fails_the_step(con, fake_llm, monkeypatch, capsys):
    extract_all(con, fake_llm, RUN, tickers=["ACME"])  # not reconciled: an error-severity check fails
    monkeypatch.setattr(cli, "connect", lambda: con)
    with pytest.raises(SystemExit) as e:
        cli.main(["quality", "--run-id", RUN])
    assert e.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed"
    assert con.execute("SELECT status FROM pipeline_runs WHERE run_id = ?", [f"{RUN}:quality"]).fetchone()[0] == "failed"


def test_each_standalone_ingest_keeps_its_own_log_entry(con, monkeypatch, capsys):
    import src.ingestion.filing_downloader as fd
    monkeypatch.setattr(cli, "connect", lambda: con)
    monkeypatch.setattr(fd, "ingest", lambda con, **kw: {"companies": 1, "failed_companies": []})
    cli.main(["ingest"])
    cli.main(["ingest"])
    rows = con.execute("SELECT run_id FROM pipeline_runs WHERE step = 'ingest'").fetchall()
    assert len(rows) == 2 and rows[0] != rows[1]
    assert cli._latest_run(con) is None          # an ingest is not an extraction run
