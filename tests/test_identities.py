"""Accounting identity checks on extracted values."""
from datetime import date

import pytest

from conftest import ACCESSION
from src.reconciliation.identities import check_rule, explain_difference, failed_metrics
from src.reference_data import IdentityRule, identity_rules

BS = date(2025, 12, 31)


def rule(name):
    return next(r for r in identity_rules().rules if r.name == name)


def vals(**metrics):
    return {m: {"value": v, "period_end": BS, "period_months": None} for m, v in metrics.items()}


def tagged(concept, value, table=7, row="row", decimals="-6"):
    return {"concept": f"us-gaap:{concept}", "value": value, "period_end": BS, "period_start": None,
            "is_instant": True, "table_index": table, "row_label": row, "decimals": decimals}


def test_rules_file_is_valid_and_uses_known_metrics():
    r = identity_rules()
    assert r.version and {x.name for x in r.rules} >= {"balance_sheet_balances", "liabilities_plus_equity"}
    with pytest.raises(ValueError):
        IdentityRule(name="x", description="d", kind="less_or_equal", lhs=[{"metric": "a"}], rhs=[{"metric": "b"}],
                     tolerance=0.001, severity="error", explained_by=["MinorityInterest"])


def test_balance_sheet_balances_and_scale_slip():
    ok = check_rule(rule("balance_sheet_balances"), vals(total_assets=137_806e6, total_liabilities_and_equity=137_806e6), [])
    assert ok["status"] == "pass"
    # the model forgot "in millions" on one side
    bad = check_rule(rule("balance_sheet_balances"), vals(total_assets=137_806, total_liabilities_and_equity=137_806e6), [])
    assert bad["status"] == "fail"


def test_rounding_within_tolerance_passes():
    r = check_rule(rule("balance_sheet_balances"), vals(total_assets=100_001e6, total_liabilities_and_equity=100_000e6), [])
    assert r["status"] == "pass"


def test_gap_explained_only_by_the_filings_own_tags():
    v = vals(total_liabilities=54_941e6, stockholders_equity=82_137e6, total_liabilities_and_equity=137_806e6)
    facts = [tagged("RedeemableNoncontrollingInterestEquityCarryingAmount", 58e6, row="Redeemable NCI"),
             tagged("MinorityInterest", 670e6, row="Noncontrolling interests"),
             tagged("Assets", 137_806e6)]
    r = check_rule(rule("liabilities_plus_equity"), v, facts)
    assert r["status"] == "pass_explained"
    assert "MinorityInterest" in r["explanation"] and "Redeemable" in r["explanation"]
    # only part of the gap tagged: the rest stays unexplained, even though it is inside the 0.1% tolerance
    r = check_rule(rule("liabilities_plus_equity"), v, facts[1:])
    assert r["status"] == "fail"
    # without inline XBRL there is no evidence, so it fails rather than guessing
    assert check_rule(rule("liabilities_plus_equity"), v, None)["status"] == "fail"


def test_items_must_come_from_one_table():
    v = vals(total_liabilities=100e9, stockholders_equity=50e9, total_liabilities_and_equity=151e9)
    split = [tagged("MinorityInterest", 0.6e9, table=1), tagged("RedeemableNoncontrollingInterestEquityCarryingAmount", 0.4e9, table=2)]
    assert check_rule(rule("liabilities_plus_equity"), v, split)["status"] == "fail"
    together = [dict(f, table_index=1) for f in split]
    assert check_rule(rule("liabilities_plus_equity"), v, together)["status"] == "pass_explained"


def test_wrong_line_for_total_liabilities_is_caught():
    # the model took total current liabilities instead of total liabilities
    v = vals(total_liabilities=165_631e6, stockholders_equity=112_093e6, total_liabilities_and_equity=404_548e6)
    assert check_rule(rule("liabilities_plus_equity"), v, [tagged("MinorityInterest", 0)])["status"] == "fail"


def test_negative_equity_still_balances():
    v = vals(total_liabilities=60e9, stockholders_equity=-5e9, total_liabilities_and_equity=55e9)
    assert check_rule(rule("liabilities_plus_equity"), v, [])["status"] == "pass"


def test_component_within_total():
    r = rule("cash_within_total_assets")
    assert check_rule(r, vals(cash_and_equivalents=16e9, total_assets=137e9), [])["status"] == "pass"
    assert check_rule(r, vals(cash_and_equivalents=16e12, total_assets=137e9), [])["status"] == "fail"


def test_not_checkable_when_a_line_is_not_reported():
    r = check_rule(rule("liabilities_plus_equity"), vals(stockholders_equity=1e9, total_liabilities_and_equity=2e9), [])
    assert r["status"] == "not_checkable" and r["missing_metrics"] == "total_liabilities"


def test_terms_from_different_dates_fail():
    v = vals(total_assets=1e9, total_liabilities_and_equity=1e9)
    v["total_assets"]["period_end"] = date(2024, 12, 31)
    r = check_rule(rule("balance_sheet_balances"), v, [])
    assert r["status"] == "fail" and "different periods" in r["explanation"]


def test_explain_difference_prefers_an_exact_set():
    items = [tagged("MinorityInterest", 670e6), tagged("RedeemableNoncontrollingInterestEquityCarryingAmount", 58e6),
             tagged("CommitmentsAndContingencies", 0.0)]
    combo = explain_difference(728e6, 3, items)
    assert {f["concept"] for f in combo} >= {"us-gaap:MinorityInterest", "us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount"}
    assert explain_difference(500e6, 3, items) is None


def test_failed_identity_sends_its_metrics_to_review(con, fake_llm):
    from src.extraction.structured_extractor import extract_all
    from src.reconciliation.reconciler import reconcile
    extract_all(con, fake_llm, "r", tickers=["ACME"])
    # add the support lines as if extracted: total liabilities and equity that does not match total assets
    con.execute("""UPDATE extracted_facts SET value = 120000000000, period_end = ?, not_found = false, omitted = false,
                   citation_found = true, source_text = 'Total liabilities and equity | 120,000', confidence = 0.9
                   WHERE run_id = 'r' AND accession = ? AND metric = 'total_liabilities_and_equity'""", [BS, ACCESSION])
    reconcile(con, "r")
    status = dict(con.execute("SELECT rule, status FROM identity_checks WHERE run_id = 'r'").fetchall())
    assert status["balance_sheet_balances"] == "fail"
    assert status["liabilities_plus_equity"] == "not_checkable"       # no stockholders' equity extracted
    flagged = dict(con.execute("""SELECT metric, review_reasons FROM reconciliation_results
                                  WHERE run_id = 'r' AND metric IN ('total_assets', 'total_liabilities_and_equity')""").fetchall())
    assert all("identity_failed:balance_sheet_balances" in v for v in flagged.values())
    rows = con.execute("SELECT count(*) FROM identity_checks WHERE run_id = 'r'").fetchone()[0]
    assert rows == len(identity_rules().rules)                         # one row per rule per filing, rerun-safe
    reconcile(con, "r")
    assert con.execute("SELECT count(*) FROM identity_checks WHERE run_id = 'r'").fetchone()[0] == rows


def test_warn_rules_do_not_send_to_review():
    rows = [{"accession": "a", "rule": "operating_income_within_revenue", "status": "fail", "severity": "warn"},
            {"accession": "a", "rule": "balance_sheet_balances", "status": "fail", "severity": "error"}]
    out = failed_metrics(rows)
    assert ("a", "operating_income") not in out and out[("a", "total_assets")] == ["balance_sheet_balances"]
