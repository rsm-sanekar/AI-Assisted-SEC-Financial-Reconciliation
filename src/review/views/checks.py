"""Checks: every rule the extracted figures are tested against, in plain words, and what failed."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from src.review.source import CURRENT_RUNS, page_data
from src.review.common import with_categories, CHECK_CATEGORIES, CHECK_STATUS, intro, metric_name, usd

st.title("Checks")
intro("Beyond matching XBRL, every figure is tested the way a financial data team would test it before "
      "publishing. Here is what each kind of check means, how the latest results did, and what failed.")
con = page_data({"filings": None, "current_reconciliation_results": None,
                 "identity_checks": CURRENT_RUNS, "validation_results": CURRENT_RUNS})

st.markdown("""
**Matching XBRL** happens first: a figure must equal the company's XBRL value to the precision the company printed it
(a number in millions must agree to the million). A percentage would let a \\$2 billion error pass on \\$400 billion
of revenue. Any difference beyond rounding is a different number and goes to review; how serious it is depends on
the company's size (materiality).
""")
st.dataframe(pd.DataFrame([{"Kind of check": t, "What it tests": d} for t, d in CHECK_CATEGORIES.values()]),
             hide_index=True, use_container_width=True)

latest = """WITH runs AS (SELECT accession, any_value(run_id) AS run_id FROM current_reconciliation_results GROUP BY 1)"""
rel = con.execute(latest + """
    SELECT i.category, i.rule AS check_name, NULL AS metric, f.ticker, f.form_type, f.period_end, i.severity, i.status,
           i.difference, i.explanation
    FROM identity_checks i JOIN runs USING (accession, run_id) JOIN filings f USING (accession)""").df()
val = con.execute(latest + """
    SELECT v.category, v.check_name, v.metric, f.ticker, f.form_type, f.period_end, v.severity, v.status,
           v.difference, v.explanation
    FROM validation_results v JOIN runs USING (accession, run_id) JOIN filings f USING (accession)""").df()
allc = with_categories(pd.concat([rel, val], ignore_index=True), "check_name")
if allc.empty:
    st.info("No checks recorded yet. They run with `python -m src.cli reconcile`.")
    st.stop()

st.subheader("Latest results")
counts = (allc.assign(kind=allc.category.map(lambda c: CHECK_CATEGORIES.get(c, (c,))[0]),
                      result=allc.status.map(CHECK_STATUS))
          .pivot_table(index="kind", columns="result", values="check_name", aggfunc="count", fill_value=0)
          .rename_axis(index="Kind of check", columns=None))
st.dataframe(counts, use_container_width=True)
st.caption("Not checkable usually means the company doesn't present that line (a bank has no gross profit) or an "
           "earlier filing isn't in the data yet; nothing is assumed.")

st.subheader("Failures and flags")
f1, f2 = st.columns(2)
kinds = f1.multiselect("Kind", sorted(allc.category.unique()), format_func=lambda c: CHECK_CATEGORIES.get(c, (c,))[0])
cos = f2.multiselect("Company", sorted(allc.ticker.dropna().astype(str).unique()))
bad = allc[allc.status.isin(["fail", "flag"])]
if kinds:
    bad = bad[bad.category.isin(kinds)]
if cos:
    bad = bad[bad.ticker.isin(cos)]
if bad.empty:
    st.success("Nothing failed or flagged in the current selection.")
else:
    st.dataframe(pd.DataFrame({
        "Result": bad.status.map(CHECK_STATUS), "Company": bad.ticker, "Filing": bad.form_type + " " +
        bad.period_end.astype(str), "Kind": bad.category.map(lambda c: CHECK_CATEGORIES.get(c, (c,))[0]),
        "Check": bad.check_name.str.replace("_", " "), "Figure": bad.metric.map(metric_name),
        "Off by": bad.difference.map(usd), "Detail": bad.explanation.fillna(""),
        "Severity": bad.severity}).sort_values(["Result", "Company"]), hide_index=True, use_container_width=True)
st.caption("Rules and thresholds live in reference_data/ontology.yaml; see the Ontology page.")
