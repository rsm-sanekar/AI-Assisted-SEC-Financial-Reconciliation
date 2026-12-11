import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.db import connect  # noqa: E402
from src.llm.types import LLMResponse, ToolCall, Usage  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
ACCESSION = "0000000001-26-000001"


def company_facts() -> dict:
    def dur(val, start="2025-01-01", end="2025-12-31", accn=ACCESSION):
        return {"start": start, "end": end, "val": val, "accn": accn, "fy": 2025, "fp": "FY", "form": "10-K"}

    def inst(val, end="2025-12-31", accn=ACCESSION):
        return {"end": end, "val": val, "accn": accn, "fy": 2025, "fp": "FY", "form": "10-K"}

    return {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [
            dur(96_773_000_000, "2024-01-01", "2024-12-31"),        # prior-year comparative, same filing
            dur(25_000_000_000, "2025-10-01", "2025-12-31"),        # quarter inside 10-K, should be skipped
            dur(97_690_000_000),
        ]}},
        "OperatingIncomeLoss": {"units": {"USD": [dur(7_076_000_000)]}},
        "NetIncomeLoss": {"units": {"USD": [dur(7_130_000_000)]}},
        "Assets": {"units": {"USD": [inst(122_070_000_000), inst(1, accn="other")]}},
        "Liabilities": {"units": {"USD": [inst(48_390_000_000)]}},
        "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [inst(16_139_000_000)]}},
    }}}


@pytest.fixture
def con(tmp_path):
    c = connect(tmp_path / "test.duckdb")
    c.execute("INSERT INTO companies (cik, ticker, name) VALUES ('0000000001', 'ACME', 'Acme Corp')")
    c.execute("INSERT INTO filings (accession, cik, ticker, form_type, filing_date, period_end, primary_doc, source_url) "
              "VALUES (?, '0000000001', 'ACME', '10-K', DATE '2026-02-01', DATE '2025-12-31', 'acme.htm', 'https://example.com/acme.htm')",
              [ACCESSION])
    c.execute("INSERT INTO raw_documents (accession, local_path) VALUES (?, ?)", [ACCESSION, str(FIXTURES / "sample_10k.htm")])
    yield c
    c.close()


class FakeLLM:
    """Stands in for a real model so the pipeline runs offline and deterministically.
    Speaks the same neutral interface as every provider adapter (src/llm/types.py)."""

    provider = "fake"
    model = "fake-model"

    def __init__(self):
        self.investigation_step = 0
        self.calls = []

    def complete(self, *, system, messages, tools=None, tool_choice="auto", max_tokens=1024):
        self.calls.append({"tools": [t["name"] for t in tools or []], "tool_choice": tool_choice})
        usage = Usage(1000, 200)
        tool_names = [t["name"] for t in tools or []]
        if "record_financial_metrics" in tool_names and "earnings press release" in messages[0]["content"]:
            # the company's earnings release: same figures as the filed statements, except operating income,
            # which the release shows differently (as if revised before the 10-K was filed)
            metrics = [
                dict(metric="revenue", found=True, value=97690, unit_scale="millions", period_end="2025-12-31",
                     period_months=12, source_quote="Total revenues | $ 97,690", chunk_id=0, confidence=0.95),
                dict(metric="operating_income", found=True, value=7050, unit_scale="millions", period_end="2025-12-31",
                     period_months=12, source_quote="Operating income | 7,050", chunk_id=0, confidence=0.95),
                dict(metric="net_income", found=True, value=7130, unit_scale="millions", period_end="2025-12-31",
                     period_months=12, source_quote="Net income | $ 7,130", chunk_id=0, confidence=0.95),
                dict(metric="total_assets", found=True, value=122070, unit_scale="millions", period_end="2025-12-31",
                     source_quote="Total assets | $ 122,070", chunk_id=0, confidence=0.95),
            ]
            return LLMResponse(model=self.model, provider=self.provider, usage=usage, tool_calls=[
                ToolCall("t0", "record_financial_metrics", {"currency": "USD", "metrics": metrics})])
        if "record_financial_metrics" in tool_names:
            metrics = [
                dict(metric="revenue", found=True, value=97690, unit_scale="millions", period_end="2025-12-31",
                     period_months=12, source_quote="Total revenues | 97,690 | 96,773", chunk_id=0, confidence=0.97),
                # deliberate scale error: model forgot the 'in millions' header
                dict(metric="operating_income", found=True, value=7076, unit_scale="ones", period_end="2025-12-31",
                     period_months=12, source_quote="Income from operations | 7,076 | 8,891", chunk_id=0, confidence=0.6),
                # deliberate wrong column (prior year)
                dict(metric="net_income", found=True, value=14997, unit_scale="millions", period_end="2025-12-31",
                     period_months=12, source_quote="Net income | 7,130 | 14,997", chunk_id=0, confidence=0.9),
                dict(metric="total_assets", found=True, value=122070, unit_scale="millions", period_end="2025-12-31",
                     source_quote="Total assets | 122,070 | 106,618", chunk_id=0, confidence=0.95),
                dict(metric="total_liabilities", found=True, value=48390, unit_scale="millions", period_end="2025-12-31",
                     source_quote="Total liabilities | 48,390 | 43,009", chunk_id=0, confidence=0.95),
                dict(metric="cash_and_equivalents", found=False, confidence=0.3),
            ]
            return LLMResponse(model=self.model, provider=self.provider, usage=usage, tool_calls=[
                ToolCall("t0", "record_financial_metrics", {"currency": "USD", "metrics": metrics})])
        # investigation agent: one evidence call, then a finding
        self.investigation_step += 1
        if self.investigation_step % 2 == 1:
            msg = messages[0]["content"]
            acc = msg.split("accession ")[1].split(",")[0]
            metric = msg.split("metric ")[1].rstrip(").")
            return LLMResponse(model=self.model, provider=self.provider, usage=usage, tool_calls=[
                ToolCall("a1", "get_source_evidence", {"accession": acc, "metric": metric})])
        return LLMResponse(model=self.model, provider=self.provider, usage=usage, tool_calls=[
            ToolCall("a2", "report_finding", {
                "cause": "unit_mismatch", "explanation": "Table is in millions; value was taken without scale.",
                "citations": [{"source": "filing_text", "chunk_id": 0, "quote": "Net income | 7,130 | 14,997"},
                              {"source": "xbrl", "concept": "us-gaap:NetIncomeLoss", "period_start": "2025-01-01",
                               "period_end": "2025-12-31", "value": 7_130_000_000}]})])


@pytest.fixture
def fake_llm():
    return FakeLLM()


@pytest.fixture
def facts():
    return company_facts()


def dump(obj):
    return json.dumps(obj, default=str)


__all__ = ["ACCESSION", "date"]


PIPELINE_RUN = "20261201T000000-abc123"


@pytest.fixture
def pipeline_con(con, fake_llm, facts, monkeypatch, capsys):
    """The fixture company run through extract -> reconcile -> investigate -> quality with the CLI and a fake
    model, so the run log, model calls and quality results are what a real run writes. ACME gets a software
    industry code so it lands in a peer group."""
    from src import cli
    from test_pipeline_end_to_end import _load_xbrl
    _load_xbrl(con, facts)
    con.execute("UPDATE companies SET sic = '7372', sic_description = 'Services-Prepackaged Software'")
    monkeypatch.setattr(cli, "connect", lambda: con)
    monkeypatch.setattr("src.llm.get_llm", lambda *a, **k: fake_llm)
    for step in (["extract", "--tickers", "ACME"], ["reconcile"], ["investigate"], ["quality"]):
        cli.main(step + ["--run-id", PIPELINE_RUN])
    capsys.readouterr()
    return con
