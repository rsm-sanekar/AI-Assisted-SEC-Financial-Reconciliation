"""Earnings releases as a second source: found in the company's 8-K feed, read with the same definitions as the
filing, and compared with the filed statements by code."""
from datetime import date
from pathlib import Path

import pytest
from conftest import ACCESSION, PIPELINE_RUN

from src.ingestion.earnings_release import find_release, press_release_exhibit

FIXTURES = Path(__file__).parent / "fixtures"
RELEASE = "0000000001-26-000005"


def feed():
    rows = [  # newest first, like SEC's feed
        ("0000000001-26-000009", "8-K", "2026-02-20", "5.02"),           # an executive change: not results
        (ACCESSION, "10-K", "2026-02-01", ""),
        (RELEASE, "8-K", "2026-01-28", "2.02,9.01"),                     # the release for FY2025
        ("0000000001-25-000077", "8-K", "2025-10-28", "2.02,9.01"),      # the Q3 release: before the period ended
    ]
    return {"filings": {"recent": {"accessionNumber": [r[0] for r in rows], "form": [r[1] for r in rows],
                                   "filingDate": [r[2] for r in rows], "items": [r[3] for r in rows]}}}


class FakeSec:
    def __init__(self):
        self.urls = []

    def submissions(self, cik):
        return feed()

    def filing_document(self, url):
        self.urls.append(url)
        return (FIXTURES / "sample_8k_release.txt").read_bytes()


def test_the_release_for_the_period_is_found():
    rel = find_release(feed(), date(2025, 12, 31), date(2026, 2, 1))
    assert rel["release_accession"] == RELEASE and rel["release_date"] == date(2026, 1, 28)
    assert find_release(feed(), date(2026, 3, 31), date(2026, 5, 1)) is None  # nothing filed yet for that quarter


def test_the_press_release_exhibit_is_picked():
    ex = press_release_exhibit((FIXTURES / "sample_8k_release.txt").read_text())
    assert ex["exhibit_type"] == "EX-99.1" and ex["filename"] == "acme-ex991.htm" and "Total revenues" in ex["html"]


@pytest.fixture
def with_release(pipeline_con, fake_llm, monkeypatch, tmp_path, capsys):
    from src import cli
    import src.ingestion.earnings_release as er
    import src.ingestion.sec_client as sc
    sec = FakeSec()
    monkeypatch.setattr(sc, "SecClient", lambda *a, **k: sec)
    monkeypatch.setattr(er, "RAW_DIR", tmp_path)
    for step in (["releases"], ["reconcile"]):
        cli.main(step + ["--run-id", PIPELINE_RUN])
    capsys.readouterr()
    return pipeline_con, sec


def test_release_is_read_and_compared(with_release):
    con, sec = with_release
    assert sec.urls == [f"https://www.sec.gov/Archives/edgar/data/1/{RELEASE.replace('-', '')}/{RELEASE}.txt"]
    status, url = con.execute("SELECT status, document_url FROM earnings_releases WHERE filing_accession = ?",
                              [ACCESSION]).fetchone()
    assert status == "found" and url.endswith("/acme-ex991.htm")
    assert con.execute("SELECT count(*) FROM release_facts WHERE NOT not_found AND citation_found").fetchone()[0] == 4

    checks = {m: (s, e) for m, s, e in con.execute("""
        SELECT metric, status, explanation FROM validation_results
        WHERE run_id = ? AND category = 'second_source'""", [PIPELINE_RUN]).fetchall()}
    assert checks["revenue"][0] == "pass" and checks["total_assets"][0] == "pass"
    # the release and the filed statements agree on net income; the model's prior-year reading doesn't matter here
    assert checks["net_income"][0] == "pass"
    # operating income: the release shows 7,050, the 10-K 7,076: a genuine difference between two documents
    assert checks["operating_income"][0] == "flag"
    assert "7,050,000,000" in checks["operating_income"][1] and "7,076,000,000" in checks["operating_income"][1]
    # a flag is for a person to look at; it doesn't send the value to review on its own
    assert "check_failed" not in (con.execute("""SELECT review_reasons FROM reconciliation_results
        WHERE run_id = ? AND metric = 'revenue'""", [PIPELINE_RUN]).fetchone()[0] or "")


def test_a_second_run_reads_nothing_again(with_release, fake_llm, capsys):
    from src import cli
    con, sec = with_release
    calls = len(fake_llm.calls)
    cli.main(["releases", "--run-id", PIPELINE_RUN])
    assert len(fake_llm.calls) == calls and len(sec.urls) == 1  # looked up and read once


def test_releases_can_be_switched_off(pipeline_con, monkeypatch, capsys):
    from src import cli
    import src.config as config
    monkeypatch.setattr(config, "EARNINGS_RELEASES", False)
    cli.main(["releases", "--run-id", PIPELINE_RUN])
    assert "EARNINGS_RELEASES=off" in capsys.readouterr().out
    assert pipeline_con.execute("SELECT count(*) FROM earnings_releases").fetchone()[0] == 0


def test_recheck_applies_todays_rules_without_reading_filings_again(pipeline_con, fake_llm, monkeypatch, tmp_path,
                                                                    capsys):
    from src import cli
    import src.ingestion.earnings_release as er
    import src.ingestion.sec_client as sc
    monkeypatch.setattr(sc, "SecClient", lambda *a, **k: FakeSec())
    monkeypatch.setattr(er, "RAW_DIR", tmp_path)
    monkeypatch.setattr("src.cli.LAKE_URI", "")
    before = [c for c in fake_llm.calls if c["tools"] == ["record_financial_metrics"]]
    cli.main(["recheck"])
    out = capsys.readouterr().out
    reads = [c for c in fake_llm.calls if c["tools"] == ["record_financial_metrics"]]
    assert len(reads) == len(before) + 1  # the earnings release only; the 10-K is not read again
    for step in ("releases", "reconcile", "investigate", "quality", "evaluate", "monitor"):
        assert f'"step": "{step}"' in out
    # every finding from the first investigation is reused: same evidence, no new agent calls
    assert '"investigated": 0' in out or '"pending": 0' in out


def test_company_page_shows_the_release(with_release, tmp_path, monkeypatch):
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    db_file = with_release[0].execute("PRAGMA database_list").fetchall()[0][2]
    monkeypatch.setenv("DB_PATH", db_file)
    monkeypatch.setenv("APP_DATA_SOURCE", "local")
    st.cache_resource.clear()
    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "src/review/views/company.py"), default_timeout=60)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    table = at.dataframe[0].value
    assert "Earnings release" in table.columns
    assert dict(zip(table["Figure"], table["Earnings release"]))["Operating income"] == "$7.0B"
    assert any("earnings release, Jan 28, 2026" in m.value for m in at.markdown)
