"""Checks beyond the XBRL comparison: sign, periods across filings, year-over-year review, restated comparatives,
and the cross-statement tie-outs in the ontology."""
from datetime import date


from conftest import PIPELINE_RUN
from src.reconciliation.identities import check_rule
from src.reference_data import identity_rules, ontology
from src.validation.checks import check_value

M = 1e6


def fact(concept, value, end, start=None, decimals="-6", table=1, row="row"):
    return {"concept": f"us-gaap:{concept}", "value": value, "period_start": start, "period_end": end,
            "is_instant": start is None, "decimals": decimals, "row_label": row, "row_text": row, "table_index": table}


def x(metric, value, end, months, form="10-Q", concept="Revenues", fy_start=None):
    return {"metric": metric, "value": value, "period_end": end, "period_months": months, "form_type": form,
            "concept": concept, "fy_start": fy_start}


def by_name(rows):
    return {r["check_name"]: r for r in rows}


Q2_END = date(2026, 6, 30)


def test_sign_rule():
    rows = by_name(check_value(x("revenue", -5 * M, Q2_END, 3), [], [], None))
    assert rows["non_negative"]["status"] == "fail"
    assert "non_negative" not in by_name(check_value(x("net_income", -5 * M, Q2_END, 3), [], [], None))


def test_quarters_add_up_to_year_to_date():
    q1 = [(date(2026, 1, 1), date(2026, 3, 31), 90 * M, "acc-q1")]
    ytd = [fact("Revenues", 190 * M, Q2_END, date(2026, 1, 1))]
    ok = by_name(check_value(x("revenue", 100 * M, Q2_END, 3), q1, [], ytd))["quarterly_additivity"]
    assert ok["status"] == "pass" and ok["expected"] == 190 * M
    bad = by_name(check_value(x("revenue", 100 * M, Q2_END, 3), q1, [], [fact("Revenues", 200 * M, Q2_END, date(2026, 1, 1))]))
    assert bad["quarterly_additivity"]["status"] == "fail" and "6-month" in bad["quarterly_additivity"]["explanation"]
    # Q3 needs two earlier quarters; with one missing nothing is assumed
    q3 = by_name(check_value(x("revenue", 100 * M, date(2026, 9, 30), 3), q1, [],
                             [fact("Revenues", 290 * M, date(2026, 9, 30), date(2026, 1, 1))]))
    assert q3["quarterly_additivity"]["status"] == "not_checkable"


def test_implied_fourth_quarter_and_cumulative_year_to_date():
    fy = date(2025, 12, 31)
    nine = [(date(2025, 1, 1), date(2025, 9, 30), 300 * M, "acc-q3")]
    ok = by_name(check_value(x("revenue", 400 * M, fy, 12, "10-K", fy_start=date(2025, 1, 1)), nine, [], None))
    assert ok["implied_fourth_quarter"]["status"] == "pass" and "fourth quarter 100,000,000" in ok["implied_fourth_quarter"]["explanation"]
    bad = by_name(check_value(x("revenue", 280 * M, fy, 12, "10-K", fy_start=date(2025, 1, 1)), nine, [], None))
    assert bad["implied_fourth_quarter"]["status"] == "fail"
    three = [(date(2026, 1, 1), date(2026, 3, 31), 60 * M, "acc-q1")]
    capex = by_name(check_value(x("capital_expenditures", 50 * M, Q2_END, 6, concept="PaymentsToAcquirePropertyPlantAndEquipment",
                                  fy_start=date(2026, 1, 1)), three, [], None))
    assert capex["cumulative_ytd_grows"]["status"] == "fail"


def test_year_over_year_review_flags_but_does_not_fail():
    prior = [(None, date(2025, 6, 30), 100 * M, "acc-prior")]
    rows = by_name(check_value(x("total_assets", 200 * M, Q2_END, None, concept="Assets"), prior, [], None))
    yoy = rows["year_over_year"]
    assert (yoy["status"], yoy["severity"]) == ("flag", "warn") and "+100%" in yoy["explanation"]
    calm = by_name(check_value(x("total_assets", 110 * M, Q2_END, None, concept="Assets"), prior, [], None))
    assert calm["year_over_year"]["status"] == "pass"


def test_restated_comparative_is_flagged_with_both_values():
    facts = [fact("Assets", 95 * M, date(2025, 6, 30))]
    original = [(None, date(2025, 6, 30), 90 * M, "0000000001-25-000002")]
    rows = by_name(check_value(x("total_assets", 120 * M, Q2_END, None, concept="Assets"), [], original, facts))
    c = rows["prior_year_as_originally_reported"]
    assert c["status"] == "flag" and "originally reported as 90,000,000" in c["explanation"]
    same = by_name(check_value(x("total_assets", 120 * M, Q2_END, None, concept="Assets"), [],
                               [(None, date(2025, 6, 30), 95 * M, "a")], facts))
    assert same["prior_year_as_originally_reported"]["status"] == "pass"


FY = date(2025, 12, 31)
FY0 = date(2025, 1, 1)


def rule(name):
    return next(r for r in identity_rules().rules if r.name == name)


def v(**metrics):
    kinds = {"net_income": 12, "operating_cash_flow": 12, "revenue": 12}
    return {m: {"value": val, "period_end": FY, "period_months": kinds.get(m)} for m, val in metrics.items()}


def test_net_income_ties_to_cash_flow_statement_with_noncontrolling_interests():
    facts = [fact("ProfitLoss", 7_130 * M, FY, FY0), fact("NetIncomeLossAttributableToNoncontrollingInterest", 40 * M, FY, FY0)]
    r = check_rule(rule("net_income_ties_to_cash_flow_statement"), v(net_income=7_090 * M), facts)
    assert r["status"] == "pass_explained" and r["category"] == "tie_out"
    # a value from the wrong line doesn't tie, and the gap isn't the NCI share
    assert check_rule(rule("net_income_ties_to_cash_flow_statement"), v(net_income=6_500 * M), facts)["status"] == "fail"
    # a company that doesn't tag consolidated net income: nothing to tie to
    assert check_rule(rule("net_income_ties_to_cash_flow_statement"), v(net_income=7_090 * M), facts[1:])["status"] == "not_checkable"


def test_cash_flow_statement_foots_to_the_change_in_cash():
    facts = [fact("NetCashProvidedByUsedInInvestingActivities", -8_000 * M, FY, FY0),
             fact("NetCashProvidedByUsedInFinancingActivities", -3_000 * M, FY, FY0),
             fact("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
                  1_950 * M, FY, FY0),
             fact("EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", -50 * M, FY, FY0)]
    r = check_rule(rule("cash_flow_statement_foots"), v(operating_cash_flow=13_000 * M), facts)
    assert r["status"] == "pass_explained" and "EffectOfExchangeRate" in r["explanation"]
    assert check_rule(rule("cash_flow_statement_foots"), v(operating_cash_flow=12_000 * M), facts)["status"] == "fail"


def test_gross_profit_foots_and_precision_tolerance():
    facts = [fact("CostOfGoodsAndServicesSold", 60_000 * M, FY, FY0), fact("GrossProfit", 40_000 * M, FY, FY0)]
    assert check_rule(rule("gross_profit_foots"), v(revenue=100_000 * M), facts)["status"] == "pass"
    assert check_rule(rule("gross_profit_foots"), v(revenue=100_002 * M), facts)["status"] == "pass"   # printed rounding
    assert check_rule(rule("gross_profit_foots"), v(revenue=100_054 * M), facts)["status"] == "flag"   # 0.05%: still wrong (a warn rule flags)


def test_ontology_is_consistent():
    o = ontology()
    assert {r.category for r in o.relationships} == {"identity", "tie_out"}
    assert all(r.metrics for r in o.relationships)


def test_checks_run_in_reconcile(pipeline_con):
    rows = pipeline_con.execute("SELECT category, count(*) FROM validation_results WHERE run_id = ? GROUP BY 1",
                                [PIPELINE_RUN]).fetchall()
    assert dict(rows).get("sign", 0) > 0
    cats = {r[0] for r in pipeline_con.execute("SELECT DISTINCT category FROM identity_checks").fetchall()}
    assert cats == {"identity", "tie_out"}
