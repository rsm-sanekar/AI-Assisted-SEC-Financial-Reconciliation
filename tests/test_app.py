"""The Streamlit pages render on real pipeline output without errors (headless, with Streamlit's AppTest)."""
import json
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from src.llm.types import LLMResponse, ToolCall, Usage

APP = Path(__file__).resolve().parents[1] / "src" / "review"


@pytest.fixture
def app_db(pipeline_con, tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.duckdb"))  # the database pipeline_con wrote
    st.cache_resource.clear()
    yield pipeline_con
    st.cache_resource.clear()


def _run(path: Path) -> AppTest:
    at = AppTest.from_file(str(path), default_timeout=60)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    return at


def test_app_opens_on_the_overview(app_db):
    at = _run(APP / "streamlit_app.py")
    assert at.title[0].value == "AI-Assisted SEC Financial Reconciliation"
    labels = [m.label for m in at.metric]
    assert labels[:2] == ["Companies", "Filings read by the model"]
    assert at.metric[3].value == "3 of 5"  # the fixture's matches, compared at printed precision


def test_review_queue(app_db):
    at = _run(APP / "views" / "review_queue.py")
    assert len(at.expander) == 3  # the fixture run flags three rows
    assert any("Why it's here" in m.value for m in at.markdown)


def test_company_page_shows_figures_and_checks(app_db):
    at = _run(APP / "views" / "company.py")
    assert at.selectbox[0].value == "ACME"
    assert {"Figures in this filing", "Checks on this filing", "Over time"} <= {h.value for h in at.subheader}
    assert len(at.dataframe) >= 2


def test_checks_ontology_and_data_explorer_pages(app_db):
    at = _run(APP / "views" / "checks.py")
    assert any(h.value == "Failures and flags" for h in at.subheader)
    at = _run(APP / "views" / "ontology.py")
    assert at.tabs and len(at.dataframe) >= 2
    at = _run(APP / "views" / "data_explorer.py")
    assert at.selectbox[1].value == "current_reconciliation_results"
    at.multiselect[0].select("ACME").run()
    assert not at.exception and any("rows match" in c.value for c in at.caption)


def test_pipeline_health(app_db):
    from src.monitoring.analytics import refresh_analytics
    refresh_analytics(app_db)  # `monitor` does this at the end of every run; the app only reads
    at = _run(APP / "views" / "pipeline_health.py")
    assert [m.label for m in at.metric][:2] == ["Latest run", "Last successful ingest"]
    assert at.metric[0].value == "ok"
    assert any("Model cost across all runs" in c.value for c in at.caption)


def test_peer_comparison(app_db):
    at = _run(APP / "views" / "peer_comparison.py")
    assert at.selectbox[0].value == "Operating margin"
    at.selectbox[0].select("Revenue growth").run()  # one 10-K only: no growth, and the page says why
    assert not at.exception
    assert any("not reported" in c.value for c in at.caption)


def test_ask_page_answers_a_question(app_db, monkeypatch):
    class Fake:
        provider, model = "fake", "fake-model"
        turn = 0

        def complete(self, *, system, messages, tools=None, tool_choice="auto", max_tokens=1024):
            Fake.turn += 1
            if Fake.turn == 1:
                call = ToolCall("a", "run_sql", {"sql": "SELECT count(*) FROM peer_metrics"})
            else:
                n = json.loads(messages[-1]["content"])["rows"][0][0]
                call = ToolCall("b", "answer", {"answerable": True, "answer": f"{n} company is compared.",
                                                "citations": [{"source": "sql", "reference": "peer_metrics"}]})
            return LLMResponse(model=self.model, provider=self.provider, usage=Usage(10, 5), tool_calls=[call])

    monkeypatch.setattr("src.llm.get_llm", lambda *a, **k: Fake())
    at = _run(APP / "views" / "ask.py")
    at.chat_input[0].set_value("How many companies are compared?").run()
    assert not at.exception, [e.message for e in at.exception]
    assert any("1 company is compared." in m.value for m in at.markdown)
    assert any("SELECT count(*) FROM peer_metrics" in c.value for c in at.code)


def test_checks_written_before_categories_existed(app_db):
    """Older identity_checks rows have no category: the pages fill it from the ontology, and the
    next ontology refresh stores it."""
    app_db.execute("UPDATE identity_checks SET category = NULL")
    app_db.execute("CHECKPOINT")
    for page in ("checks.py", "company.py"):
        _run(APP / "views" / page)
    from src.ontology.layer import refresh_ontology
    refresh_ontology(app_db)
    assert app_db.execute("SELECT count(*) FROM identity_checks WHERE category IS NULL").fetchone()[0] == 0


def test_no_emoji_in_the_app():
    import re
    emoji = re.compile("[\U0001F300-\U0001FAFF☀-➿]")
    for f in [APP / "streamlit_app.py", APP / "common.py", *(APP / "views").glob("*.py")]:
        assert not emoji.search(f.read_text()), f.name


def test_account_id_never_shown(app_db, monkeypatch):
    from src.review.source import DataUnavailable, redact
    bucket = "s3://fin-recon-lake-123456789012-us-east-2"
    assert redact(bucket) == "s3://fin-recon-lake-…-us-east-2"
    assert "123456789012" not in str(DataUnavailable(
        "AccessDenied: arn:aws:sts::123456789012:assumed-role/fin-recon-pipeline/x is not authorized"))
    assert redact("Accession 0000000001-26-000001, revenue 394328000000") == \
        "Accession 0000000001-26-000001, revenue 394328000000"  # ordinary data is left alone
    import src.config as config
    monkeypatch.setattr(config, "LAKE_URI", bucket)
    at = _run(APP / "views" / "overview.py")
    shown = " ".join(m.value for m in at.markdown)
    assert "fin-recon-lake-…-us-east-2" in shown and "123456789012" not in shown


def test_review_decision_is_explicit_and_saved(app_db):
    at = _run(APP / "views" / "review_queue.py")
    assert at.radio[0].value is None and at.button[0].disabled  # nothing is approved by default
    at.radio[0].set_value("edit").run()
    assert at.number_input[0].value > 0                          # starts from the suggested value
    rid = at.radio[0].key.removeprefix("d_")
    at.text_input(key=f"r_{rid}").input("checked the balance sheet").run()
    at.button[0].click().run()
    assert not at.exception
    decision, value, reason = app_db.execute(
        "SELECT decision, corrected_value, reason FROM human_reviews").fetchone()
    assert decision == "edit" and value > 0 and reason == "checked the balance sheet"
