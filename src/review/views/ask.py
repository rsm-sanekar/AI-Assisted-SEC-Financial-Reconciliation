"""Ask: questions about the data, answered from it with read-only tools, with the evidence shown."""
from __future__ import annotations

import uuid

import streamlit as st

import src.llm as llm_mod
from src.ask.engine import ask
from src.ask.sandbox import build_sandbox
from src.reference_data import price_for
from src.review.source import DataUnavailable, local_db, redact

st.title("Ask")
st.caption("Answers come only from this project's data, through read-only queries and the investigation agent's "
           "tools. Each answer shows the SQL and evidence it used. Nothing you ask can change the data.")
st.caption("Ask uses the pipeline's own database: the agent makes many small queries, which need DuckDB's speed.")


@st.cache_resource(ttl=600)
def _sandbox(_marker: int):
    with local_db() as con:  # a read-only snapshot, taken in moments
        return build_sandbox(con)


if "ask_sid" not in st.session_state:
    st.session_state.ask_sid, st.session_state.ask_turns, st.session_state.ask_snapshot = uuid.uuid4().hex[:12], [], 0
if st.sidebar.button("Refresh data snapshot"):
    st.session_state.ask_snapshot += 1
if st.sidebar.button("New conversation"):
    st.session_state.ask_sid, st.session_state.ask_turns = uuid.uuid4().hex[:12], []


def show(turn: dict) -> None:
    with st.chat_message("user"):
        st.write(turn["question"])
    with st.chat_message("assistant"):
        if turn.get("error"):
            st.error(redact(turn["error"]))
        if turn["answer"]:
            if turn["answerable"]:
                st.write(redact(turn["answer"]))
            else:
                st.warning(redact(turn["answer"]))
        p = price_for(turn.get("model"))
        cost = (turn["input_tokens"] * p.input_per_mtok + turn["output_tokens"] * p.output_per_mtok) / 1e6 if p else None
        with st.expander("How this was answered"):
            for c in turn["citations"]:
                st.caption(f"{c.get('source')}: {c.get('reference')}")
            for q in turn["sql_queries"]:
                st.code(q, language="sql")
            other = [c for c in turn["tool_calls"] if c["name"] not in ("run_sql", "describe_tables")]
            for c in other:
                st.caption(f"tool {c['name']}: {c['input']}")
            st.caption(f"{len(turn['tool_calls'])} tool calls · {turn['latency_seconds']:.1f} s · "
                       f"{turn['input_tokens']:,} in / {turn['output_tokens']:,} out tokens"
                       + (f" · ${cost:.3f}" if cost is not None else ""))


for t in st.session_state.ask_turns:
    show(t)

EXAMPLES = ["Which company had the highest operating margin in its latest 10-K?",
            "How many values in the latest results match XBRL, and how many need review?",
            "Which accounting identity checks passed only with the company's own tagged items, and why?"]
picked = None
if not st.session_state.ask_turns:
    cols = st.columns(len(EXAMPLES))
    for col, ex in zip(cols, EXAMPLES):
        if col.button(ex):
            picked = ex

question = st.chat_input("Ask about filings, values, checks, peers or runs") or picked
if question:
    try:
        llm = llm_mod.get_llm()
    except Exception as e:  # no API key, unknown provider, ...
        st.error(f"The model isn't available: {e}")
        st.stop()
    with st.spinner("Looking it up..."):
        history = [{"question": t["question"], "answer": t["answer"]} for t in st.session_state.ask_turns[-5:]]
        try:
            box = _sandbox(st.session_state.ask_snapshot).cursor()
            with local_db(write=True) as con:  # held for this question only (the agent's tools, ask_log)
                turn = ask(con, box, llm, question, history=history, session_id=st.session_state.ask_sid)
        except DataUnavailable as e:
            st.warning(str(e))
            st.stop()
    st.session_state.ask_turns.append(turn)
    show(turn)
