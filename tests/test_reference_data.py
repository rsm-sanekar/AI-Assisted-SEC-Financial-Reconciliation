"""Reference data is validated, versioned and drives the pipeline; nothing company-specific lives in code."""
from datetime import date

import pytest
from pydantic import ValidationError

from src.config import DEFINITIONS_VERSION, METRICS
from src.extraction.structured_extractor import PROMPT_VERSION, SYSTEM
from src.ingestion.filing_downloader import history_start, looks_like_successor, record_issue
from src.reference_data import MetricDefinitions, metric_definitions, price_for


def test_metrics_come_from_reference_data():
    defs = metric_definitions()
    assert DEFINITIONS_VERSION == defs.version
    assert set(METRICS) == set(defs.metrics)
    assert METRICS["total_assets"]["tags"] == defs.metrics["total_assets"].xbrl_concepts


def test_prompt_is_built_from_definitions_and_has_no_company_names():
    assert METRICS["total_liabilities"]["definition"] in SYSTEM
    for name in ["Amazon", "JPM", "JPMorgan", "Exxon", "Nike", "Boeing"]:
        assert name not in SYSTEM
    assert len(PROMPT_VERSION) == 12


def test_bad_definition_is_rejected():
    with pytest.raises(ValidationError):
        MetricDefinitions.model_validate({"version": "x", "metrics": {
            "revenue": {"statement": "income_statement", "period_type": "sometimes",
                        "definition": "d", "labels": ["r"], "xbrl_concepts": ["Revenues"]}}})


def test_price_lookup_matches_dated_model_ids():
    assert price_for("claude-sonnet-5-5").input_per_mtok == 2.0
    assert price_for("claude-sonnet-5-5-20260928") is not None
    assert price_for("some-unpriced-model") is None


def test_successor_detection():
    subs = {"filings": {"recent": {"filingDate": ["2026-11-01", "2026-07-02"]}, "files": []}}
    start = history_start(subs)
    assert start == date(2026, 7, 2)
    assert looks_like_successor(start, {"10-K": 0, "10-Q": 2}, 2, today=date(2026, 12, 8))
    assert not looks_like_successor(date(2001, 1, 1), {"10-K": 0, "10-Q": 2}, 2, today=date(2026, 12, 8))
    assert not looks_like_successor(start, {"10-K": 2, "10-Q": 2}, 2, today=date(2026, 12, 8))


def test_issues_are_raised_once(con):
    assert record_issue(con, "possible_successor_entity", "NEWCO", "0000000009", "x") == 1
    assert record_issue(con, "possible_successor_entity", "NEWCO", "0000000009", "x") == 0
    assert con.execute("SELECT status FROM data_issues").fetchall() == [("open",)]


def test_exact_vs_fallback_concepts_drive_the_ambiguity_flag():
    from src.config import METRICS
    # the standard revenue-recognition concept means exactly revenue: not ambiguous
    assert "RevenueFromContractWithCustomerExcludingAssessedTax" in METRICS["revenue"]["exact_tags"]
    # a broader concept is still tried, but is never treated as exact
    assert "PaymentsToAcquireProductiveAssets" in METRICS["capital_expenditures"]["tags"]
    assert "PaymentsToAcquireProductiveAssets" not in METRICS["capital_expenditures"]["exact_tags"]


def test_duration_metrics_must_name_their_interim_period():
    with pytest.raises(ValidationError, match="interim_period"):
        MetricDefinitions.model_validate({"version": "x", "metrics": {
            "revenue": {"statement": "income_statement", "period_type": "duration",
                        "definition": "d", "labels": ["r"], "xbrl_concepts": ["Revenues"]}}})


def test_prompt_names_the_10q_column_per_metric():
    assert "In a 10-Q: the year-to-date column" in SYSTEM
    assert "In a 10-Q: the three months ended column" in SYSTEM


def test_agent_can_read_the_metric_definition():
    import json
    from src.agent.tools import TOOL_SPECS, run_tool
    assert "get_metric_definition" in [t["name"] for t in TOOL_SPECS]
    d = json.loads(run_tool(None, "get_metric_definition", {"metric": "accounts_receivable"}))
    assert "accrued interest" in d["excludes"] and d["definitions_version"] == DEFINITIONS_VERSION
    assert "ReceivablesNetCurrent" in d["fallback_xbrl_concepts"]
    assert "error" in json.loads(run_tool(None, "get_metric_definition", {"metric": "nope"}))
