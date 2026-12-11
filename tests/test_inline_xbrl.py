"""Inline XBRL parsing: values, periods, rows, and the incremental loader."""
import hashlib
from datetime import date
from pathlib import Path

import pytest

from conftest import ACCESSION, FIXTURES
from src.ingestion.inline_xbrl import (InlineXbrlError, load_inline_facts, parse_inline_facts, parse_number,
                                       store_inline_facts)

INLINE = FIXTURES / "sample_inline_10k.htm"


@pytest.fixture
def facts():
    return parse_inline_facts(INLINE.read_bytes())


def by(facts, concept, **kw):
    return [f for f in facts if f["concept"] == concept and all(f[k] == v for k, v in kw.items())]


@pytest.mark.parametrize("text,fmt,expected", [
    ("97,690", "ixt:num-dot-decimal", 97690.0),
    ("1,234.5", "ixt:num-dot-decimal", 1234.5),
    ("1.234,5", "ixt:num-comma-decimal", 1234.5),
    ("—", "ixt:fixed-zero", 0.0),
    ("-", "ixt:zerodash", 0.0),
    ("three", "ixt-sec:numwordsen", 3.0),
    ("97,690", None, 97690.0),
    ("12 months", "ixt-sec:duryear", None),     # not an amount format: skipped, not guessed
    ("n/a", "ixt:num-dot-decimal", None),
])
def test_parse_number(text, fmt, expected):
    assert parse_number(text, fmt) == expected


def test_scale_sign_zero_and_nil(facts):
    assert by(facts, "us-gaap:Revenues", dimensional=False, period_end=date(2025, 12, 31))[0]["value"] == 97_690e6
    other = by(facts, "us-gaap:PaymentsForProceedsFromOtherInvestingActivities")
    assert [f["value"] for f in other] == [0.0, -250e6]          # dash for zero; sign="-" flips the value
    receivable = by(facts, "acme:AccruedInterestAndAccountsReceivable")
    assert len(receivable) == 1 and receivable[0]["period_end"] == date(2025, 12, 31)  # the nil fact is skipped


def test_periods_dimensions_and_nested_tags(facts):
    assets = by(facts, "us-gaap:Assets", period_end=date(2025, 12, 31))[0]
    assert assets["is_instant"] and assets["period_start"] is None
    rev = by(facts, "us-gaap:Revenues", period_end=date(2025, 12, 31))
    assert {f["dimensional"] for f in rev} == {False, True}       # consolidated and product-segment facts
    # one printed number tagged with two concepts (net income with no noncontrolling interests)
    nested = [f["concept"] for f in facts if f["value"] == 7_130e6]
    assert sorted(nested) == ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss"]
    assert {f["unit"] for f in facts} == {"USD"}


def test_rows_are_flattened_like_the_text_the_model_reads(facts):
    capex = by(facts, "us-gaap:PaymentsToAcquireProductiveAssets")[0]
    assert capex["row_label"] == "Purchases of property and equipment"
    assert capex["row_text"] == "Purchases of property and equipment | ( 5,000 ) | ( 4,100 )"
    assert by(facts, "us-gaap:Assets")[0]["row_label"] == "Total assets (a)"
    hidden = by(facts, "acme:HiddenAmount")[0]
    assert hidden["row_label"] is None and hidden["table_index"] is None
    # tables are numbered in document order
    assert by(facts, "us-gaap:Revenues", dimensional=True)[0]["table_index"] == 3


def test_not_inline_xbrl_is_an_error_not_an_empty_result():
    with pytest.raises(InlineXbrlError):
        parse_inline_facts((FIXTURES / "sample_10k.htm").read_bytes())


def test_store_records_outcome(con):
    r = store_inline_facts(con, ACCESSION, INLINE.read_bytes(), "abc")
    assert r["status"] == "parsed" and r["facts"] == con.execute(
        "SELECT count(*) FROM inline_facts WHERE accession = ?", [ACCESSION]).fetchone()[0]
    store_inline_facts(con, ACCESSION, INLINE.read_bytes(), "abc")  # replaces, never duplicates
    assert con.execute("SELECT count(*) FROM inline_facts").fetchone()[0] == r["facts"]
    r2 = store_inline_facts(con, ACCESSION, (FIXTURES / "sample_10k.htm").read_bytes(), "def")
    assert r2 == {"accession": ACCESSION, "status": "not_inline_xbrl", "facts": 0}
    assert con.execute("SELECT count(*) FROM inline_facts").fetchone()[0] == 0
    assert con.execute("SELECT status FROM inline_parse_log").fetchone()[0] == "not_inline_xbrl"


def test_loader_is_incremental(con, tmp_path):
    doc = tmp_path / "acme.htm"
    doc.write_bytes(INLINE.read_bytes())
    sha = hashlib.sha256(doc.read_bytes()).hexdigest()
    con.execute("UPDATE raw_documents SET local_path = ?, sha256 = ?", [str(doc), sha])
    assert load_inline_facts(con)["parsed"] == 1
    assert load_inline_facts(con)["skipped_unchanged"] == 1
    assert load_inline_facts(con, force=True)["parsed"] == 1
    # a changed document (an amended copy downloaded again) is re-parsed
    doc.write_bytes(INLINE.read_bytes().replace(b"97,690</ix", b"97,691</ix"))
    con.execute("UPDATE raw_documents SET sha256 = ?", [hashlib.sha256(doc.read_bytes()).hexdigest()])
    assert load_inline_facts(con)["parsed"] == 1
    assert con.execute("SELECT max(value) FROM inline_facts WHERE concept = 'us-gaap:Revenues'").fetchone()[0] == 97_691e6


def test_loader_keeps_going_when_a_file_is_missing(con):
    con.execute("UPDATE raw_documents SET local_path = ?, sha256 = 'x'", [str(Path("/no/such/file.htm"))])
    stats = load_inline_facts(con)
    assert stats["failed"] == 1
    assert con.execute("SELECT status FROM inline_parse_log").fetchone()[0] == "failed"
