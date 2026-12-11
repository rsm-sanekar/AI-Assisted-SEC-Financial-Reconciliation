"""Company: every figure for one company and filing, where it came from, and every check it went through."""
from __future__ import annotations

import altair as alt
import pandas as pd
import streamlit as st

from src.review.source import CURRENT_RUNS, literal, page_data
from src.review.common import (with_categories, CHECK_CATEGORIES, CHECK_STATUS, GROUNDING, STATUS, intro, metric_name,
                               reasons_text, usd)

st.title("Company")
intro("Pick a company and a filing: each figure the model extracted, the XBRL value it was checked against, the "
      "line it came from, and the checks it passed or failed.")
con = page_data({"companies": None, "filings": None, "current_reconciliation_results": None,
                 "current_extracted_facts": None, "investigations": None, "peer_metrics": None,
                 "identity_checks": CURRENT_RUNS, "validation_results": CURRENT_RUNS})

tickers = [t for (t,) in con.execute("SELECT DISTINCT ticker FROM current_reconciliation_results ORDER BY 1").fetchall()]
if not tickers:
    st.info("No figures extracted yet. Run `python -m src.cli all` first.")
    st.stop()

left, right = st.columns([1, 2])
ticker = left.selectbox("Company", tickers)
per_co = page_data({t: f"ticker = {literal(ticker)}" for t in
                    ("semantic_facts", "restatements", "release_facts", "earnings_releases")})
info = con.execute("""SELECT name, sic_description FROM companies WHERE ticker = ? ORDER BY sic IS NULL, cik DESC LIMIT 1""",
                   [ticker]).fetchone() or ("", "")
group = con.execute("SELECT peer_group FROM peer_metrics WHERE ticker = ?", [ticker]).fetchone()
filings = con.execute("""
    SELECT DISTINCT r.accession, f.form_type, f.period_end, f.filing_date, f.source_url
    FROM current_reconciliation_results r JOIN filings f ON f.accession = r.accession
    WHERE r.ticker = ? ORDER BY f.period_end DESC""", [ticker]).fetchall()
labels = {f"{form} for the period ended {end:%b %d, %Y} (filed {filed:%b %d, %Y})": acc
          for acc, form, end, filed, _ in filings}
choice = right.selectbox("Filing", list(labels))
acc = labels[choice]
url = next(f[4] for f in filings if f[0] == acc)
release = per_co.execute("""SELECT status, release_date, document_url, exhibit_type, detail FROM earnings_releases
                             WHERE filing_accession = ?""", [acc]).fetchone()
st.markdown(f"**{info[0]}** · {info[1] or 'industry not recorded'}"
            + (f" · peer group: {group[0]}" if group else "") + f" · [open the filing on SEC.gov]({url})"
            + (f" · [earnings release, {release[1]:%b %d, %Y}]({release[2]})" if release and release[0] == "found" else ""))

rows = con.execute("""
    SELECT r.metric, r.llm_value, r.xbrl_value, r.status, r.reason, r.grounding, r.review_reasons, r.review_status,
           r.needs_review, r.restated_later, r.current_xbrl_value, r.run_id, e.source_text, e.confidence,
           i.cause, i.explanation, i.method, i.citations_verified
    FROM current_reconciliation_results r
    LEFT JOIN current_extracted_facts e ON e.accession = r.accession AND e.metric = r.metric
    LEFT JOIN investigations i ON i.reconciliation_id = r.reconciliation_id
    WHERE r.accession = ? ORDER BY r.metric""", [acc]).df()
run_id = rows.run_id.iloc[0]

matched = int((rows.status == "match").sum())
compared = int((rows.llm_value.notna() & rows.xbrl_value.notna()).sum())
waiting = int((rows.needs_review & (rows.review_status == "pending")).sum())
c1, c2, c3 = st.columns(3)
c1.metric("Figures extracted", int(rows.llm_value.notna().sum()))
c2.metric("Match the company's XBRL", f"{matched} of {compared}")
c3.metric("Waiting for a person", waiting)

st.subheader("Figures in this filing")
table = pd.DataFrame({
    "Figure": rows.metric.map(metric_name),
    "Model's value": rows.llm_value.map(usd),
    "XBRL value": rows.xbrl_value.map(usd),
    "Earnings release": rows.metric.map(dict(per_co.execute(
        "SELECT metric, value FROM release_facts WHERE filing_accession = ? AND NOT not_found", [acc]).fetchall())).map(usd),
    "Result": rows.status.map(STATUS),
    "Where it came from": rows.grounding.map(lambda g: GROUNDING.get(g, "") if isinstance(g, str) else ""),
    "Why it needs a look": rows.review_reasons.map(reasons_text),
    "Line quoted by the model": rows.source_text.fillna(""),
})
st.dataframe(table, hide_index=True, use_container_width=True)
if release is None:
    st.caption("Earnings release: not looked up yet (the `releases` step does it).")
elif release[0] != "found":
    st.caption(f"Earnings release: none found ({release[4]}).")
else:
    st.caption("Earnings release: the company's own press release for this period, a separate document published "
               "before the filing, read with the same definitions. Differences are under Checks on this filing.")
restated = rows[rows.restated_later == True]  # noqa: E712
for _, r in restated.iterrows():
    st.caption(f"{metric_name(r.metric)}: checked against the value as filed; a later filing changed it to "
               f"{usd(r.current_xbrl_value)}.")
found = rows[rows.cause.notna()]
if not found.empty:
    with st.expander(f"Investigation agent findings ({len(found)})"):
        for _, r in found.iterrows():
            how = "from the data" if r.get("method") == "rules" else "agent"
            unverified = " (citations not verified)" if r.get("citations_verified") is False else ""
            st.markdown(f"**{metric_name(r.metric)}** ({how}{unverified}): {r.cause.replace('_', ' ')}. {r.explanation}")

st.subheader("Checks on this filing")
rel = con.execute("""SELECT category, rule AS name, severity, status, lhs_value, rhs_value, difference, explanation
                     FROM identity_checks WHERE run_id = ? AND accession = ?""", [run_id, acc]).df()
val = con.execute("""SELECT category, check_name AS name, metric, severity, status, value, expected, explanation
                     FROM validation_results WHERE run_id = ? AND accession = ?""", [run_id, acc]).df()
allc = with_categories(pd.concat([rel.assign(metric=None), val], ignore_index=True), "name")
if allc.empty:
    st.caption("No checks recorded for this filing.")
else:
    summary = allc.groupby("category").status.value_counts().unstack(fill_value=0)
    cols = st.columns(max(1, len(summary)))
    for col, (cat, counts) in zip(cols, summary.iterrows()):
        title = CHECK_CATEGORIES.get(cat, (cat, ""))[0]
        passed = int(counts.get("pass", 0) + counts.get("pass_explained", 0))
        checked = passed + int(counts.get("fail", 0) + counts.get("flag", 0))
        col.metric(title, f"{passed} of {checked} passed" if checked else "not checkable",
                   help=f"{int(counts.get('not_checkable', 0))} could not be checked (line not presented or not tagged)")
    shown = allc.assign(
        Check=allc.name.str.replace("_", " "), Category=allc.category.map(lambda c: CHECK_CATEGORIES.get(c, (c,))[0]),
        Figure=allc.metric.map(metric_name), Result=allc.status.map(CHECK_STATUS),
        Detail=allc.explanation.fillna(""))
    order = {"fail": 0, "flag": 1, "pass_explained": 2, "pass": 3, "not_checkable": 4}
    shown = shown.assign(_o=allc.status.map(order)).sort_values(["_o", "Category"])
    st.dataframe(shown[["Result", "Category", "Check", "Figure", "Detail"]], hide_index=True, use_container_width=True)

st.subheader("Over time")
con = per_co
series = con.execute("""SELECT metric, period_end, period_months, value, as_filed_value, restated, form_type
                        FROM semantic_facts WHERE ticker = ? ORDER BY period_end""", [ticker]).df()
if series.empty:
    st.caption("No series yet.")
else:
    m = st.selectbox("Figure", sorted(series.metric.unique()), format_func=metric_name,
                     index=sorted(series.metric.unique()).index("revenue") if "revenue" in set(series.metric) else 0)
    s = series[series.metric == m]
    annual = s[s.period_months.isna() | s.period_months.between(11, 13)]
    if not annual.empty:
        annual = annual.assign(label=annual.value.map(usd))
        st.altair_chart(alt.Chart(annual).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, size=28).encode(
            x=alt.X("period_end:T", title="fiscal year end" if annual.period_months.notna().any() else "date"),
            y=alt.Y("value:Q", title=f"{metric_name(m)} (USD)", axis=alt.Axis(format="$,.3s")),
            tooltip=[alt.Tooltip("period_end:T", title="period end"), alt.Tooltip("label:N", title="value"),
                     "form_type", "restated"],
        ).properties(height=220, title=f"{metric_name(m)}, annual and year-end values"), use_container_width=True)
    st.dataframe(s.assign(value=s.value.map(usd), as_filed_value=s.as_filed_value.map(usd))
                 [["period_end", "period_months", "form_type", "value", "as_filed_value", "restated"]],
                 hide_index=True, use_container_width=True,
                 column_config={"period_months": "months", "as_filed_value": "as filed", "value": "value today"})

with st.expander("Restatements for this company"):
    rs = con.execute("""SELECT concept, period_end, previous_value, value, change_pct, first_accession, valid_from
                        FROM restatements WHERE ticker = ? ORDER BY valid_from DESC LIMIT 200""", [ticker]).df()
    if rs.empty:
        st.caption("None found in the company's XBRL history.")
    else:
        st.caption(f"{len(rs)} values a later filing changed (latest first).")
        st.dataframe(rs.assign(previous_value=rs.previous_value.map(usd), value=rs.value.map(usd)),
                     hide_index=True, use_container_width=True)
