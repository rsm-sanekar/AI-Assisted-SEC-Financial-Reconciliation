"""Human review queue for flagged reconciliation results (a page of src/review/streamlit_app.py)."""
from __future__ import annotations

import json

import pandas as pd
import streamlit as st

from src.review.common import GROUNDING, STATUS, intro, metric_name, reasons_text, usd
from src.review.source import DataUnavailable, local_db, refresh

st.title("Review queue")
intro("Figures the checks flagged, each with the reason in plain words, the agent's finding, and the evidence. "
      "Approve the figure, reject it, or enter the correct value.")
st.caption("Reads and writes the pipeline's own database, so a decision takes effect at once.")


def read(sql: str, params=None) -> pd.DataFrame:
    try:
        with local_db() as con:  # open only for this read, so the pipeline can run while the app is up
            return con.execute(sql, params or []).df()
    except DataUnavailable as e:
        st.warning(str(e))
        st.stop()


runs = read("SELECT DISTINCT run_id FROM reconciliation_results ORDER BY run_id DESC").run_id.tolist()
if not runs:
    st.info("No reconciliation results yet. Run the pipeline first.")
    st.stop()

CURRENT = "Latest result for every filing"
choice = st.sidebar.selectbox("Show", [CURRENT, *runs],
                              help="The latest result for every filing and metric, or one pipeline run's results")
scope = ("r.run_id IN (SELECT run_id FROM current_reconciliation_results c "
         "WHERE c.accession = r.accession AND c.metric = r.metric)" if choice == CURRENT else "r.run_id = ?")
params = [] if choice == CURRENT else [choice]
only_pending = st.sidebar.checkbox("Only pending review", value=True)
reviewer = st.sidebar.text_input("Reviewer", value="analyst")

q = """
SELECT r.reconciliation_id, r.accession, r.ticker, f.form_type, f.period_end, r.metric, r.llm_value, r.xbrl_value,
       r.difference_percentage, e.confidence, e.source_text, e.citation_found, r.evidence_url,
       r.status, r.severity, r.reason, r.review_reasons, r.review_status,
       r.grounding, r.cited_concepts, r.xbrl_row_label, coalesce(r.xbrl_concept, x.xbrl_tag) AS xbrl_tag,
       r.restated_later, r.current_xbrl_value, r.restated_by,
       i.cause, i.explanation, i.citations, i.method, i.citations_verified, i.citation_checks, i.recommended_value
FROM reconciliation_results r
JOIN filings f USING (accession)
LEFT JOIN extracted_facts e ON e.accession = r.accession AND e.metric = r.metric AND e.run_id = r.run_id
LEFT JOIN investigations i USING (reconciliation_id)
LEFT JOIN xbrl_facts x ON x.accession = r.accession AND x.metric = r.metric
WHERE """ + scope + """ AND r.needs_review
""" + (" AND r.review_status = 'pending'" if only_pending else "") + " ORDER BY r.severity, r.ticker, r.metric"
df = read(q, params)
# checks that failed for the same filings and runs, shown with each row
check_scope = ("v.run_id IN (SELECT run_id FROM current_reconciliation_results c WHERE c.accession = v.accession)"
               if choice == CURRENT else "v.run_id = ?")
value_fails = read(f"""SELECT accession, metric, check_name, explanation FROM validation_results v
                       WHERE {check_scope} AND status = 'fail' AND severity = 'error'""", params)
identity_fails = read(f"""SELECT accession, rule, lhs_value, rhs_value, difference, explanation FROM identity_checks v
                          WHERE {check_scope} AND status = 'fail' AND severity = 'error'""", params)

c1, c2, c3 = st.columns(3)
if df.empty:
    st.success("Nothing waiting for review" + ("." if choice == CURRENT else " in this run."))
c1.metric("Needs review", len(df))
c2.metric("High severity", int((df["severity"] == "high").sum()) if len(df) else 0)
c3.metric("Investigated (rules or agent)", int(df["cause"].notna().sum()) if len(df) else 0)

for _, r in df.iterrows():
    title = f"{r.ticker} · {r.form_type} {pd.Timestamp(r.period_end):%b %d, %Y} · {metric_name(r.metric)} · {STATUS.get(r.status, r.status)}"
    with st.expander(title):
        a, b = st.columns(2)
        a.metric("Model's value", usd(r.llm_value) if pd.notna(r.llm_value) else "not found",
                 help=f"{r.llm_value:,.0f}" if pd.notna(r.llm_value) else None)
        b.metric("XBRL value", usd(r.xbrl_value) if pd.notna(r.xbrl_value) else "none",
                 help=f"{r.xbrl_value:,.0f}" if pd.notna(r.xbrl_value) else None)
        st.write(f"**Why it's here:** {reasons_text(r.review_reasons)} (severity {r.severity}"
                 + (f", model confidence {r.confidence:.2f}" if pd.notna(r.confidence) else "") + ")")
        if pd.notna(r.source_text):
            st.write(f"**Source quote** ({'verified' if r.citation_found is True else 'NOT verified'}): {r.source_text}")
        else:
            st.write("**Source quote:** none (the model did not find this value)")
        if pd.notna(r.grounding):
            st.write(f"**Where it came from:** {GROUNDING.get(r.grounding, r.grounding)}"
                     + (f" · concept on that number: `{r.cited_concepts}`" if pd.notna(r.cited_concepts) else ""))
        if pd.notna(r.xbrl_tag):
            st.write(f"**XBRL check used:** `{r.xbrl_tag}`"
                     + (f" on the printed row \"{r.xbrl_row_label}\"" if pd.notna(r.xbrl_row_label) else ""))
        if r.restated_later is True:
            st.caption(f"XBRL value as filed; a later filing ({r.restated_by}) changed it to {r.current_xbrl_value:,.0f}.")
        vf = value_fails[(value_fails.accession == r.accession) & (value_fails.metric == r.metric)]
        for name, note in zip(vf.check_name, vf.explanation):
            note = note if isinstance(note, str) else None
            st.warning(f"Value check failed: **{name.replace('_', ' ')}**" + (f". {note}" if note else ""))
        if "identity_failed" in (r.review_reasons if pd.notna(r.review_reasons) else ""):
            idf = identity_fails[identity_fails.accession == r.accession]
            for rule, lhs, rhs, diff, note in zip(idf.rule, idf.lhs_value, idf.rhs_value, idf.difference, idf.explanation):
                note = note if isinstance(note, str) else None
                st.warning(f"Accounting check failed: **{rule.replace('_', ' ')}**: {usd(lhs)} vs {usd(rhs)} (off by {usd(diff)})"
                           + (f". {note}" if note else ""))
        st.write(f"[Open filing]({r.evidence_url})")
        if pd.notna(r.cause):
            who = "Proven by the data (no model)" if r.method == "rules" else "Agent finding"
            st.info(f"{who}: **{r.cause.replace('_', ' ')}**. {r.explanation}"
                    + (f" Suggested value: {usd(r.recommended_value)}." if pd.notna(r.recommended_value) else ""))
            if r.citations_verified is False or (pd.isna(r.citations_verified) and r.method == "agent"):
                st.warning("The finding's citations didn't all check out against the filing and XBRL, so treat it "
                           "as unverified.")
            try:
                for c in json.loads(r.citation_checks or r.citations or "[]"):
                    ref = c.get("quote") or c.get("reference") or " ".join(
                        str(c[k]) for k in ("concept", "period_start", "period_end", "value") if c.get(k) is not None)
                    mark = "" if "valid" not in c else ("checked: " if c["valid"] else "NOT VERIFIED: ")
                    st.caption(f"{mark}{c.get('source')}: {ref}" + (f" ({c['why']})" if c.get("why") else ""))
            except (json.JSONDecodeError, TypeError):
                pass
        choices = {"approve": "The model's value is right", "reject": "The model's value is wrong",
                   "edit": "Correct it to another value"}
        decision = st.radio("Your decision", list(choices), format_func=choices.get, index=None,
                            key=f"d_{r.reconciliation_id}", horizontal=True)
        start = r.recommended_value if pd.notna(r.recommended_value) else r.xbrl_value
        corrected = None
        if decision == "edit":
            corrected = st.number_input("Correct value (USD)", value=float(start) if pd.notna(start) else 0.0,
                                        key=f"v_{r.reconciliation_id}", format="%.0f")
        reason = st.text_input("Reason (what you checked)", key=f"r_{r.reconciliation_id}")
        if st.button("Save decision", key=f"s_{r.reconciliation_id}", disabled=decision is None):
            try:
                with local_db(write=True) as con:
                    con.execute("BEGIN")
                    con.execute("INSERT INTO human_reviews VALUES (?, ?, ?, ?, ?, current_timestamp)",
                                [r.reconciliation_id, decision, corrected, reason, reviewer])
                    con.execute("UPDATE reconciliation_results SET review_status = ? WHERE reconciliation_id = ?",
                                [{"approve": "approved", "reject": "rejected", "edit": "corrected"}[decision],
                                 r.reconciliation_id])
                    con.execute("COMMIT")
            except DataUnavailable as e:
                st.warning(str(e))
            else:
                refresh()  # other pages pick the decision up on their next load (the lake after the next publish)
                st.success("Saved")
