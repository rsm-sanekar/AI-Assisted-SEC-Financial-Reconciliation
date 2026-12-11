"""The financial ontology as data: reference tables, company mappings learned from evidence, the semantic layer."""
from pathlib import Path

import pytest

from conftest import ACCESSION, PIPELINE_RUN
from src.ingestion.inline_xbrl import store_inline_facts
from src.ontology.layer import accepted_concepts, build_semantic_facts, learn_mappings, refresh_ontology
from src.reconciliation.reconciler import reconcile, fallback_concept_unverified
from src.reference_data import CompanyMappings, ontology


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def grounded(pipeline_con):
    """The fixture run with the filing's inline XBRL parsed, so values can be tied to the lines they came from."""
    store_inline_facts(pipeline_con, ACCESSION, (FIXTURES / "sample_inline_10k.htm").read_bytes(), "x")
    reconcile(pipeline_con, PIPELINE_RUN)
    return pipeline_con


@pytest.fixture
def one_filing_is_enough(monkeypatch):
    monkeypatch.setattr(ontology().mapping_policy, "min_filings", 1)


def mappings(con):
    return {(r[0], r[1]): (r[2], r[3]) for r in con.execute(
        "SELECT metric, concept, status, decided_by FROM company_concept_mappings").fetchall()}


def test_reference_tables_mirror_the_yaml(pipeline_con):
    out = refresh_ontology(pipeline_con)
    assert out["relationships"] == len(ontology().relationships)
    row = pipeline_con.execute("SELECT lhs, rhs, category FROM ref_relationships WHERE rule = 'gross_profit_foots'").fetchone()
    assert row == ("revenue - [cost_of_revenue]", "[gross_profit]", "identity")
    assert pipeline_con.execute("SELECT non_negative FROM ref_metrics WHERE metric = 'revenue'").fetchone() == (True,)


def test_mappings_need_evidence_from_enough_filings(grounded, one_filing_is_enough):
    pipeline_con = grounded
    # the fixture filing's revenue was quoted from its tagged line and matched XBRL
    got = mappings(pipeline_con)
    assert got[("revenue", "us-gaap:Revenues")] == ("candidate", "evidence_rule")  # built with the default of 2
    learn_mappings(pipeline_con)
    got = mappings(pipeline_con)
    assert got[("revenue", "us-gaap:Revenues")] == ("accepted", "evidence_rule")
    label = pipeline_con.execute("SELECT printed_label FROM company_concept_mappings WHERE metric = 'revenue'").fetchone()[0]
    assert label == "Total revenues"
    assert ("ACME", "revenue", "us-gaap:Revenues") in accepted_concepts(pipeline_con)


def test_a_person_can_overrule_the_evidence(grounded, one_filing_is_enough, monkeypatch):
    pipeline_con = grounded
    decisions = CompanyMappings.model_validate({"version": "t", "overrides": [
        {"ticker": "ACME", "metric": "revenue", "concept": "us-gaap:Revenues", "decision": "reject", "note": "test"},
        {"ticker": "ACME", "metric": "capital_expenditures", "concept": "us-gaap:PaymentsToAcquireProductiveAssets",
         "decision": "accept", "note": "the company's purchases of property and equipment line"}]})
    monkeypatch.setattr("src.ontology.layer.company_mappings", lambda: decisions)
    learn_mappings(pipeline_con)
    got = mappings(pipeline_con)
    assert got[("revenue", "us-gaap:Revenues")] == ("rejected", "person")
    assert got[("capital_expenditures", "us-gaap:PaymentsToAcquireProductiveAssets")] == ("accepted", "person")
    # a fallback concept the company is known to use no longer needs a person each time
    assert fallback_concept_unverified("capital_expenditures", "PaymentsToAcquireProductiveAssets", None, [])
    assert not fallback_concept_unverified("capital_expenditures", "PaymentsToAcquireProductiveAssets", None, [], company_uses_it=True)


def test_semantic_layer_applies_restatements(pipeline_con):
    con = pipeline_con
    n = build_semantic_facts(con)
    assert n > 0
    rev = con.execute("""SELECT value, as_filed_value, restated, concept, period_months, statement
                         FROM semantic_facts WHERE ticker = 'ACME' AND metric = 'revenue'""").fetchone()
    assert rev[:3] == (97_690e6, 97_690e6, False) and rev[3] == "us-gaap:Revenues" and rev[4] == 12
    # a later filing restated the year's revenue: the semantic layer shows today's value and keeps the as-filed one
    cik, start, end = con.execute("""SELECT cik, period_start, period_end FROM semantic_facts
                                     WHERE ticker = 'ACME' AND metric = 'revenue'""").fetchone()
    con.execute("""INSERT INTO xbrl_fact_history (version_id, cik, concept, unit, period_start, period_end, value,
                   first_accession, valid_from, is_current, change_type)
                   VALUES ('v1', ?, 'Revenues', 'USD', ?, ?, 97700e6, 'later', DATE '2026-11-01', true, 'revision')""",
                [cik, start, end])
    build_semantic_facts(con)
    assert con.execute("""SELECT value, as_filed_value, restated FROM semantic_facts
                          WHERE ticker = 'ACME' AND metric = 'revenue'""").fetchone() == (97_700e6, 97_690e6, True)
