"""Data explorer: any table in the database, filtered and downloadable."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from src.review.common import intro
from src.review.source import DataUnavailable, describe, lake_query, local_db, mode, published, redact_frame

st.title("Data explorer")
intro("Every table the pipeline writes, in one place. Pick a table, filter it, and download it as CSV.")
LAKE = mode() == "lake"
st.caption(describe() + (" Filters run in Athena, so only the matching rows come back." if LAKE else ""))

TABLES = {
    "Results": {
        "current_reconciliation_results": "Latest comparison of each extracted figure with XBRL, with review flags",
        "current_extracted_facts": "Latest figure the model extracted per filing and metric, with its quote",
        "identity_checks": "Accounting identities and cross-statement tie-outs, per run and filing",
        "validation_results": "Sign, period, year-over-year and restated-comparative checks per figure",
        "investigations": "The investigation agent's finding for each flagged row",
        "human_reviews": "Reviewer decisions",
        "peer_metrics": "Latest 10-K per company: margins, growth, free cash flow",
    },
    "Ontology and semantic layer": {
        "semantic_facts": "One row per company, metric and period, restatements applied",
        "company_concept_mappings": "Which concept and printed line each company uses per metric",
        "ref_metrics": "Metric definitions",
        "ref_relationships": "How the statements tie together",
    },
    "Source data (SEC)": {
        "companies": "Companies: ticker, name, CIK, industry",
        "filings": "Every ingested filing, with a link to SEC.gov",
        "xbrl_facts": "The company's own XBRL value per filing and metric",
        "inline_facts": "Every number tagged in each filing, with the printed line it sits on",
        "xbrl_fact_history": "Every version of each tracked XBRL value (restatement history)",
        "restatements": "Values a later filing changed",
        "data_issues": "Exceptions for a person (restatements, possible successor companies)",
        "earnings_releases": "Each filing's earnings press release (8-K, Item 2.02), the second source",
        "release_facts": "The figures as the earnings release shows them, with quotes",
    },
    "Operations": {
        "run_metrics": "One row per pipeline run: steps, duration, cost, quality",
        "pipeline_runs": "Step-level run log",
        "llm_calls": "Every model call: purpose, tokens, latency",
        "quality_results": "Quality checks per run and engine (DuckDB, Athena)",
        "alerts": "Alerts raised and sent",
        "lake_publish_state": "What was last published to the S3 lake",
        "ask_log": "Questions asked in the Ask page",
        "ask_eval_results": "Scored Ask test questions",
    },
}

@st.cache_data(ttl=300, show_spinner="Querying Athena...")
def _lake(sql: str, params: tuple) -> pd.DataFrame:
    return lake_query(sql, list(params))


def run(sql: str, params: list | None = None) -> pd.DataFrame:
    """The same SQL on either engine: plain table names, ? parameters, no engine-specific functions."""
    try:
        if LAKE:
            return _lake(sql, tuple(params or ()))
        with local_db() as con:
            return con.execute(sql, params or []).df()
    except DataUnavailable as e:
        st.warning(str(e))
        st.stop()


if LAKE:  # tables that stay with the pipeline aren't in the lake
    lake_tables = published()
    local_only = sorted(t for g in TABLES.values() for t in g if t not in lake_tables)
    TABLES = {g: {t: d for t, d in ts.items() if t in lake_tables} for g, ts in TABLES.items()}
    TABLES = {g: ts for g, ts in TABLES.items() if ts}

c1, c2 = st.columns([1, 2])
group = c1.selectbox("Area", list(TABLES))
table = c2.selectbox("Table", list(TABLES[group]), format_func=lambda t: f"{t}: {TABLES[group][t]}")
shape = run(f"SELECT * FROM {table} LIMIT 0")
cols = list(shape.columns)
text_cols = [c for c in cols if shape[c].dtype == object][:12]

f1, f2, f3 = st.columns([1, 2, 1])
where, params = [], []
if "ticker" in cols:
    tickers = run(f"SELECT DISTINCT ticker FROM {table} WHERE ticker IS NOT NULL ORDER BY 1").ticker.tolist()
    chosen = f1.multiselect("Company", tickers)
    if chosen:
        where.append(f"ticker IN ({', '.join('?' * len(chosen))})")
        params += chosen
text = f2.text_input("Contains text", placeholder="e.g. Revenues, 10-K, mismatch")
if text and text_cols:
    where.append("(" + " OR ".join(f'lower(CAST("{c}" AS VARCHAR)) LIKE ?' for c in text_cols) + ")")
    params += [f"%{text.lower()}%"] * len(text_cols)
limit = f3.selectbox("Rows", [100, 1000, 10000], index=1)

sql_where = (" WHERE " + " AND ".join(where)) if where else ""
total = int(run(f"SELECT count(*) AS n FROM {table}{sql_where}", params).n.iloc[0])
df = redact_frame(run(f"SELECT * FROM {table}{sql_where} LIMIT {int(limit)}", params))
st.caption(f"{total:,} rows match; showing {len(df):,}. {len(cols)} columns.")
st.dataframe(df, hide_index=True, use_container_width=True, column_config={
    c: st.column_config.NumberColumn(c, width="medium") for c in df.select_dtypes("number").columns})
st.download_button("Download CSV", df.to_csv(index=False).encode(), file_name=f"{table}.csv", mime="text/csv")
if LAKE and local_only:
    st.caption("Only in the pipeline's database (not published): " + ", ".join(local_only) + ". Set "
               "APP_DATA_SOURCE=local to browse them.")

with st.expander("Query the same data elsewhere"):
    st.markdown(f"""
**DuckDB** (all tables, on this machine): `duckdb data/finrecon.duckdb` then
```sql
SELECT * FROM {table} LIMIT 20;
```
**Athena** (published tables, after `python -m src.cli publish`): silver and gold tables are in the Glue databases
`fin_recon_silver` and `fin_recon_gold`, queried in the `fin-recon` workgroup, for example:
```sql
SELECT ticker, metric, period_end, value FROM fin_recon_gold.semantic_facts WHERE ticker = 'AAPL' ORDER BY period_end;
```
""")
