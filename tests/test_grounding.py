"""Grounding: tie each extracted value to the row and concept the company tagged."""
from datetime import date

import pytest

from conftest import ACCESSION, FIXTURES
from src.db import upsert
from src.extraction.structured_extractor import extract_all
from src.ingestion.inline_xbrl import parse_inline_facts, store_inline_facts
from src.reconciliation.grounding import ground, load_filing_facts, quote_is_row, tagged_row_label
from src.reconciliation.reconciler import reconcile, review_reasons, fallback_concept_unverified

FY = date(2025, 12, 31)


@pytest.fixture
def facts():
    return [f for f in parse_inline_facts((FIXTURES / "sample_inline_10k.htm").read_bytes())
            if not f["dimensional"] and f["unit"] == "USD"]


@pytest.mark.parametrize("quote,label,row,expected", [
    ("Total revenues | 97,690 | 96,773", "Total revenues", "Total revenues | 97,690 | 96,773", True),
    ("Total assets | 122,070 | 106,618", "Total assets (a)", "Total assets (a) | 122,070 | 106,618", True),  # footnote
    ("Total revenues | 97,690", "Total revenues", "Total revenues | 97,690 | 96,773", True),   # shortened quote
    ("Total revenues", "Total revenues", "Total revenues | 97,690 | 96,773", True),           # label only
    # same label, different table (a reconciliation in management's discussion)
    ("Total revenues | 97,690 | 1,000 | 98,690", "Total revenues", "Total revenues | 97,690 | 96,773", False),
    ("Total revenues | 96,773 | 97,690", "Total revenues", "Total revenues | 97,690 | 96,773", False),  # order
    ("Revenues | 97,690", "Total revenues", "Total revenues | 97,690 | 96,773", False),
    ("", "Total revenues", "Total revenues | 97,690", False),
])
def test_quote_is_row(quote, label, row, expected):
    assert quote_is_row(quote, label, row) is expected


def test_cited_row_names_the_companys_concept(facts):
    g = ground(facts, 5_000e6, FY, 12, "duration", "Purchases of property and equipment | ( 5,000 ) | ( 4,100 )")
    assert g == {"grounding": "cited_row", "cited_concepts": ["us-gaap:PaymentsToAcquireProductiveAssets"]}
    # one printed number carrying two concepts: both are reported
    g = ground(facts, 7_130e6, FY, 12, "duration", "Net income | 7,130 | 14,997")
    assert g["cited_concepts"] == ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss"]


def test_value_quoted_from_another_table(facts):
    g = ground(facts, 97_690e6, FY, 12, "duration", "Total revenues | 97,690 | 1,000 | 98,690")
    assert g == {"grounding": "other_row", "cited_concepts": ["us-gaap:Revenues"]}


def test_wrong_column_on_a_tagged_row(facts):
    # 14,997 is on the quoted row, but tagged for 2024, not for the 2025 period the model reported
    g = ground(facts, 14_997e6, FY, 12, "duration", "Net income | 7,130 | 14,997")
    assert g["grounding"] == "row_value_differs"
    # wrong scale: 7,076 read as ones
    assert ground(facts, 7_076, FY, 12, "duration", "Income from operations | 7,076 | 8,891")["grounding"] == "row_value_differs"


def test_untagged_and_unavailable(facts):
    assert ground(facts, 1.0, FY, 12, "duration", "Something else | 1")["grounding"] == "not_tagged"
    assert ground(None, 97_690e6, FY, 12, "duration", "Total revenues | 97,690")["grounding"] == "no_inline_xbrl"
    assert ground(facts, None, FY, 12, "duration", None)["grounding"] is None


def test_period_kind_matters(facts):
    # a balance sheet value only grounds to an instant fact, a flow value only to a duration of the right length
    assert ground(facts, 122_070e6, FY, None, "instant", "Total assets (a) | 122,070 | 106,618")["grounding"] == "cited_row"
    assert ground(facts, 97_690e6, FY, 3, "duration", "Total revenues | 97,690 | 96,773")["grounding"] == "row_value_differs"


def test_fallback_concept_needs_evidence_from_the_filing():
    fallback = "PaymentsToAcquireProductiveAssets"     # a fallback concept for capital_expenditures
    exact = "PaymentsToAcquirePropertyPlantAndEquipment"
    assert not fallback_concept_unverified("capital_expenditures", exact, None, [])
    assert fallback_concept_unverified("capital_expenditures", fallback, None, [])
    assert fallback_concept_unverified("capital_expenditures", fallback, "other_row", [f"us-gaap:{fallback}"])
    assert fallback_concept_unverified("capital_expenditures", fallback, "cited_row", ["us-gaap:PaymentsToAcquireOtherProductiveAssets"])
    assert not fallback_concept_unverified("capital_expenditures", fallback, "cited_row", [f"us-gaap:{fallback}"])


def test_untagged_value_is_a_review_reason_unless_xbrl_agrees():
    mismatch = {"status": "missing_xbrl", "reason": "no_matching_xbrl_fact", "difference_percentage": None}
    assert "value_not_tagged_in_filing" in review_reasons(mismatch, 0.9, True, False, "not_tagged")
    match = {"status": "match", "reason": "within_rounding_tolerance", "difference_percentage": 0.0}
    assert review_reasons(match, 0.9, True, False, "other_row") == []


def test_tagged_row_label_prefers_the_quoted_row(facts):
    quoted = "Total revenues | 97,690 | 96,773"
    assert tagged_row_label(facts, "us-gaap:Revenues", 97_690e6, FY, 12, "duration", quoted) == "Total revenues"
    assert tagged_row_label(facts, "us-gaap:Assets", 122_070e6, FY, None, "instant") == "Total assets (a)"
    assert tagged_row_label(facts, "us-gaap:Assets", 1.0, FY, None, "instant") is None


def test_reconcile_records_grounding_end_to_end(con, fake_llm):
    store_inline_facts(con, ACCESSION, (FIXTURES / "sample_inline_10k.htm").read_bytes(), "x")
    xbrl = [("revenue", "Revenues", 97_690e6, date(2025, 1, 1)), ("total_assets", "Assets", 122_070e6, None),
            ("net_income", "NetIncomeLoss", 7_130e6, date(2025, 1, 1))]
    upsert(con, "xbrl_facts", [{"cik": "0000000001", "accession": ACCESSION, "metric": m, "xbrl_tag": t, "unit": "USD",
                                "value": v, "period_start": s, "period_end": FY, "fiscal_year": 2025,
                                "fiscal_period": "FY", "form_type": "10-K"} for m, t, v, s in xbrl], ["accession", "metric"])
    extract_all(con, fake_llm, "g", tickers=["ACME"])
    reconcile(con, "g")
    r = {m: (g, c, reasons) for m, g, c, reasons in con.execute(
        "SELECT metric, grounding, cited_concepts, review_reasons FROM reconciliation_results WHERE run_id = 'g'").fetchall()}
    assert r["revenue"][:2] == ("cited_row", "us-gaap:Revenues")
    assert r["total_assets"][:2] == ("cited_row", "us-gaap:Assets")
    # the fake model took the prior-year column: the quoted row is tagged, the value is not this year's
    assert r["net_income"][0] == "row_value_differs" and "value_not_tagged_in_filing" in r["net_income"][2]
    assert r["cash_and_equivalents"][0] is None          # nothing extracted, nothing to ground
    label = con.execute("SELECT xbrl_row_label FROM reconciliation_results WHERE run_id = 'g' AND metric = 'net_income'").fetchone()[0]
    assert label == "Net income"


def test_filings_without_inline_xbrl_get_no_evidence(con):
    assert load_filing_facts(con, [ACCESSION]) == {ACCESSION: None}
    store_inline_facts(con, ACCESSION, (FIXTURES / "sample_inline_10k.htm").read_bytes(), "x")
    loaded = load_filing_facts(con, [ACCESSION])[ACCESSION]
    assert loaded and all(f["concept"] for f in loaded)
    assert not any(f["concept"] == "us-gaap:Revenues" and f["value"] == 80_000e6 for f in loaded)  # dimensional excluded


def test_agent_can_look_up_tagged_facts(con):
    import json
    from src.agent.tools import TOOL_SPECS, run_tool
    assert "find_tagged_facts" in [t["name"] for t in TOOL_SPECS]
    assert "error" in json.loads(run_tool(con, "find_tagged_facts", {"accession": ACCESSION, "value": 1}))  # not parsed yet
    store_inline_facts(con, ACCESSION, (FIXTURES / "sample_inline_10k.htm").read_bytes(), "x")
    by_value = json.loads(run_tool(con, "find_tagged_facts", {"accession": ACCESSION, "value": -5_000e6}))
    assert [f["concept"] for f in by_value] == ["us-gaap:PaymentsToAcquireProductiveAssets"]
    by_label = json.loads(run_tool(con, "find_tagged_facts", {"accession": ACCESSION, "row_label_contains": "receivable"}))
    assert {f["concept"] for f in by_label} == {"acme:AccruedInterestAndAccountsReceivable"}
    by_concept = json.loads(run_tool(con, "find_tagged_facts", {"accession": ACCESSION, "concept": "US-GAAP:ASSETS"}))
    assert len(by_concept) == 2
    assert "error" in json.loads(run_tool(con, "find_tagged_facts", {"accession": ACCESSION}))
