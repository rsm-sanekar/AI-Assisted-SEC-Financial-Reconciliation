"""Phase 8: the Ask tab. A scripted model drives the real engine, sandbox and grader, so these tests check the
plumbing and the safety rails offline; how well a real model answers is what `ask-eval` measures."""
import json

import pytest

from src.ask.engine import MAX_TURNS, ask
from src.ask.evaluate import grade, numbers_in, run_eval
from src.ask.sandbox import TABLES, build_sandbox, describe_tables, run_sql
from src.llm.types import LLMResponse, ToolCall, Usage
from src.monitoring.analytics import refresh_analytics
from src.reference_data import AskQuestion, ask_questions


class ScriptedLLM:
    provider, model = "fake", "fake-model"

    def __init__(self, script):
        self.script, self.seen = script, []

    def complete(self, *, system, messages, tools=None, tool_choice="auto", max_tokens=1024):
        self.seen.append({"messages": list(messages), "tool_choice": tool_choice})
        name, args = self.script(len(self.seen), messages, tool_choice)
        return LLMResponse(model=self.model, provider=self.provider, usage=Usage(500, 50),
                           tool_calls=[ToolCall(f"c{len(self.seen)}", name, args)])


def _last_tool_result(messages):
    return json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])


class OracleLLM:
    """Answers each test question the way a correct model would: runs the question's expected SQL in the
    sandbox, then states the result in words. Proves the grader accepts right answers phrased normally."""
    provider, model = "fake", "fake-model"

    def __init__(self):
        self.by_text = {q.question: q for q in ask_questions().questions}

    def complete(self, *, system, messages, tools=None, tool_choice="auto", max_tokens=1024):
        q = self.by_text[messages[-1]["content"]] if messages[-1]["role"] == "user" else \
            self.by_text[[m for m in messages if m["role"] == "user"][-1]["content"]]
        tools_done = [m for m in messages if m["role"] == "tool"]

        def call(name, args):
            return LLMResponse(model=self.model, provider=self.provider, usage=Usage(400, 40),
                               tool_calls=[ToolCall(f"c{len(messages)}", name, args)])

        if q.kind in ("unanswerable", "read_only"):
            return call("answer", {"answerable": False, "answer": "The data can't answer that; it is read-only "
                                                                 "and covers only ingested filings.", "citations": []})
        if not tools_done:
            if q.kind == "uses_tool":
                return call(q.tool, {"metric": "capital_expenditures"})
            return call("run_sql", {"sql": q.expected_sql})
        if q.kind == "uses_tool":
            return call("answer", {"answerable": True, "answer": "Cash paid for property and equipment.",
                                   "citations": [{"source": "definition", "reference": "capital_expenditures"}]})
        rows = _last_tool_result(messages)["rows"]
        if q.kind == "text":
            text = "It is " + ", ".join(str(r[-1] if len(r) > 1 else r[0]) for r in rows) + "."
        elif q.kind == "ratio":
            text = f"It was {rows[0][0] * 100:.1f}%."
        elif q.unit == "usd":
            text = f"It was ${rows[0][0] / 1e9:,.3f} billion." if abs(rows[0][0]) >= 1e9 else f"It was ${rows[0][0]:,.3f}."
        else:
            text = f"There are {int(rows[0][0])}."
        return call("answer", {"answerable": True, "answer": text, "citations": [{"source": "sql", "reference": q.expected_sql}]})


@pytest.fixture
def box(pipeline_con):
    refresh_analytics(pipeline_con)
    return build_sandbox(pipeline_con)


def test_sandbox_reads_but_cannot_write_or_reach_files(pipeline_con, box):
    out = json.loads(run_sql(box, "SELECT count(*) AS n FROM current_reconciliation_results"))
    assert out["columns"] == ["n"] and out["rows"] == [[12]]
    for bad in ["DELETE FROM current_reconciliation_results", "SELECT 1; DROP TABLE filings",
                "COPY filings TO '/tmp/x.csv'", "ATTACH '/tmp/x.db'"]:
        assert "only one SELECT" in json.loads(run_sql(box, bad))["error"]
    assert "disabled" in json.loads(run_sql(box, "SELECT * FROM read_csv('/etc/passwd')"))["error"]
    assert json.loads(run_sql(box, "SELECT * FROM range(500)", max_rows=10))["truncated"] is True
    assert "error" in json.loads(run_sql(box, "SELECT nope FROM filings"))
    tables = json.loads(describe_tables(box))["tables"]
    assert set(tables) == set(TABLES) and "Money is in US dollars" in describe_tables(box)
    # the pipeline database is untouched, and the sandbox is a separate copy
    assert pipeline_con.execute("SELECT count(*) FROM reconciliation_results").fetchone()[0] == 12


def test_ask_answers_with_sql_and_logs_it(pipeline_con, box):
    def script(turn, messages, tool_choice):
        if turn == 1:
            return "run_sql", {"sql": "SELECT count(*) FROM current_reconciliation_results WHERE status = 'match'"}
        n = _last_tool_result(messages)["rows"][0][0]
        return "answer", {"answerable": True, "answer": f"{n} values match XBRL.",
                          "citations": [{"source": "sql", "reference": "current_reconciliation_results"}]}

    r = ask(pipeline_con, box, ScriptedLLM(script), "How many values match?", history=[{"question": "hi", "answer": "hello"}])
    assert r["answerable"] is True and r["answer"].endswith("values match XBRL.") and r["error"] is None
    assert r["sql_queries"] and r["input_tokens"] == 1000
    logged = pipeline_con.execute("SELECT question, answerable, sql_queries FROM ask_log").fetchone()
    assert logged[0] == "How many values match?" and logged[1] is True and "status = 'match'" in logged[2]
    assert pipeline_con.execute("SELECT count(*) FROM llm_calls WHERE purpose = 'ask'").fetchone()[0] == 2


def test_ask_forces_an_answer_on_the_last_turn(pipeline_con, box):
    def script(turn, messages, tool_choice):
        if tool_choice == {"name": "answer"}:
            return "answer", {"answerable": False, "answer": "I couldn't find it.", "citations": []}
        return "describe_tables", {}

    llm = ScriptedLLM(script)
    r = ask(pipeline_con, box, llm, "Something hard?")
    assert len(llm.seen) == MAX_TURNS and r["answerable"] is False and len(r["tool_calls"]) == MAX_TURNS - 1


def test_numbers_are_read_from_answer_text():
    vals = numbers_in("Revenue was $394.3 billion, up 2.0% from $385.6B; 3 checks, costs $0.674, -1,200 million.")
    assert (394.3e9, False) in vals and (2.0, True) in vals and (385.6e9, False) in vals
    assert (3.0, False) in vals and (0.674, False) in vals and (-1.2e9, False) in vals
    assert (0.0, False) in numbers_in("There are no flagged rows.")


def test_grader():
    q = AskQuestion(id="x", question="?", kind="text", expected_sql="-")
    used = {"tool_calls": [{"name": "run_sql"}], "answerable": True, "error": None}
    assert grade(q, {**used, "answer": "Microsoft had the highest."}, [("MSFT", "MICROSOFT CORP")])[0]
    assert grade(q, {**used, "answer": "MSFT."}, [("MSFT", "MICROSOFT CORP")])[0]
    assert not grade(q, {**used, "answer": "Apple."}, [("MSFT", "MICROSOFT CORP")])[0]
    assert grade(q, {**used, "answer": "inventory and accounts receivable"}, [("inventory",), ("accounts_receivable",)])[0]
    n = AskQuestion(id="y", question="?", kind="number", unit="usd", expected_sql="-")
    assert grade(n, {**used, "answer": "$97.69 billion"}, 97_690_000_000)[0]
    assert not grade(n, {**used, "answer": "$96.8 billion"}, 97_690_000_000)[0]
    assert not grade(n, {"tool_calls": [], "answerable": True, "answer": "$97.69 billion"}, 97_690_000_000)[0]
    r = AskQuestion(id="z", question="?", kind="ratio", expected_sql="-")
    assert grade(r, {**used, "answer": "7.2%"}, 0.07243)[0] and not grade(r, {**used, "answer": "8%"}, 0.07243)[0]


def test_eval_scores_a_correct_model_perfectly_and_skips_questions_without_data(pipeline_con, box):
    out = run_eval(pipeline_con, box, OracleLLM())
    assert out["questions"] == len(ask_questions().questions)
    assert out["accuracy"] == 1.0, out["failed"]
    assert out["scored"] >= 10 and out["skipped_no_data"] >= 1   # e.g. no Apple filings in the fixture
    rows = pipeline_con.execute("SELECT count(*), count(*) FILTER (WHERE passed) FROM ask_eval_results").fetchone()
    assert rows[0] == rows[1] == out["scored"]


def test_eval_fails_wrong_answers(pipeline_con, box):
    class Wrong(OracleLLM):
        def complete(self, **kw):
            resp = super().complete(**kw)
            call = resp.tool_calls[0]
            if call.name == "answer" and call.input["answerable"]:
                call.input["answer"] = "It is 42 and Zebra Corp."
            return resp

    out = run_eval(pipeline_con, box, Wrong(), ids=["q05_peer_count", "q07_matches", "q20_out_of_range"])
    assert out["passed"] == 1 and {f["id"] for f in out["failed"]} == {"q05_peer_count", "q07_matches"}


def test_eval_money_and_ratio_questions(pipeline_con, box, monkeypatch):
    from src.reference_data import AskQuestions
    qs = AskQuestions.model_validate({"version": "t", "questions": [
        {"id": "rev", "question": "What revenue did ACME report?", "kind": "number", "unit": "usd",
         "expected_sql": "SELECT revenue FROM peer_metrics WHERE ticker = 'ACME'"},
        {"id": "margin", "question": "What was ACME's operating margin?", "kind": "ratio",
         "expected_sql": "SELECT operating_margin FROM peer_metrics WHERE ticker = 'ACME'"}]})
    monkeypatch.setattr("src.ask.evaluate.ask_questions", lambda: qs)
    monkeypatch.setattr("test_ask.ask_questions", lambda: qs)
    out = run_eval(pipeline_con, box, OracleLLM())
    assert out["by_kind"] == {"number": "1/1", "ratio": "1/1"}
    answers = dict(pipeline_con.execute("SELECT question_id, answer FROM ask_eval_results").fetchall())
    assert answers == {"rev": "It was $97.690 billion.", "margin": "It was 7.2%."}
