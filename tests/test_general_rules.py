"""The general rules: compare with the face of the statement, find statements filed as an exhibit, blame the
model only for what it was shown, combine figures only on the same basis, and tie-outs that use the company's
own tagged items."""
from datetime import date

from conftest import FIXTURES
from src.agent.rules import line_was_shown
from src.db import upsert
from src.ingestion.filing_downloader import check_ingested_statements
from src.ingestion.inline_xbrl import parse_inline_facts
from src.ingestion.statements_document import find_statements_exhibit, missing_statements, submission_documents
from src.reconciliation.grounding import printed_unit
from src.reconciliation.identities import check_rule
from src.reconciliation.statements import face_fact, statement_tables
from src.reference_data import identity_rules
from src.validation.checks import check_value, prior_periods_recast

M = 1e6
FY0, FY, BS = date(2025, 1, 1), date(2025, 12, 31), date(2025, 12, 31)


def f(concept, value, table, row="row", start=None, end=BS, decimals="-6"):
    name = concept if ":" in concept else f"us-gaap:{concept}"
    return {"concept": name, "value": value, "period_start": start, "period_end": end, "is_instant": start is None,
            "decimals": decimals, "row_label": row, "row_text": f"{row} | {value / M:,.0f}", "table_index": table}


def filler(table, n=8, start=None):
    """Lines that make a table big enough to be a statement."""
    return [f(f"Line{table}x{i}", (i + 1) * M, table, start=start) for i in range(n)]


def statements(extra=()):
    """A cash flow statement first (as Amazon files it), an MD&A-sized summary before the balance sheet, a balance
    sheet, an income statement, and a note."""
    return [
        *filler(1, start=FY0), f("NetIncomeLoss", 70 * M, 1, "Net income", FY0, FY),
        f("NetCashProvidedByUsedInOperatingActivities", 90 * M, 1, "Operating cash flow", FY0, FY),
        f("NetCashProvidedByUsedInOperatingActivities", 90 * M, 2, "Cash from operations", FY0, FY),  # small summary
        *filler(3), f("Assets", 500 * M, 3, "Total assets"), f("LiabilitiesAndStockholdersEquity", 500 * M, 3, "Total"),
        f("AccountsNotesAndLoansReceivableNetCurrent", 40 * M, 3, "Accounts and notes receivable, net"),
        f("acme:CashExcludingTimeDeposits", 12 * M, 3, "Cash and cash equivalents"),
        *filler(4, start=FY0), f("Revenues", 900 * M, 4, "Total revenues", FY0, FY),
        f("NetIncomeLoss", 70 * M, 4, "Net income", FY0, FY),
        f("AccountsReceivableNetCurrent", 35 * M, 9, "Trade receivables"),  # a credit-risk note
        f("CashAndCashEquivalentsAtCarryingValue", 15 * M, 9, "Cash and cash equivalents"),
        f("InventoryNet", 8 * M, 9, "Inventory"), *extra]


def test_statement_tables_are_found_from_the_filings_own_tags():
    t = statement_tables(statements())
    # the cash flow statement opens with net income but is not the income statement; the small summary is skipped
    assert t == {"cash_flow_statement": {1}, "balance_sheet": {3}, "income_statement": {4}}


def test_comparison_uses_the_face_of_the_statement():
    facts = statements()
    quote = "Accounts and notes receivable, net | 40"
    fact, basis = face_fact(facts, "accounts_receivable", BS, None, quote, 40 * M)
    assert basis == "quoted_row" and fact["value"] == 40 * M  # not the note's trade receivables (35)
    fact, basis = face_fact(facts, "accounts_receivable", BS, None)
    assert basis == "statement" and fact["value"] == 40 * M
    # a company's own concept on the quoted statement row, when none of the metric's concepts is on the face
    fact, basis = face_fact(facts, "cash_and_equivalents", BS, None, "Cash and cash equivalents | 12", 12 * M)
    assert basis == "quoted_row_extension" and fact["concept"] == "acme:CashExcludingTimeDeposits"
    # tagged only in a note: the metric is not a line on the statement
    assert face_fact(facts, "inventory", BS, None) == (None, "notes_only")
    assert face_fact(None, "inventory", BS, None) == (None, "no_inline_xbrl")


def test_tie_out_explains_differences_with_the_companys_tagged_items():
    rule = next(r for r in identity_rules().rules if r.name == "cash_flow_statement_foots")
    values = {m: {"value": v, "period_end": FY, "period_months": 12}
              for m, v in {"operating_cash_flow": 13_000 * M}.items()}
    # a variant of the exchange-rate concept name is still the exchange-rate line
    facts = [f("NetCashProvidedByUsedInInvestingActivities", -5_000 * M, 1, start=FY0, end=FY),
             f("NetCashProvidedByUsedInFinancingActivities", -6_000 * M, 1, start=FY0, end=FY),
             f("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
               2_100 * M, 1, start=FY0, end=FY),
             f("EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
               100 * M, 1, start=FY0, end=FY)]
    r = check_rule(rule, values, facts)
    assert r["status"] == "pass_explained" and "EffectOfExchangeRate" in r["explanation"]
    # an item that only looks related (a gain on sale) does not explain the gap
    gain = [*facts[:3], f("GainLossOnSaleOfPropertyPlantEquipmentAndCash", 100 * M, 1, start=FY0, end=FY)]
    assert check_rule(rule, values, gain)["status"] == "fail"


def test_trivial_cash_gap_is_explained_and_a_warn_rule_flags():
    rule = next(r for r in identity_rules().rules if r.name == "cash_ties_to_cash_flow_statement")
    assert rule.ignore_clearly_trivial and rule.severity == "warn"
    cf_total = "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    big = [f("Assets", 100_000 * M, 3), f("Revenues", 50_000 * M, 4, start=FY0, end=FY)]
    values = {"cash_and_equivalents": {"value": 10_000 * M, "period_end": BS, "period_months": None}}
    # clearly trivial is 5% of materiality (12.5 million here); a 10 million gap is under it
    small_gap = check_rule(rule, values, big + [f(cf_total, 10_010 * M, 1)], materiality=250 * M)
    assert small_gap["status"] == "pass_explained" and "clearly trivial" in small_gap["explanation"]
    large_gap = check_rule(rule, values, big + [f(cf_total, 10_400 * M, 1)], materiality=250 * M)
    assert large_gap["status"] == "flag"
    explained = check_rule(rule, values, big + [f(cf_total, 10_400 * M, 1), f("RestrictedCashCurrent", 400 * M, 3)],
                           materiality=250 * M)
    assert explained["status"] == "pass_explained" and "RestrictedCash" in explained["explanation"]


def test_recast_prior_periods_make_period_checks_not_checkable():
    q2 = date(2026, 6, 30)
    x = {"metric": "revenue", "value": 100 * M, "period_end": q2, "period_months": 3, "form_type": "10-Q",
         "concept": "Revenues", "fy_start": None}
    q1 = [(date(2026, 1, 1), date(2026, 3, 31), 90 * M, "acc-q1")]
    ytd = [f("Revenues", 190 * M, 4, start=date(2026, 1, 1), end=q2)]

    def status(recast):
        rows = {r["check_name"]: r for r in check_value(x, q1, [], ytd, recast)}
        return rows["quarterly_additivity"]["status"]
    assert status(None) == "pass"
    assert status(["revenue"]) == "not_checkable"
    assert status(["net_income"]) == "not_checkable"   # a headline line recast: the whole statement changed basis
    assert status(["inventory"]) == "pass"             # one other line recast: revenue is unaffected

    original = {("1", "Revenues"): [(date(2025, 4, 1), date(2025, 6, 30), 120 * M, "old")]}
    shown = [f("Revenues", 100 * M, 4, start=date(2025, 4, 1), end=date(2025, 6, 30))]  # after a spin-off
    vals = [{"cik": "1", "concept": "Revenues", "metric": "revenue", "period_end": q2, "period_months": 3}]
    assert prior_periods_recast(vals, original, shown) == ["revenue"]
    same = [f("Revenues", 120 * M, 4, start=date(2025, 4, 1), end=date(2025, 6, 30))]
    assert prior_periods_recast(vals, original, same) == []


def test_printed_precision_comes_from_the_printed_number():
    assert printed_unit(57.0, "billions", 57e9) == 1e9
    assert printed_unit(4.42, "trillions", 4.42e12) == 1e10
    assert printed_unit(394_328, "millions", 394_328e6) == 1e6
    assert printed_unit(None, None, 394_328e6) == 1e6  # inferred from the digits when the printed form is unknown


def test_model_is_blamed_only_for_lines_it_was_shown(con):
    acc = "0000000001-26-000001"
    shown = "CONSOLIDATED BALANCE SHEETS (in millions) total assets | 500 | total liabilities | 300 " * 20
    upsert(con, "filing_chunks", [{"accession": acc, "chunk_id": 0, "char_start": 0, "char_end": 1, "text": shown}],
           ["accession", "chunk_id"])
    assert line_was_shown(con, acc, "Total assets", 500 * M) is True
    assert line_was_shown(con, acc, "Inventory", 8 * M) is False
    assert line_was_shown(con, acc, None, 300 * M) is True      # no row known: the amount alone
    assert line_was_shown(con, "other", "Total assets", 500 * M) is None


def _submission(*docs):
    return "".join(f"<DOCUMENT>\n<TYPE>{t}\n<SEQUENCE>{i}\n<FILENAME>{name}\n<TEXT>\n{html}\n</TEXT>\n</DOCUMENT>\n"
                   for i, (t, name, html) in enumerate(docs, 1))


def _exhibit(n_lines=8):
    rows = "".join(
        f'<tr><td>Line {i}</td><td><ix:nonFraction name="us-gaap:Line{i}" contextRef="c-3" unitRef="usd" '
        f'decimals="-6" scale="6">{i + 1}</ix:nonFraction></td></tr>' for i in range(n_lines))
    income = "".join(
        f'<tr><td>Item {i}</td><td><ix:nonFraction name="us-gaap:Item{i}" contextRef="c-1" unitRef="usd" '
        f'decimals="-6" scale="6">{i + 1}</ix:nonFraction></td></tr>' for i in range(n_lines))
    return ('<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>'
            f'<table>{rows}<tr><td>Total assets</td><td><ix:nonFraction name="us-gaap:Assets" contextRef="c-3" '
            'unitRef="usd" decimals="-6" scale="6">122,070</ix:nonFraction></td></tr></table>'
            f'<table>{income}<tr><td>Net income</td><td><ix:nonFraction name="us-gaap:NetIncomeLoss" contextRef="c-1" '
            'unitRef="usd" decimals="-6" scale="6">7,130</ix:nonFraction></td></tr></table></body></html>')


def test_statements_filed_as_an_exhibit_are_found_and_parsed_with_the_filing():
    primary = (FIXTURES / "sample_inline_10k.htm").read_bytes()  # a small filing: no full statements in it
    assert set(missing_statements(parse_inline_facts(primary))) == {"balance_sheet", "income_statement"}
    text = _submission(("10-K", "acme-10k.htm", "<html/>"), ("EX-21", "ex21.htm", "<html><p>subsidiaries</p></html>"),
                       ("EX-13", "acme-ex13.htm", _exhibit()), ("EX-101.SCH", "acme.xsd", "<schema/>"))
    assert [d["type"] for d in submission_documents(text)] == ["10-K", "EX-21", "EX-13", "EX-101.SCH"]
    ex = find_statements_exhibit(primary, text)
    assert ex and ex["type"] == "EX-13" and ex["filename"] == "acme-ex13.htm"
    # the exhibit's facts use the contexts declared in the primary document
    facts = parse_inline_facts([primary, ex["html"].encode()])
    assert not missing_statements(facts)
    assert {x["value"] for x in facts if x["concept"] == "us-gaap:Assets"} >= {122_070 * M}
    # an exhibit that doesn't complete the statements is not taken
    assert find_statements_exhibit(primary, _submission(("EX-13", "e.htm", _exhibit(n_lines=2)))) is None


def test_filings_ingested_earlier_get_the_statements_check(con, tmp_path, monkeypatch):
    import src.ingestion.statements_document as sd
    monkeypatch.setattr(sd, "RAW_DIR", tmp_path)
    acc = "0000000001-26-000009"
    primary = tmp_path / "primary.htm"
    primary.write_bytes((FIXTURES / "sample_inline_10k.htm").read_bytes())
    upsert(con, "filings", [{"accession": acc, "cik": "0000000001", "ticker": "ACME", "form_type": "10-K"}],
           ["accession"])
    upsert(con, "raw_documents", [{"accession": acc, "local_path": str(primary), "sha256": "abc"}], ["accession"])

    class Sec:
        asked = []

        def filing_document(self, url):
            self.asked.append(url)
            return _submission(("10-K", "acme-10k.htm", "<html/>"), ("EX-13", "acme-ex13.htm", _exhibit())).encode()

    stats = {}
    check_ingested_statements(con, Sec(), ["ACME"], stats)
    row = con.execute("SELECT status, exhibit_type, document_url FROM statements_documents WHERE accession = ?",
                      [acc]).fetchone()
    assert row[:2] == ("exhibit", "EX-13") and row[2].endswith("acme-ex13.htm")
    assert stats["statements_in_exhibit"] == 1 and len(Sec.asked) == 1
    # the exhibit's tagged facts are now the filing's
    assert con.execute("SELECT count(*) FROM inline_facts WHERE accession = ? AND concept = 'us-gaap:Assets'",
                       [acc]).fetchone()[0] >= 1
    check_ingested_statements(con, Sec(), ["ACME"], stats)  # checked once per document
    assert len(Sec.asked) == 1
