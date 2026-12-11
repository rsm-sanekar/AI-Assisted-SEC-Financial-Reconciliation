"""AI-Assisted SEC Financial Reconciliation app: overview, company drill-down, review queue, checks, peers, ontology, health, data, Ask.

Run: streamlit run src/review/streamlit_app.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import streamlit as st  # noqa: E402

st.set_page_config(page_title="AI-Assisted SEC Financial Reconciliation", layout="wide")
PAGES = Path(__file__).parent / "views"  # not "pages": Streamlit would auto-list that folder before the navigation loads
from src.review.source import describe, refresh  # noqa: E402

with st.sidebar:
    st.caption(describe())
    if st.button("Reload data"):
        refresh()
st.navigation({
    "": [st.Page(PAGES / "overview.py", title="Overview", default=True)],
    "Explore": [
        st.Page(PAGES / "company.py", title="Company"),
        st.Page(PAGES / "peer_comparison.py", title="Peer comparison"),
        st.Page(PAGES / "ask.py", title="Ask"),
        st.Page(PAGES / "data_explorer.py", title="Data explorer"),
    ],
    "Quality": [
        st.Page(PAGES / "review_queue.py", title="Review queue"),
        st.Page(PAGES / "checks.py", title="Checks"),
        st.Page(PAGES / "ontology.py", title="Ontology"),
    ],
    "Operations": [st.Page(PAGES / "pipeline_health.py", title="Pipeline health")],
}).run()
