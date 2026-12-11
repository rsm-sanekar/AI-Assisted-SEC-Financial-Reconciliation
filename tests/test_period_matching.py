from datetime import date

from conftest import ACCESSION
from src.ingestion.xbrl import select_fact
from src.normalization.financial_normalizer import periods_match

END = date(2025, 12, 31)


def test_annual_fact_picks_current_year_not_comparative_or_quarter(facts):
    f = select_fact(facts, "revenue", ACCESSION, END, "10-K")
    assert f["value"] == 97_690_000_000
    assert f["period_months"] == 12


def test_instant_fact_ignores_other_filings(facts):
    assert select_fact(facts, "total_assets", ACCESSION, END, "10-K")["value"] == 122_070_000_000


def test_missing_metric_returns_none(facts):
    assert select_fact(facts, "inventory", ACCESSION, END, "10-K") is None


def test_quarter_preferred_over_ytd_for_10q():
    acc = "q1"
    facts = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [
        {"start": "2025-01-01", "end": "2025-06-30", "val": 200, "accn": acc},
        {"start": "2025-04-01", "end": "2025-06-30", "val": 100, "accn": acc},
    ]}}}}}
    assert select_fact(facts, "revenue", acc, date(2025, 6, 30), "10-Q")["value"] == 100


def test_periods_match_rules():
    assert periods_match(END, END, None, None, "instant")
    assert periods_match(END, END, 12, 12, "duration")
    assert not periods_match(END, END, 3, 12, "duration")
    assert not periods_match(date(2024, 12, 31), END, 12, 12, "duration")


def test_select_fact_uses_given_tags():
    from src.ingestion.xbrl import select_fact
    facts = {"facts": {"us-gaap": {"InventoryFinishedGoodsNetOfReserves": {"units": {"USD": [
        {"end": "2026-05-31", "val": 7_501_000_000, "accn": "n1", "fy": 2026, "fp": "FY", "form": "10-K"}]}}}}}
    assert select_fact(facts, "inventory", "n1", date(2026, 5, 31), "10-K") is None
    got = select_fact(facts, "inventory", "n1", date(2026, 5, 31), "10-K",
                      tags=["InventoryFinishedGoodsNetOfReserves", "InventoryNet"])
    assert got["value"] == 7_501_000_000


def _amazon_like_cash_flow_facts():
    """A 10-Q for fiscal Q3 that tags three columns: the quarter, nine months, and trailing twelve months."""
    def dur(val, start, months):
        return {"start": start, "end": "2026-09-30", "val": val, "accn": "q3", "fy": 2026, "fp": "Q3", "form": "10-Q"}
    facts = [dur(42_422, "2026-07-01", 3), dur(113_841, "2026-01-01", 9), dur(139_000, "2025-10-01", 12)]
    return {"facts": {"us-gaap": {"NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": facts}},
                                  "Revenues": {"units": {"USD": facts}}}}}


def test_10q_cash_flow_uses_year_to_date_not_quarter_or_ttm():
    got = select_fact(_amazon_like_cash_flow_facts(), "operating_cash_flow", "q3", date(2026, 9, 30), "10-Q")
    assert (got["value"], got["period_months"]) == (113_841, 9)


def test_10q_income_statement_uses_the_quarter():
    got = select_fact(_amazon_like_cash_flow_facts(), "revenue", "q3", date(2026, 9, 30), "10-Q")
    assert (got["value"], got["period_months"]) == (42_422, 3)


def test_ytd_months_from_fiscal_period():
    from src.ingestion.xbrl import ytd_months
    assert [ytd_months(p) for p in ["Q1", "Q2", "Q3", "FY", None]] == [3, 6, 9, None, None]
