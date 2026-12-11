"""Filing selection reads older submissions pages when the first page is short, and tag discovery finds unmapped tags."""
from datetime import date

from conftest import ACCESSION, company_facts
from src.ingestion.filing_downloader import latest_filings
from src.ingestion.tag_discovery import candidate_tags


def _block(rows):
    keys = ["accessionNumber", "form", "filingDate", "reportDate", "primaryDocument"]
    return {k: [r[i] for r in rows] for i, k in enumerate(keys)}


class FakeClient:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def submissions_page(self, name):
        self.calls.append(name)
        return self.pages[name]


def test_reads_older_page_when_first_page_is_short():
    recent = _block([("a3", "10-Q", "2026-08-01", "2026-06-30", "q.htm"),
                     ("n1", "424B2", "2026-07-01", "", "n.htm"),
                     ("a2", "10-K", "2026-02-15", "2025-12-31", "k.htm")])
    older = _block([("a1", "10-Q", "2025-11-01", "2025-09-30", "q.htm"),
                    ("a0", "10-K", "2025-02-15", "2024-12-31", "k.htm")])
    subs = {"filings": {"recent": recent, "files": [{"name": "page-001.json"}]}}
    client = FakeClient({"page-001.json": older})
    got = [f["accession"] for f in latest_filings(subs, per_form=2, client=client)]
    assert got == ["a3", "a2", "a1", "a0"]
    assert client.calls == ["page-001.json"]


def test_no_extra_page_when_first_page_is_enough():
    recent = _block([("a2", "10-K", "2026-02-15", "2025-12-31", "k.htm"), ("a3", "10-Q", "2026-08-01", "2026-06-30", "q.htm")])
    client = FakeClient({})
    assert len(latest_filings({"filings": {"recent": recent, "files": [{"name": "x"}]}}, per_form=1, client=client)) == 2
    assert client.calls == []


def test_skips_filing_without_period_end():
    recent = _block([("bad", "10-K", "2026-02-15", "", "k.htm"), ("ok", "10-K", "2025-02-15", "2024-12-31", "k.htm")])
    got = latest_filings({"filings": {"recent": recent}}, forms=("10-K",), per_form=1)
    assert [f["accession"] for f in got] == ["ok"]


def test_candidate_tags_finds_same_filing_facts():
    found = candidate_tags(company_facts(), "revenue", ACCESSION, date(2025, 12, 31), "10-K")
    assert found == [{"tag": "Revenues", "value": 97_690_000_000}]  # quarter and prior-year facts are excluded


class FakeSec:
    """Two entities for one company: the new one has only 10-Qs, the old one filed the 10-K."""

    def __init__(self):
        self.subs = {
            "0002115436": {"filings": {"recent": _block([("q2", "10-Q", "2026-11-01", "2026-09-30", "q2.htm"),
                                                  ("q1", "10-Q", "2026-08-01", "2026-06-30", "q1.htm")])}},
            "0000034088": {"filings": {"recent": _block([("q0", "10-Q", "2026-05-01", "2026-03-31", "q0.htm"),
                                                  ("k0", "10-K", "2026-02-18", "2025-12-31", "k0.htm")])}},
        }
        self.facts_for = []

    def submissions(self, cik):
        return {**self.subs[cik], "sic": "2911", "sicDescription": "Petroleum Refining"}

    def company_facts(self, cik):
        self.facts_for.append(cik)
        return {"facts": {"us-gaap": {}}}

    def filing_document(self, url):
        return b"<html></html>"


def test_predecessor_cik_fills_missing_10k(tmp_path, monkeypatch):
    from src.config import Company
    from src.db import connect
    from src.ingestion import filing_downloader as fd

    monkeypatch.setattr(fd, "RAW_DIR", tmp_path)
    con = connect(tmp_path / "t.duckdb")
    co = Company("XOM", "ExxonMobil Holdings Corporation", cik="0002115436", predecessor_ciks=("0000034088",))
    stats = {"filings": 0, "documents": 0, "xbrl_facts": 0}
    client = FakeSec()
    fd.ingest_company(con, client, co, stats, per_form=1)

    rows = con.execute("SELECT accession, cik, form_type FROM filings ORDER BY accession").fetchall()
    # newest 10-Q from the new entity, the 10-K from the old one; the old 10-Q isn't needed
    assert rows == [("k0", "0000034088", "10-K"), ("q2", "0002115436", "10-Q")]
    assert client.facts_for == ["0002115436", "0000034088"]
    # industry comes from SEC data, stored once under the current entity
    assert con.execute("SELECT cik, sic_description FROM companies").fetchall() == [("0002115436", "Petroleum Refining")]
    # the 10-K's link points at the old entity, where the document actually lives
    assert "/edgar/data/34088/" in con.execute("SELECT source_url FROM filings WHERE accession = 'k0'").fetchone()[0]
