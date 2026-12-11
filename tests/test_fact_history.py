"""Restatement history (SCD type 2) from Company Facts."""
import copy
from datetime import date, datetime

import pytest

from src.db import connect
from src.ingestion.fact_history import merge_fact_history, raise_restatement_issues, versions_from_facts

CIK = "0000000042"


def obs(val, accn, filed, end, start=None, form="10-K"):
    o = {"val": val, "accn": accn, "filed": filed, "end": end, "form": form, "fy": 2025, "fp": "FY"}
    if start:
        o["start"] = start
    return o


def facts(*assets, revenue=()):
    return {"facts": {"us-gaap": {"Assets": {"units": {"USD": list(assets)}},
                                  "Revenues": {"units": {"USD": list(revenue)}}}}}


@pytest.fixture
def con(tmp_path):
    return connect(tmp_path / "h.duckdb")


BASE = facts(
    obs(100, "k24", "2025-02-10", "2024-12-31"),
    obs(100, "q25", "2025-05-01", "2024-12-31", form="10-Q"),           # repeated as a comparative: same version
    obs(103, "k25", "2026-02-10", "2024-12-31"),                         # restated in the next 10-K
    obs(120, "k25", "2026-02-10", "2025-12-31"),
    revenue=[obs(50, "k25", "2026-02-10", "2025-12-31", start="2025-01-01"),
             obs(49, "def", "2026-04-01", "2025-12-31", start="2025-01-01", form="DEF 14A")])  # proxy: ignored


def test_versions_follow_the_filings():
    v = sorted(versions_from_facts(CIK, BASE), key=lambda r: (r["concept"], r["period_end"], r["valid_from"]))
    a24 = [r for r in v if r["concept"] == "Assets" and r["period_end"] == date(2024, 12, 31)]
    assert [(r["value"], r["change_type"], r["first_accession"], r["last_accession"]) for r in a24] == [
        (100, "original", "k24", "q25"), (103, "revision", "k25", "k25")]
    assert a24[0]["valid_to"] == date(2026, 2, 10) and not a24[0]["is_current"]
    assert a24[1]["valid_to"] is None and a24[1]["is_current"] and a24[1]["previous_value"] == 100
    rev = [r for r in v if r["concept"] == "Revenues"]
    assert len(rev) == 1 and rev[0]["value"] == 50              # the proxy statement's 49 is not a version


def test_value_that_returns_is_a_new_version():
    v = versions_from_facts(CIK, facts(obs(1, "a", "2025-01-01", "2024-12-31"), obs(2, "b", "2025-04-01", "2024-12-31"),
                                       obs(1, "c", "2025-07-01", "2024-12-31")))
    assert [(r["value"], r["change_type"]) for r in sorted(v, key=lambda r: r["valid_from"])] == [
        (1, "original"), (2, "revision"), (1, "revision")]


def test_merge_is_idempotent_and_keeps_detection_time(con):
    first = merge_fact_history(con, CIK, BASE, now=datetime(2026, 3, 1))
    assert first["first_load"] and first["new_revisions"] == []          # history loaded at once: no alerts
    again = merge_fact_history(con, CIK, BASE, now=datetime(2026, 3, 2))
    assert again["new_revisions"] == [] and again["removed"] == 0
    assert con.execute("SELECT count(*) FROM xbrl_fact_history").fetchone()[0] == first["versions"]
    assert {d for (d,) in con.execute("SELECT DISTINCT detected_at FROM xbrl_fact_history").fetchall()} == {datetime(2026, 3, 1)}


def test_restatement_found_later_is_new_and_raised(con):
    merge_fact_history(con, CIK, BASE, now=datetime(2026, 3, 1))
    later = copy.deepcopy(BASE)
    later["facts"]["us-gaap"]["Assets"]["units"]["USD"].append(obs(125, "k25a", "2026-06-01", "2025-12-31", form="10-K/A"))
    r = merge_fact_history(con, CIK, later, now=datetime(2026, 6, 2))
    assert [(v["value"], v["previous_value"], v["first_accession"]) for v in r["new_revisions"]] == [(125, 120, "k25a")]
    row = con.execute("""SELECT valid_from, detected_at, change, is_current FROM restatements
                         WHERE first_accession = 'k25a'""").fetchone()
    assert row == (date(2026, 6, 1), datetime(2026, 6, 2), 5, True)   # business time vs system time
    old = con.execute("SELECT valid_to, is_current FROM xbrl_fact_history WHERE value = 120").fetchone()
    assert old == (date(2026, 6, 1), False)
    assert raise_restatement_issues(con, "ACME", r["new_revisions"]) == 1
    assert raise_restatement_issues(con, "ACME", r["new_revisions"]) == 0   # raised once
    detail = con.execute("SELECT detail FROM data_issues WHERE issue_type = 'restatement_detected'").fetchone()[0]
    assert "120 -> 125" in detail and "k25a" in detail


def test_a_newly_tracked_concept_brings_its_past_without_alerts(con):
    # a concept added to the definitions later: its old revisions were not detected now, so no issue is raised
    only_revenue = {"facts": {"us-gaap": {"Revenues": BASE["facts"]["us-gaap"]["Revenues"]}}}
    merge_fact_history(con, CIK, only_revenue, now=datetime(2026, 3, 1))
    r = merge_fact_history(con, CIK, BASE, now=datetime(2026, 3, 2))
    assert r["new_revisions"] == [] and not r["first_load"]
    assert con.execute("SELECT count(*) FROM xbrl_fact_history WHERE concept = 'Assets' AND change_type = 'revision'"
                       ).fetchone()[0] == 1   # the history is kept, it just isn't news


def test_version_no_longer_listed_by_sec_is_kept_and_marked(con):
    merge_fact_history(con, CIK, BASE, now=datetime(2026, 3, 1))
    withdrawn = copy.deepcopy(BASE)
    withdrawn["facts"]["us-gaap"]["Assets"]["units"]["USD"] = [
        o for o in withdrawn["facts"]["us-gaap"]["Assets"]["units"]["USD"] if o["accn"] != "k25" or o["end"] != "2024-12-31"]
    r = merge_fact_history(con, CIK, withdrawn, now=datetime(2026, 4, 1))
    assert r["removed"] == 1
    assert con.execute("""SELECT value, removed_from_source_at, is_current FROM xbrl_fact_history
                          WHERE first_accession = 'k25' AND period_end = DATE '2024-12-31'""").fetchone() == (
        103, datetime(2026, 4, 1), False)
    assert con.execute("SELECT count(*) FROM restatements WHERE first_accession = 'k25' AND period_end = DATE '2024-12-31'").fetchone()[0] == 0


def test_many_changes_in_one_filing_are_one_issue(con):
    revs = [{"cik": CIK, "concept": f"C{i}", "period_start": None, "period_end": date(2024, 12, 31), "value": i + 1.0,
             "previous_value": float(i), "first_accession": "big", "valid_from": date(2026, 2, 1), "unit": "USD"}
            for i in range(8)]
    assert raise_restatement_issues(con, "ACME", revs) == 1
    assert "and 3 more" in con.execute("SELECT detail FROM data_issues").fetchone()[0]


def test_reconciliation_flags_a_value_restated_later():
    from src.reconciliation.reconciler import restated
    assert restated(None, 100.0) == {"restated_later": None, "current_xbrl_value": None, "restated_by": None}
    assert restated((100.0, "k24"), 100.0)["restated_later"] is False
    assert restated((103.0, "k25"), 100.0) == {"restated_later": True, "current_xbrl_value": 103.0, "restated_by": "k25"}


def test_current_value_comes_from_history(con):
    from src.reconciliation.reconciler import current_xbrl_values
    merge_fact_history(con, CIK, BASE)
    con.execute("INSERT INTO filings (accession, cik, ticker, form_type) VALUES ('k24', ?, 'ACME', '10-K')", [CIK])
    con.execute("""INSERT INTO xbrl_facts (cik, accession, metric, xbrl_tag, value, period_end)
                   VALUES (?, 'k24', 'total_assets', 'Assets', 100, DATE '2024-12-31')""", [CIK])
    assert current_xbrl_values(con, ["k24"]) == {("k24", "total_assets"): (103.0, "k25")}


def test_tool_results_stay_valid_json():
    import json
    from src.agent.tools import fit_json
    big = {"history": [{"v": "x" * 200, "i": i} for i in range(200)], "meta": "m"}
    out = json.loads(fit_json(big, limit=4000))
    assert out["meta"] == "m" and out["history"]["rows_omitted"] > 0
    assert len(out["history"]["rows"]) + out["history"]["rows_omitted"] == 200
    assert json.loads(fit_json([1, 2, 3])) == [1, 2, 3]
    assert "error" in json.loads(fit_json({"blob": "x" * 9000}, limit=100))
