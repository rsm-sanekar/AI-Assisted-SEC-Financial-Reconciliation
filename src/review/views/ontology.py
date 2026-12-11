"""Ontology: what each metric means, how the statements tie together, and which line each company uses."""
from __future__ import annotations

import streamlit as st

from src.reference_data import ontology
from src.review.common import intro, metric_name
from src.review.source import literal, page_data

st.title("Ontology")
intro("The shared vocabulary behind every check and every page: metric definitions, the relationships between "
      "the statements, and what each company calls each line, learned from its own filings.")
con = page_data(["ref_metrics", "ref_relationships", "company_concept_mappings", "companies"])
if not con.execute("SELECT count(*) FROM ref_metrics").fetchone()[0]:
    st.info("The ontology tables are empty. They're built by `python -m src.cli reconcile` (or `ontology`).")
    st.stop()
st.caption(f"Ontology version {ontology().version} (reference_data/ontology.yaml) · metric definitions in "
           "reference_data/metrics.yaml")

tab1, tab2, tab3, tab4 = st.tabs(["Metrics", "How the statements tie together", "Company mappings", "Semantic layer"])

with tab1:
    m = con.execute("""SELECT metric, statement, period_type, definition, excludes, labels, xbrl_concepts,
                              fallback_concepts, non_negative, yoy_band FROM ref_metrics ORDER BY statement, metric""").df()
    m["metric"] = m.metric.map(metric_name)
    m["statement"] = m.statement.str.replace("_", " ")
    st.dataframe(m, hide_index=True, use_container_width=True, height=35 * len(m) + 38, column_config={
        "metric": "Metric", "statement": "Statement", "period_type": "Period", "definition": "Definition",
        "excludes": "Excludes", "labels": "Printed as", "xbrl_concepts": "XBRL concepts",
        "fallback_concepts": "Broader concepts (reviewed)", "non_negative": "Never negative",
        "yoy_band": st.column_config.NumberColumn("Usual yearly change", format="percent")})

with tab2:
    st.markdown("Each rule must hold in every filing. Terms in **[brackets]** are lines the company tags itself; "
                "the rest are figures the model extracted. Tolerances follow the printed rounding.")
    r = con.execute("""SELECT category, rule, lhs, kind, rhs, severity, description, explained_by
                       FROM ref_relationships ORDER BY category, rule""").df()
    r["rule"] = r.rule.str.replace("_", " ")
    r["kind"] = r.kind.map({"equality": "=", "less_or_equal": "≤"})
    r["category"] = r.category.map({"identity": "within a statement", "tie_out": "across statements"})
    st.dataframe(r, hide_index=True, use_container_width=True, height=35 * len(r) + 38, column_config={
        "category": "Scope", "rule": "Rule", "lhs": "Left side", "kind": "", "rhs": "Right side",
        "severity": "If it fails", "description": "Why", "explained_by": "Allowed gap (company-tagged items)"})

with tab3:
    st.markdown(f"Learned from evidence: the model quoted a line, the company tagged that line with this concept, and "
                f"the value matched XBRL. A mapping is **accepted** once it holds in "
                f"{ontology().mapping_policy.min_filings} filings with no competing concept, and then a broader "
                f"concept no longer sends that company's figure to review. A person can accept or reject any mapping "
                f"in reference_data/company_mappings.yaml.")
    cm = con.execute("""SELECT ticker, metric, concept, printed_label, filings_supporting, status, decided_by, note
                        FROM company_concept_mappings ORDER BY ticker, metric, filings_supporting DESC""").df()
    if cm.empty:
        st.caption("No evidence yet: mappings appear after values are tied to the lines they came from.")
    else:
        c1, c2, c3 = st.columns(3)
        c1.metric("Accepted", int((cm.status == "accepted").sum()))
        c2.metric("Candidates", int((cm.status == "candidate").sum()))
        c3.metric("Companies", cm.ticker.nunique())
        who = st.multiselect("Company", sorted(cm.ticker.unique()))
        shown = cm[cm.ticker.isin(who)] if who else cm
        st.dataframe(shown.assign(metric=shown.metric.map(metric_name)), hide_index=True, use_container_width=True,
                     column_config={"printed_label": "Printed as", "filings_supporting": "Filings",
                                    "decided_by": "Decided by"})

with tab4:
    st.markdown("One row per company, figure and period, with one definition everywhere: the value as of today "
                "(a later restatement applied), the value as filed, and the concept behind it. The peer comparison "
                "and Ask read this.")
    tickers = [t for (t,) in con.execute("SELECT DISTINCT ticker FROM companies WHERE ticker IS NOT NULL ORDER BY 1").fetchall()]
    metrics = [m for (m,) in con.execute("SELECT metric FROM ref_metrics ORDER BY metric").fetchall()]
    if not tickers:
        st.caption("Empty until filings are ingested.")
    else:
        c1, c2 = st.columns(2)
        t = c1.selectbox("Company", tickers)
        mm = c2.selectbox("Figure", metrics, format_func=metric_name,
                          index=metrics.index("revenue") if "revenue" in metrics else 0)
        sf = page_data({"semantic_facts": f"ticker = {literal(t)}"}).execute(
            """SELECT ticker, metric, period_end, period_months, form_type, value, as_filed_value, restated, concept,
                      mapping FROM semantic_facts WHERE metric = ? ORDER BY period_end""", [mm]).df()
        st.dataframe(sf, hide_index=True, use_container_width=True)
        st.caption(f"{len(sf):,} periods; {int(sf.restated.sum()) if len(sf) else 0} restated since filing.")
