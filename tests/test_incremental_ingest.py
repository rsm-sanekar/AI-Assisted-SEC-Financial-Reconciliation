"""Incremental ingest: watermarks, backfill, full refresh, and re-selecting XBRL facts for old filings."""
from datetime import date

import pytest

from src.config import Company
from src.db import connect
from src.ingestion import filing_downloader as fd

CIK = "0000000042"


def _block(rows):
    keys = ["accessionNumber", "form", "filingDate", "reportDate", "primaryDocument"]
    return {k: [r[i] for r in rows] for i, k in enumerate(keys)}


def fact(val, end, accn, start=None, fp="FY", form="10-K"):
    f = {"end": end, "val": val, "accn": accn, "fy": int(end[:4]), "fp": fp, "form": form, "filed": "2026-01-01"}
    if start:
        f["start"] = start
    return f


class FakeSec:
    """A company's SEC feed that can grow between runs. Counts every request."""

    def __init__(self):
        self.recent = [("k25", "10-K", "2026-02-10", "2025-12-31", "k25.htm"),
                       ("q25", "10-Q", "2025-11-01", "2025-09-30", "q25.htm"),
                       ("k24", "10-K", "2025-02-10", "2024-12-31", "k24.htm")]
        self.pages = {"old-001.json": ([("k23", "10-K", "2024-02-10", "2023-12-31", "k23.htm"),
                                        ("q23", "10-Q", "2023-11-01", "2023-09-30", "q23.htm")],
                                       "2023-01-01", "2024-02-10")}
        self.assets = {"k25": 100e9, "q25": 95e9, "k24": 90e9, "k23": 80e9, "q23": 78e9}
        self.calls = {"submissions": 0, "page": [], "facts": 0, "docs": []}

    def submissions(self, cik):
        self.calls["submissions"] += 1
        return {"filings": {"recent": _block(self.recent),
                            "files": [{"name": n, "filingFrom": f, "filingTo": t} for n, (_, f, t) in self.pages.items()]},
                "sic": "3711", "sicDescription": "Motor Vehicles"}

    def submissions_page(self, name):
        self.calls["page"].append(name)
        return _block(self.pages[name][0])

    def company_facts(self, cik):
        self.calls["facts"] += 1
        ends = {"k25": "2025-12-31", "q25": "2025-09-30", "k24": "2024-12-31", "k23": "2023-12-31", "q23": "2023-09-30",
                "q26": "2026-09-30"}
        return {"facts": {"us-gaap": {
            "Assets": {"units": {"USD": [fact(v, ends[a], a) for a, v in self.assets.items()]}},
            "StockholdersEquity": {"units": {"USD": [fact(v / 2, ends[a], a) for a, v in self.assets.items()]}},
        }}}

    def filing_document(self, url):
        self.calls["docs"].append(url.rsplit("/", 1)[-1])
        return b"<html><body>not inline</body></html>"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, "RAW_DIR", tmp_path)
    con = connect(tmp_path / "t.duckdb")
    return con, FakeSec(), Company("ACME", "Acme", cik=CIK)


def run(con, sec, co, **kw):
    stats = {"filings": 0, "documents": 0, "xbrl_facts": 0}
    fd.ingest_company(con, sec, co, stats, per_form=1, **kw)
    return stats


def accessions(con):
    return sorted(a for (a,) in con.execute("SELECT accession FROM filings").fetchall())


def test_first_run_takes_the_initial_window_and_sets_a_watermark(env):
    con, sec, co = env
    stats = run(con, sec, co)
    assert accessions(con) == ["k25", "q25"]
    assert con.execute("SELECT watermark_filing_date, last_mode FROM ingest_state").fetchone() == (date(2026, 2, 10), "incremental")
    assert stats["new_filings"] == 2 and sec.calls["facts"] == 1


def test_nothing_new_means_no_downloads(env):
    con, sec, co = env
    run(con, sec, co)
    before = dict(sec.calls, page=list(sec.calls["page"]), docs=list(sec.calls["docs"]))
    stats = run(con, sec, co)
    assert stats.get("unchanged_companies") == 1 and stats.get("new_filings", 0) == 0
    assert sec.calls["facts"] == before["facts"] and sec.calls["docs"] == before["docs"]  # only the feed was read
    assert sec.calls["submissions"] == before["submissions"] + 1


def test_new_filing_is_ingested_alone(env):
    con, sec, co = env
    run(con, sec, co)
    sec.recent.insert(0, ("q26", "10-Q", "2026-11-02", "2026-09-30", "q26.htm"))
    sec.assets["q26"] = 120e9
    sec.calls["docs"].clear()
    stats = run(con, sec, co)
    assert stats["new_filings"] == 1 and sec.calls["docs"] == ["q26.htm"]
    assert accessions(con) == ["k25", "q25", "q26"]
    assert con.execute("SELECT value FROM xbrl_facts WHERE accession = 'q26' AND metric = 'total_assets'").fetchone()[0] == 120e9
    assert con.execute("SELECT watermark_filing_date FROM ingest_state").fetchone()[0] == date(2026, 11, 2)


def test_amendment_refreshes_facts_without_new_filings(env):
    con, sec, co = env
    run(con, sec, co)
    facts_before = sec.calls["facts"]
    sec.recent.insert(0, ("k25a", "10-K/A", "2026-03-01", "2025-12-31", "k25a.htm"))
    stats = run(con, sec, co)
    assert stats.get("new_filings", 0) == 0 and sec.calls["facts"] == facts_before + 1
    assert "k25a" not in accessions(con)            # amendments are not ingested as filings, only their facts


def test_backfill_reads_older_pages_only_as_far_as_needed(env):
    con, sec, co = env
    run(con, sec, co)
    stats = run(con, sec, co, mode="backfill", since=date(2024, 1, 1))
    assert accessions(con) == ["k23", "k24", "k25", "q25"]   # q23 was filed before the date
    assert sec.calls["page"] == ["old-001.json"] and stats["new_filings"] == 2
    sec.calls["page"].clear()
    run(con, sec, co, mode="backfill", since=date(2025, 1, 1))
    assert sec.calls["page"] == []                           # that page ends before 2025: not read


def test_full_refresh_redoes_the_window(env):
    con, sec, co = env
    run(con, sec, co)
    con.execute("DELETE FROM xbrl_facts")
    run(con, sec, co, mode="full_refresh")
    assert con.execute("SELECT count(*) FROM xbrl_facts").fetchone()[0] > 0
    assert con.execute("SELECT last_mode FROM ingest_state").fetchone()[0] == "full_refresh"


def test_bad_arguments(env):
    con, sec, co = env
    with pytest.raises(ValueError):
        run(con, sec, co, mode="sometimes")
    with pytest.raises(ValueError):
        run(con, sec, co, mode="backfill")


def test_new_metric_reaches_filings_ingested_earlier(env):
    """select_xbrl_facts runs for every filing of the company, and reselect_xbrl_facts does it offline."""
    con, sec, co = env
    run(con, sec, co)
    con.execute("DELETE FROM xbrl_facts WHERE metric = 'stockholders_equity'")   # as if the metric were new
    out = fd.reselect_xbrl_facts(con)
    assert out["companies"] == 1 and out["missing_companyfacts_files"] == []
    assert con.execute("SELECT count(*) FROM xbrl_facts WHERE metric = 'stockholders_equity'").fetchone()[0] == 2
    # a concept no longer in the definitions leaves no stale row behind
    con.execute("INSERT INTO xbrl_facts (cik, accession, metric, xbrl_tag, value) VALUES (?, 'k25', 'old_metric', 'X', 1)", [CIK])
    fd.reselect_xbrl_facts(con)
    assert con.execute("SELECT count(*) FROM xbrl_facts WHERE metric = 'old_metric'").fetchone()[0] == 0


def test_filings_since_skips_rows_without_period():
    subs = {"filings": {"recent": _block([("a", "10-K", "2026-02-10", "", "a.htm"),
                                          ("b", "10-Q", "2026-05-01", "2026-03-31", "b.htm")])}}
    assert [f["accession"] for f in fd.filings_since(subs, date(2026, 1, 1))] == ["b"]
