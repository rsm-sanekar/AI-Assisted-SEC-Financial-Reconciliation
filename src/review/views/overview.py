"""Overview: what this project does, how the latest results look, and where to go next."""
from __future__ import annotations

import streamlit as st

from src.config import LAKE_URI
from src.evaluation.metrics import call_costs
from src.review.common import usd
from src.review.source import CURRENT_RUNS, describe, page_data, redact

st.title("AI-Assisted SEC Financial Reconciliation")
st.markdown(
    "An LLM reads SEC 10-K and 10-Q filings and pulls out key financial figures, each with the exact line it "
    "came from. Every figure is then checked **without the model**: against the company's own XBRL data, against "
    "the line the company tagged in the filing, and against accounting rules that tie the statements together. "
    "Anything that doesn't fit goes to an investigation agent and then to a person.")
con = page_data({"companies": None, "filings": None, "current_reconciliation_results": None, "llm_calls": None,
                 "identity_checks": CURRENT_RUNS, "validation_results": CURRENT_RUNS})

has_results = con.execute("SELECT count(*) FROM current_reconciliation_results").fetchone()[0] > 0
companies = con.execute("SELECT count(DISTINCT ticker) FROM filings").fetchone()[0]
filings = con.execute("SELECT count(*) FROM filings").fetchone()[0]
if not has_results:
    c1, c2 = st.columns(2)
    c1.metric("Companies ingested", companies)
    c2.metric("Filings ingested", filings)
    st.info("No figures extracted yet. Run `python -m src.cli all`, then come back.")
    st.stop()

k = con.execute("""
    SELECT count(DISTINCT accession),
           count(*) FILTER (WHERE llm_value IS NOT NULL),
           count(*) FILTER (WHERE llm_value IS NOT NULL AND xbrl_value IS NOT NULL),
           count(*) FILTER (WHERE status = 'match'),
           count(*) FILTER (WHERE needs_review AND review_status = 'pending')
    FROM current_reconciliation_results""").fetchone()
calls = con.execute("SELECT purpose, latency_seconds, input_tokens, output_tokens, success, model FROM llm_calls").fetchall()
spend, priced = call_costs(calls)

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Companies", companies, help=f"{filings} filings ingested from SEC EDGAR")
c2.metric("Filings read by the model", k[0])
c3.metric("Figures extracted", f"{k[1]:,}")
c4.metric("Match the company's XBRL", f"{k[3] / k[2]:.1%}" if k[2] else "none",
          help=f"{k[3]:,} of {k[2]:,} figures where both the model and XBRL have a value, compared at the "
               "precision the company printed it.")
c5.metric("Waiting for a person", k[4], help="Flagged rows not yet approved, rejected or corrected.")
st.caption(f"Model spend so far: {usd(spend) if priced else 'not priced'} across {len(calls):,} calls.")

st.subheader("By company")
by_co = con.execute("""
    WITH runs AS (SELECT accession, any_value(run_id) AS run_id FROM current_reconciliation_results GROUP BY 1),
    checks AS (
        SELECT i.accession, count(*) AS failed FROM identity_checks i JOIN runs r USING (accession, run_id)
        WHERE i.status = 'fail' AND i.severity = 'error' GROUP BY 1
        UNION ALL
        SELECT v.accession, count(*) FROM validation_results v JOIN runs r USING (accession, run_id)
        WHERE v.status = 'fail' AND v.severity = 'error' GROUP BY 1)
    SELECT r.ticker, any_value(c.name) AS name, count(DISTINCT r.accession) AS filings,
           count(*) FILTER (WHERE r.status = 'match') AS matched,
           count(*) FILTER (WHERE r.llm_value IS NOT NULL AND r.xbrl_value IS NOT NULL) AS compared,
           count(*) FILTER (WHERE r.needs_review AND r.review_status = 'pending') AS waiting,
           coalesce((SELECT sum(failed) FROM checks k WHERE k.accession IN
                     (SELECT accession FROM current_reconciliation_results x WHERE x.ticker = r.ticker)), 0) AS failed_checks
    FROM current_reconciliation_results r
    LEFT JOIN (SELECT DISTINCT ON (ticker) ticker, name FROM companies ORDER BY ticker, cik DESC) c ON c.ticker = r.ticker
    GROUP BY r.ticker ORDER BY waiting DESC, r.ticker""").df()
by_co["match_rate"] = by_co.matched / by_co.compared.where(by_co.compared > 0)
st.dataframe(
    by_co[["ticker", "name", "filings", "match_rate", "matched", "compared", "waiting", "failed_checks"]],
    hide_index=True, use_container_width=True,
    column_config={
        "ticker": "Ticker", "name": "Company", "filings": "Filings",
        "match_rate": st.column_config.ProgressColumn("Match XBRL", format="percent", min_value=0, max_value=1),
        "matched": "Matched", "compared": "Compared",
        "waiting": st.column_config.NumberColumn("Waiting for review", help="Open in the Review queue page"),
        "failed_checks": st.column_config.NumberColumn("Failed checks", help="Details on the Checks page"),
    })

with st.expander("How to read this app"):
    st.markdown("""
- **Company**: pick a company and a filing to see every figure, where it came from, and every check it went through.
- **Review queue**: rows the checks flagged, with the agent's finding; approve, reject or correct them.
- **Checks**: every rule the figures are tested against, in plain words, and what failed.
- **Peer comparison**: margins, growth and cash flow across all companies, from their own XBRL.
- **Ontology**: what each metric means, how the statements tie together, and which line each company uses.
- **Pipeline health**: runs, timings, cost, alerts, and what's in the data lake.
- **Data explorer**: any table, filtered and downloadable.
- **Ask**: questions in plain English, answered only from the data, with the SQL shown.
""")

with st.expander("Where the data lives"):
    st.markdown(f"""
- **The pipeline's database:** one DuckDB file, `data/finrecon.duckdb`, holds every table while the pipeline works on it
  (row updates, transactions, the agent's many small queries). The review queue and Ask use it directly.
- **The lake:** {('`' + redact(LAKE_URI) + '`') if LAKE_URI else 'not configured (set LAKE_URI)'}: raw filings in `bronze/`,
  tables as Parquet in `silver/` and `gold/`, cataloged in Glue (`fin_recon_silver`, `fin_recon_gold`) and queried with
  Athena. `publish` updates it at the end of every run. The other pages of this app read from it.
- **Definitions and rules:** `reference_data/` (metrics, ontology, peer groups, alert rules).

Right now: {describe()}
""")
