"""Runs extract -> reconcile -> investigate -> quality -> evaluate offline with a fake LLM."""
from datetime import date

from conftest import ACCESSION
from src.agent.investigator import investigate_flagged
from src.db import upsert
from src.evaluation.metrics import label_metrics, operational_metrics
from src.extraction.structured_extractor import extract_all
from src.ingestion.xbrl import select_fact
from src.quality.checks import run_checks
from src.reconciliation.reconciler import reconcile

RUN = "test-run"


def _load_xbrl(con, facts):
    rows = []
    for m in ["revenue", "operating_income", "net_income", "total_assets", "total_liabilities", "cash_and_equivalents"]:
        f = select_fact(facts, m, ACCESSION, date(2025, 12, 31), "10-K")
        rows.append({"cik": "0000000001", "accession": ACCESSION, "metric": m, "xbrl_tag": f["xbrl_tag"],
                     "unit": "USD", "value": f["value"], "period_start": f["period_start"],
                     "period_end": f["period_end"], "fiscal_year": 2025, "fiscal_period": "FY", "form_type": "10-K"})
    upsert(con, "xbrl_facts", rows, ["accession", "metric"])


def test_end_to_end(con, fake_llm, facts):
    _load_xbrl(con, facts)
    from src.config import METRICS
    # one row per metric: the 6 the fake model answered, and the rest recorded as omitted (not silently absent)
    assert extract_all(con, fake_llm, RUN, tickers=["ACME"]) == len(METRICS)
    omitted = {m for (m,) in con.execute("SELECT metric FROM extracted_facts WHERE omitted").fetchall()}
    assert omitted == set(METRICS) - {"revenue", "operating_income", "net_income", "total_assets",
                                      "total_liabilities", "cash_and_equivalents"}
    # every row records the definitions, prompt and model that produced it
    lineage = con.execute("""SELECT DISTINCT definitions_version, prompt_version, provider, model
                             FROM extracted_facts""").fetchall()
    assert len(lineage) == 1 and lineage[0][2:] == ("fake", "fake-model") and all(lineage[0])
    assert reconcile(con, RUN) == len(METRICS)  # every extracted row, omitted ones included, is reconciled
    # an omitted metric with nothing in XBRL either is simply not reported; it is not sent to review
    assert con.execute("""SELECT DISTINCT status, needs_review FROM reconciliation_results r JOIN extracted_facts e
                          USING (run_id, accession, metric) WHERE e.omitted""").fetchall() == [("missing_both", False)]

    status = dict(con.execute("SELECT metric, status || ':' || reason FROM reconciliation_results").fetchall())
    assert status["revenue"] == "match:exact"
    assert status["operating_income"] == "mismatch:unit_scale_mismatch"
    assert status["net_income"] == "mismatch:material_difference"  # wrong column: the prior year, a material gap
    assert status["cash_and_equivalents"] == "missing_llm:llm_not_found"

    stats = {}
    assert investigate_flagged(con, fake_llm, RUN, stats=stats) == 3
    # the scale error and the missed value are proven by the data: findings from rules, no model call;
    # the wrong column has no tagged prior-year value in this fixture to prove it, so the agent looks
    assert stats == {"by_rules": 2, "by_agent": 1, "failed": 0}
    found = {m: (c, how, ok, rec) for m, c, how, ok, rec in con.execute("""
        SELECT r.metric, i.cause, i.method, i.citations_verified, i.recommended_value
        FROM investigations i JOIN reconciliation_results r USING (reconciliation_id)""").fetchall()}
    assert found["operating_income"] == ("unit_mismatch", "rules", True, 7_076_000_000)
    assert found["cash_and_equivalents"] == ("llm_extraction_error", "rules", True, 16_139_000_000)
    assert found["net_income"][1:3] == ("agent", True)  # its quote and XBRL fact both check out

    checks = {c["check"]: c["passed"] for c in run_checks(con, RUN)}
    assert checks["source_quote_found_in_filing"]
    assert checks["valid_currency_and_scale"]

    ops = operational_metrics(con, RUN)
    assert ops["llm_failure_rate"] == 0
    assert ops["xbrl_agreement_rate"] == round(3 / 5, 4)
    assert 0 < ops["human_review_rate"] <= 1

    def label(metric, value, **kw):
        return {"accession": ACCESSION, "ticker": "ACME", "form_type": "10-K", "metric": metric,
                "not_reported": value is None, "true_value": value, "true_unit_scale": "millions",
                "true_period_end": "2025-12-31", "true_period_months": kw.get("months", 12)}
    labels = [
        label("revenue", 97_690_000_000),          # right
        label("net_income", 7_130_000_000),        # model took the prior-year column: wrong, and flagged
        label("cash_and_equivalents", 16_139_000_000, months=None),  # model missed it: wrong, and flagged
    ]
    lm = label_metrics(con, RUN, labels)
    assert lm["case_accuracy"] == round(1 / 3, 4)
    assert lm["numeric_accuracy"] == 0.5
    assert lm["extraction_errors"] == 2
    assert lm["error_detection_recall"] == 1.0 and lm["error_detection_precision"] == 1.0
    assert lm["missed_errors"] == []


class TextFirstLLM:
    """Answers in plain text the first time, then calls the tool when asked again."""
    provider, model = "fake", "fake-model"

    def __init__(self, inner):
        self.inner, self.n = inner, 0

    def complete(self, **kw):
        self.n += 1
        if self.n == 1:
            from src.llm.types import LLMResponse
            return LLMResponse(text="Here are the metrics...", model=self.model, provider=self.provider, stop_reason="end_turn")
        return self.inner.complete(**kw)


def test_extraction_retries_when_model_answers_in_text(con, fake_llm, facts):
    _load_xbrl(con, facts)
    llm = TextFirstLLM(fake_llm)
    from src.config import METRICS
    assert extract_all(con, llm, RUN, tickers=["ACME"]) == len(METRICS)
    assert llm.n == 2
    assert con.execute("SELECT count(*) FROM llm_calls WHERE purpose = 'extraction'").fetchone()[0] == 2


def test_agent_picks_up_every_row_needing_review(con, fake_llm):
    rows = [  # (id, status, needs_review): a value with nothing to check it against must be investigated
        ("r1", "missing_xbrl", True), ("r2", "match", True), ("r3", "match", False), ("r4", "missing_both", False)]
    for rid, status, review in rows:
        con.execute("""INSERT INTO reconciliation_results (reconciliation_id, run_id, accession, metric, status,
                       severity, needs_review) VALUES (?, 'sel', ?, 'revenue', ?, 'low', ?)""",
                    [rid, ACCESSION, status, review])
    assert investigate_flagged(con, fake_llm, "sel") == 2
    assert {r[0] for r in con.execute("SELECT reconciliation_id FROM investigations").fetchall()} == {"r1", "r2"}


def test_investigations_are_not_repeated_unless_the_row_changed(con, fake_llm):
    from src.agent.investigator import pending_investigations
    extract_all(con, fake_llm, RUN, tickers=["ACME"])
    reconcile(con, RUN)
    flagged = pending_investigations(con, RUN)
    assert flagged and investigate_flagged(con, fake_llm, RUN) == len(flagged)
    calls = len(fake_llm.calls)
    assert pending_investigations(con, RUN) == []                    # all current: a rerun costs nothing
    assert investigate_flagged(con, fake_llm, RUN) == 0 and len(fake_llm.calls) == calls
    assert len(pending_investigations(con, RUN, redo=True)) == len(flagged)
    reconcile(con, RUN)                                              # same evidence (a recheck): findings reused
    assert pending_investigations(con, RUN) == []
    con.execute("UPDATE extracted_facts SET value = 15000000000 WHERE metric = 'net_income'")
    reconcile(con, RUN)                                              # the evidence changed: due again
    assert len(pending_investigations(con, RUN)) == 1


def test_cli_investigate_with_nothing_pending_needs_no_model(con, monkeypatch, capsys):
    import json
    from src import cli
    import src.llm
    monkeypatch.setattr(cli, "connect", lambda: con)
    monkeypatch.setattr(src.llm, "get_llm", lambda: (_ for _ in ()).throw(AssertionError("model created")))
    from conftest import FakeLLM
    extract_all(con, FakeLLM(), RUN, tickers=["ACME"])
    con.execute("UPDATE extracted_facts SET confidence = 0.99")
    reconcile(con, RUN)
    con.execute("UPDATE reconciliation_results SET needs_review = false")
    cli.main(["investigate", "--run-id", RUN])
    assert json.loads(capsys.readouterr().out)["result"] == {"investigated": 0, "pending": 0}
