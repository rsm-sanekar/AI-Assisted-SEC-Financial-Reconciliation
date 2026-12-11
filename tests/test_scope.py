"""LLM scope: ingest covers every company, Claude only runs on the configured tickers and latest filings."""
import os
from datetime import date

import pytest

from src.config import COMPANIES, LLM_TICKERS, companies_for
from src.reference_data import predecessor_ciks
from src.db import connect
from src.ingestion.sec_client import ticker_to_cik
from src.scope import llm_scope_accessions


@pytest.fixture
def scoped_con(tmp_path):
    c = connect(tmp_path / "scope.duckdb")
    rows = [
        ("A-10K-NEW", "AAPL", "10-K", date(2025, 11, 1)), ("A-10K-OLD", "AAPL", "10-K", date(2024, 11, 1)),
        ("A-10Q-NEW", "AAPL", "10-Q", date(2026, 8, 1)), ("A-10Q-OLD", "AAPL", "10-Q", date(2026, 5, 1)),
        ("K-10K", "KO", "10-K", date(2026, 2, 20)),
    ]
    for acc, ticker, form, filed in rows:
        c.execute("INSERT INTO filings (accession, cik, ticker, form_type, filing_date) VALUES (?, '1', ?, ?, ?)",
                  [acc, ticker, form, filed])
    yield c
    c.close()


def test_latest_filing_per_form_for_chosen_tickers(scoped_con):
    assert llm_scope_accessions(scoped_con, tickers=["AAPL"], per_form=1) == ["A-10K-NEW", "A-10Q-NEW"]


def test_per_form_and_all_tickers(scoped_con):
    assert len(llm_scope_accessions(scoped_con, tickers=["aapl"], per_form=2)) == 4
    assert "K-10K" in llm_scope_accessions(scoped_con, tickers=None, per_form=1)


def test_limit_caps_filings(scoped_con):
    assert llm_scope_accessions(scoped_con, tickers=None, per_form=1, limit=1) == ["A-10K-NEW"]


@pytest.mark.skipif(bool(os.getenv("LLM_TICKERS")), reason="LLM_TICKERS overridden in this environment")
def test_default_scope_is_the_original_five():
    assert LLM_TICKERS is None  # default: every ingested company


def test_default_companies_come_from_reference_data():
    from src.reference_data import evaluation_sets
    tickers = [c.ticker for c in COMPANIES]
    assert len(tickers) == 70 and len(set(tickers)) == 70
    assert set(LLM_TICKERS or []) <= set(tickers)
    sets = evaluation_sets()
    assert set(sets.development.tickers) <= set(tickers)


def test_any_ticker_becomes_a_company_with_known_successions():
    snow, xom = companies_for(["snow", "XOM"])
    assert (snow.ticker, snow.cik, snow.predecessor_ciks) == ("SNOW", "", ())
    assert xom.predecessor_ciks == predecessor_ciks("XOM") == ("0000034088",)


def test_ticker_to_cik_pads_to_ten_digits():
    data = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
    assert ticker_to_cik(data) == {"AAPL": "0000320193"}
