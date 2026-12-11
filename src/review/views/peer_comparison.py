"""Peer comparison across every ingested company, from each company's latest 10-K XBRL (no LLM)."""
from __future__ import annotations

import altair as alt
import streamlit as st

from src.review.common import intro, pct, readable, usd
from src.review.source import page_data

st.title("Peer comparison")
intro("How the companies compare on margins, growth and cash flow, from each company's latest 10-K. Values come "
      "from the company's own XBRL (no model involved), with later restatements applied.")
con = page_data(["peer_metrics"])
df = con.execute("SELECT * FROM peer_metrics").df()
if df.empty:
    st.info("No 10-K XBRL data yet. Run `python -m src.cli ingest` first.")
    st.stop()

MEASURES = {
    "Operating margin": "operating_margin", "Net margin": "net_margin", "Free cash flow margin": "fcf_margin",
    "Revenue growth": "revenue_growth", "Cash conversion (operating cash flow / net income)": "cash_conversion",
    "Return on assets": "return_on_assets", "Liabilities / assets": "liabilities_to_assets", "Revenue": "revenue",
    "Free cash flow": "free_cash_flow",
}
MONEY = {"revenue", "free_cash_flow"}

left, right = st.columns([2, 3])
label = left.selectbox("Measure", list(MEASURES))
col = MEASURES[label]
groups = sorted(df.peer_group.unique())
chosen = right.multiselect("Peer groups", groups, default=groups)
view = df[df.peer_group.isin(chosen)].dropna(subset=[col]).sort_values(col, ascending=False)
missing = df[df.peer_group.isin(chosen) & df[col].isna()].ticker.tolist()

if view.empty:
    st.info("No company in these groups reports the inputs for this measure.")
else:
    fmt = "$,.3s" if col in MONEY else (".2f" if col == "cash_conversion" else ".1%")
    view = view.assign(display=[usd(v) if col in MONEY else (f"{v:.2f}x" if col == "cash_conversion" else pct(v))
                                for v in view[col]])
    st.altair_chart(alt.Chart(view).mark_bar(cornerRadiusEnd=4, size=12).encode(
        y=alt.Y("ticker:N", sort="-x", title=None),
        x=alt.X(f"{col}:Q", title=label, axis=alt.Axis(format=fmt)),
        tooltip=["ticker", "name", "peer_group", alt.Tooltip("display:N", title=label),
                 alt.Tooltip("fiscal_year_end:T", title="fiscal year end")],
    ).properties(height=max(160, 18 * len(view)), title=f"{label}, latest 10-K"), use_container_width=True)
if missing:
    st.caption(f"Not shown, inputs not reported in XBRL: {', '.join(sorted(missing))} "
               "(for example, banks report no operating income).")

st.subheader("Peer group medians")
med = (df[df.peer_group.isin(chosen)].groupby("peer_group")
       .agg(companies=("ticker", "count"), revenue_growth=("revenue_growth", "median"),
            operating_margin=("operating_margin", "median"), net_margin=("net_margin", "median"),
            fcf_margin=("fcf_margin", "median"), return_on_assets=("return_on_assets", "median"))
       .reset_index())
for c in ("revenue_growth", "operating_margin", "net_margin", "fcf_margin", "return_on_assets"):
    med[c] = med[c].map(pct)
st.dataframe(readable(med), hide_index=True, use_container_width=True)

st.subheader("All companies")
table = df[df.peer_group.isin(chosen)][["ticker", "name", "peer_group", "fiscal_year_end", "revenue", "revenue_growth",
                                         "operating_margin", "net_margin", "free_cash_flow", "fcf_margin",
                                         "cash_conversion", "return_on_assets", "liabilities_to_assets"]].copy()
for c in ("revenue", "free_cash_flow"):
    table[c] = table[c].map(usd)
for c in ("revenue_growth", "operating_margin", "net_margin", "fcf_margin", "return_on_assets", "liabilities_to_assets"):
    table[c] = table[c].map(pct)
table["cash_conversion"] = table["cash_conversion"].map(lambda v: "" if v != v or v is None else f"{v:.2f}x")
st.dataframe(readable(table.sort_values(["peer_group", "ticker"])), hide_index=True, use_container_width=True)
st.caption("Values are each company's own XBRL in its latest 10-K, as filed; growth compares it with the 10-K before. "
           "Blank means the company doesn't report that line. Peer groups come from SEC industry codes "
           "(reference_data/peer_groups.yaml).")
