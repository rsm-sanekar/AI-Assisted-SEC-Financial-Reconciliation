"""Incremental extraction: skip filings already extracted with the same lineage, and handle empty runs."""
import json

import pytest

from conftest import ACCESSION
from src import cli
from src.config import METRICS
from src.evaluation.metrics import label_metrics
from src.extraction import structured_extractor as se
from src.extraction.structured_extractor import extract_all, extraction_plan
from src.llm.types import LLMResponse, ToolCall, Usage


def test_same_lineage_is_skipped(con, fake_llm):
    stats = {}
    assert extract_all(con, fake_llm, "r1", tickers=["ACME"], full_refresh=False, stats=stats) == len(METRICS)
    assert stats == {"filings": 1, "skipped_already_extracted": 0, "failed": 0}
    calls = len(fake_llm.calls)
    stats = {}
    assert extract_all(con, fake_llm, "r2", tickers=["ACME"], full_refresh=False, stats=stats) == 0
    assert stats["skipped_already_extracted"] == 1 and len(fake_llm.calls) == calls   # no model call, no cost
    # full refresh extracts again on purpose
    assert extract_all(con, fake_llm, "r3", tickers=["ACME"], full_refresh=True) == len(METRICS)


def test_a_definitions_change_the_model_does_not_see_needs_no_reread(con, fake_llm, monkeypatch):
    # e.g. a concept added to a metric's XBRL list: the checks change, the reading doesn't
    extract_all(con, fake_llm, "r1", tickers=["ACME"], full_refresh=False)
    monkeypatch.setattr(se, "DEFINITIONS_VERSION", "next")
    assert extraction_plan(con, fake_llm, [ACCESSION]) == ([], [ACCESSION])


@pytest.mark.parametrize("change", ["prompt", "model", "provider"])
def test_any_lineage_change_makes_the_filing_due(con, fake_llm, monkeypatch, change):
    extract_all(con, fake_llm, "r1", tickers=["ACME"], full_refresh=False)
    if change == "prompt":
        monkeypatch.setattr(se, "PROMPT_VERSION", "next")
    elif change == "model":
        fake_llm.model = "other-model"
    else:
        fake_llm.provider = "other"
    todo, done = extraction_plan(con, fake_llm, [ACCESSION])
    assert todo == [ACCESSION] and done == []


def test_dated_model_id_still_matches(con, fake_llm):
    extract_all(con, fake_llm, "r1", tickers=["ACME"], full_refresh=False)
    con.execute("UPDATE extracted_facts SET model = 'fake-model-20261201'")   # provider returned a dated id
    assert extraction_plan(con, fake_llm, [ACCESSION]) == ([], [ACCESSION])


def test_incomplete_extraction_is_not_cached(con, fake_llm):
    extract_all(con, fake_llm, "r1", tickers=["ACME"], full_refresh=False)
    con.execute("DELETE FROM extracted_facts WHERE metric = 'revenue'")
    assert extraction_plan(con, fake_llm, [ACCESSION]) == ([ACCESSION], [])


class InvalidLLM:
    """Calls the tool with output that fails validation."""
    provider, model = "fake", "fake-model"

    def complete(self, **kw):
        return LLMResponse(model=self.model, provider=self.provider, usage=Usage(10, 10), tool_calls=[
            ToolCall("t", "record_financial_metrics", {"currency": "USD", "metrics": [{"metric": "not_a_metric"}]})])


def test_invalid_output_fails_the_filing_and_it_is_retried(con, fake_llm):
    stats = {}
    assert extract_all(con, InvalidLLM(), "bad", tickers=["ACME"], full_refresh=False, stats=stats) == 0
    assert stats["failed"] == 1
    assert con.execute("SELECT count(*) FROM extracted_facts").fetchone()[0] == 0   # nothing stored, nothing cached
    assert extract_all(con, fake_llm, "good", tickers=["ACME"], full_refresh=False) == len(METRICS)


def test_empty_incremental_run_skips_the_later_steps(con, fake_llm, monkeypatch, capsys):
    monkeypatch.setattr(cli, "connect", lambda: con)
    import src.llm
    monkeypatch.setattr(src.llm, "get_llm", lambda: fake_llm)
    cli.main(["extract", "--run-id", "first", "--tickers", "ACME"])
    cli.main(["extract", "--run-id", "second", "--tickers", "ACME"])          # nothing new to extract
    capsys.readouterr()
    assert cli._latest_run(con) == "second"
    cli.main(["reconcile"])                                                    # picks the latest run: skipped
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "skipped" and out["run_id"] == "second"
    assert con.execute("SELECT status FROM pipeline_runs WHERE run_id = 'second:reconcile'").fetchone()[0] == "skipped"
    assert con.execute("SELECT count(*) FROM reconciliation_results").fetchone()[0] == 0


def test_evaluation_ignores_labels_for_filings_not_in_the_run(con, fake_llm):
    from src.reconciliation.reconciler import reconcile
    extract_all(con, fake_llm, "r", tickers=["ACME"])
    reconcile(con, "r")
    labels = [{"accession": ACCESSION, "ticker": "ACME", "form_type": "10-K", "metric": "revenue", "not_reported": False,
               "true_value": 97_690e6, "true_unit_scale": "millions", "true_period_end": "2025-12-31",
               "true_period_months": 12},
              {"accession": "other-filing", "ticker": "ACME", "form_type": "10-Q", "metric": "revenue",
               "not_reported": False, "true_value": 1.0, "true_unit_scale": None, "true_period_end": None,
               "true_period_months": None}]
    m = label_metrics(con, "r", labels)
    assert m["labeled_cases"] == 1 and m["labels_for_filings_not_in_run"] == 1 and m["case_accuracy"] == 1.0
    m = label_metrics(con, "no-such-run", labels)
    assert m["labeled_cases"] == 0 and "full-refresh" in m["note"]


def test_current_view_picks_the_latest_extraction(con, fake_llm):
    extract_all(con, fake_llm, "old", tickers=["ACME"])
    extract_all(con, fake_llm, "new", tickers=["ACME"])
    runs = {r for (r,) in con.execute("SELECT DISTINCT run_id FROM current_extracted_facts").fetchall()}
    assert runs == {"new"}
    assert con.execute("SELECT count(*) FROM current_extracted_facts").fetchone()[0] == len(METRICS)
