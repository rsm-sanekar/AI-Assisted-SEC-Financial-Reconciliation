"""Citations are checked against the database, and causes the data proves are found without a model."""
from conftest import ACCESSION

from src.agent.citations import validate_citations
from src.agent.rules import rule_finding

QUOTE = "Total revenues | 97,690 | 96,773"


def test_real_citations_verify(pipeline_con):
    ok, checks = validate_citations(pipeline_con, ACCESSION, [
        {"source": "filing_text", "chunk_id": 0, "quote": QUOTE},
        {"source": "xbrl", "concept": "us-gaap:Revenues", "period_start": "2025-01-01", "period_end": "2025-12-31",
         "value": 97_690_000_000}])
    assert ok and all(c["valid"] for c in checks)


def test_made_up_citations_are_caught(pipeline_con):
    cases = [
        ({"source": "filing_text", "chunk_id": 0, "quote": "Total revenues | 99,999"}, "not found in the filing"),
        ({"source": "filing_text", "chunk_id": 42, "quote": QUOTE}, "doesn't exist"),
        ({"source": "filing_text", "reference": "chunk 0: revenue line"}, "free-text reference only"),
        ({"source": "xbrl", "concept": "Revenues", "period_end": "2025-12-31", "value": 1_000}, "not 1,000"),
        ({"source": "xbrl", "concept": "us-gaap:Goodwill", "period_end": "2025-12-31"}, "has no fact"),
        ({"source": "xbrl", "concept": "us-gaap:Revenues"}, "needs a concept and a period_end"),
        ({"source": "a hunch"}, "unknown source"),
    ]
    for citation, why in cases:
        ok, checks = validate_citations(pipeline_con, ACCESSION, [citation])
        assert not ok and why in checks[0]["why"], (citation, checks)
    assert validate_citations(pipeline_con, ACCESSION, [])[0] is False  # a finding must cite something


def _row(**kw):
    base = {"reconciliation_id": "r", "accession": ACCESSION, "metric": "revenue", "status": "mismatch",
            "llm_value": None, "xbrl_value": 97_690_000_000, "xbrl_tag": "Revenues", "x_start": None,
            "x_end": None, "llm_end": None, "llm_months": None, "source_text": QUOTE, "citation_found": True,
            "chunk_id": 0, "xbrl_row_label": None}
    from datetime import date
    base.update(x_start=date(2025, 1, 1), x_end=date(2025, 12, 31))
    return {**base, **kw}


def test_rules_prove_sign_and_period(pipeline_con, facts):
    from src.ingestion.fact_history import merge_fact_history
    for obs in facts["facts"]["us-gaap"]["Revenues"]["units"]["USD"]:
        obs["filed"] = "2026-02-01"
    merge_fact_history(pipeline_con, "0000000001", facts)  # the company's XBRL history, prior year included
    sign = rule_finding(pipeline_con, _row(reason="sign_flip", llm_value=-97_690_000_000, review_reasons="sign_mismatch"))
    assert sign["cause"] == "sign_error" and sign["recommended_value"] == 97_690_000_000

    from datetime import date
    period = rule_finding(pipeline_con, _row(reason="period_mismatch", llm_value=25_000_000_000,
                                             llm_end=date(2025, 12, 31), llm_months=3,
                                             review_reasons="period_mismatch,low_confidence"))
    assert period["cause"] == "wrong_reporting_period" and "3 months" in period["explanation"]

    # the prior-year value of the same concept, tagged in the company's XBRL: another column, proven
    prior = rule_finding(pipeline_con, _row(reason="material_difference", llm_value=96_773_000_000,
                                            review_reasons="value_differs_from_xbrl,value_not_tagged_in_filing"))
    assert prior["cause"] == "wrong_reporting_period" and "2024-12-31" in prior["explanation"]
    ok, _ = validate_citations(pipeline_con, ACCESSION, prior["citations"])
    assert ok


def test_rules_leave_unexplained_rows_to_the_agent(pipeline_con):
    # an unexplained difference, or a scale error whose quote isn't in the filing: not proven, so no rule
    assert rule_finding(pipeline_con, _row(reason="material_difference", llm_value=90_000_000_000,
                                           review_reasons="value_differs_from_xbrl")) is None
    assert rule_finding(pipeline_con, _row(reason="unit_scale_mismatch", llm_value=97_690_000,
                                           review_reasons="unit_mismatch,no_verified_citation")) is None
