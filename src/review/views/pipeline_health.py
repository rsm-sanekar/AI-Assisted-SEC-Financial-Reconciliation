"""Pipeline health: is the data fresh, did the last runs work, what did they cost, and what needs attention."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import altair as alt
import duckdb
import streamlit as st

from src.review.common import intro, readable, usd
from src.review.source import local_db, mode, page_data, redact, redact_frame, DataUnavailable

st.title("Pipeline health")
intro("Is the data fresh, did the last runs work, what did they cost, and what needs attention. Each run is one "
      "pass of the pipeline: ingest, extract, check, investigate, publish.")
con = page_data(["run_metrics", "pipeline_runs", "quality_results", "alerts", "data_issues"])

runs = con.execute("SELECT * FROM run_metrics ORDER BY started_at DESC").df()
if runs.empty:
    st.info("No run metrics yet. They're built by `python -m src.cli monitor`, which `all` runs at the end.")
    st.stop()

now = datetime.now(timezone.utc).replace(tzinfo=None)


def hours_since(step: str):
    t = con.execute("SELECT max(finished_at) FROM pipeline_runs WHERE step = ? AND status = 'success'", [step]).fetchone()[0]
    return None if t is None else (now - t).total_seconds() / 3600


latest = runs.iloc[0]
ingest_h, publish_h = hours_since("ingest"), hours_since("publish")
issues = con.execute("SELECT count(*) FROM data_issues WHERE status = 'open'").fetchone()[0]
alerts_7d = con.execute("SELECT count(*) FROM alerts WHERE first_seen_at >= now() - INTERVAL 7 DAY").fetchone()[0]

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Latest run", "failed" if latest.steps_failed else "ok", help=f"{latest.run_id}: {latest.steps}")
c2.metric("Last successful ingest", "never" if ingest_h is None else f"{ingest_h:.0f} h ago")
if mode() == "lake":  # the lake holds the run log up to the publish before this one; its newest run is the data's age
    newest = con.execute("SELECT max(finished_at) FROM pipeline_runs").fetchone()[0]
    age = None if newest is None else (now - newest).total_seconds() / 3600
    c3.metric("Lake data as of", "unknown" if age is None else f"{age:.0f} h ago",
              help="The newest pipeline step in the lake. publish at the end of each run brings it up to date.")
else:
    c3.metric("Last publish to the lake", "never" if publish_h is None else f"{publish_h:.0f} h ago")
c4.metric("Open data issues", issues)
c5.metric("Alerts, last 7 days", alerts_7d)

st.subheader("Runs")
show = runs[["run_id", "started_at", "duration_seconds", "steps_failed", "steps_skipped", "filings_extracted",
             "rows_extracted", "rows_flagged", "llm_calls", "cost_usd", "quality_errors", "quality_warnings",
             "lake_partitions_written"]].copy()
show["status"] = ["failed" if f else "ok" for f in show.steps_failed]
st.dataframe(show, hide_index=True, use_container_width=True, column_config={
    "duration_seconds": st.column_config.NumberColumn("duration (s)", format="%.0f"),
    "cost_usd": st.column_config.NumberColumn("model cost", format="$%.3f"),
})

priced = runs[runs.llm_calls > 0].dropna(subset=["cost_usd"]).sort_values("started_at")
if not priced.empty:
    st.subheader("Model cost per run")
    st.altair_chart(alt.Chart(priced).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, size=18).encode(
        x=alt.X("run_id:N", sort=None, title="run"),
        y=alt.Y("cost_usd:Q", title="model cost (USD)"),
        tooltip=["run_id", alt.Tooltip("cost_usd:Q", format="$.3f"), "llm_calls", "filings_extracted"],
    ).properties(height=220), use_container_width=True)

run = st.selectbox("Run details", runs.run_id.tolist())
steps = con.execute("""SELECT step, status, date_diff('millisecond', started_at, finished_at) / 1000.0 AS seconds, detail
                       FROM pipeline_runs WHERE split_part(run_id, ':', 1) = ? ORDER BY started_at""", [run]).df()
a, b = st.columns(2)
with a:
    st.markdown("**Steps**")
    st.altair_chart(alt.Chart(steps).mark_bar(cornerRadiusEnd=4, size=14).encode(
        y=alt.Y("step:N", sort=None, title=None), x=alt.X("seconds:Q", title="seconds"),
        tooltip=["step", "status", alt.Tooltip("seconds:Q", format=".1f")],
    ).properties(height=max(120, 28 * len(steps))), use_container_width=True)
    failed = steps[steps.status == "failed"]
    for _, r in failed.iterrows():
        try:
            err = json.loads(r.detail or "{}").get("error") or r.detail
        except ValueError:
            err = r.detail
        st.error(redact(f"{r.step} failed: {err}"))
with b:
    st.markdown("**Quality checks** (failing rows per engine)")
    q = con.execute("""SELECT check_name, severity, engine, failing_rows FROM quality_results WHERE run_id = ?""",
                    [run]).df()
    if q.empty:
        st.caption("No quality results stored for this run.")
    else:
        wide = q.pivot_table(index=["check_name", "severity"], columns="engine", values="failing_rows").reset_index()
        if {"duckdb", "athena"} <= set(wide.columns):
            wide["engines agree"] = wide["duckdb"] == wide["athena"]
        st.dataframe(readable(wide), hide_index=True, use_container_width=True)

st.subheader("Alerts")
al = con.execute("""SELECT first_seen_at, severity, title, detail, channel, sent_at FROM alerts
                    ORDER BY first_seen_at DESC LIMIT 50""").df()
if al.empty:
    st.caption("No alerts yet.")
else:
    st.dataframe(readable(redact_frame(al)), hide_index=True, use_container_width=True)

st.subheader("Open data issues")
di = con.execute("""SELECT issue_type, ticker, detail, detected_at FROM data_issues WHERE status = 'open'
                    ORDER BY detected_at DESC""").df()
if di.empty:
    st.caption("None.")
else:
    st.dataframe(di.groupby("issue_type").size().rename("open").reset_index(), hide_index=True)
    with st.expander(f"All {len(di)} open issues"):
        st.dataframe(readable(redact_frame(di)), hide_index=True, use_container_width=True)

st.subheader("Lake")
try:  # what was published lives with the pipeline, not in the lake itself
    with local_db() as local:
        lake = local.execute("""SELECT dataset, count(*) AS files, sum(row_count) AS rows, sum(byte_size) AS bytes,
                                       max(published_at) AS last_published
                                FROM lake_publish_state GROUP BY 1 ORDER BY 1""").df()
except (DataUnavailable, duckdb.Error) as e:
    lake = None
    st.caption(f"Publish details come from the pipeline's database, which isn't available here: {e}")
if lake is None:
    pass
elif lake.empty:
    st.caption("Nothing published yet (`python -m src.cli publish`).")
else:
    lake["size"] = [f"{b / 1e6:,.1f} MB" for b in lake.bytes.fillna(0)]
    st.dataframe(lake.drop(columns="bytes"), hide_index=True, use_container_width=True)
total_cost = runs.cost_usd.fillna(0).sum()
st.caption(f"Model cost across all runs: {usd(total_cost)}. Costs use reference_data/model_prices.yaml.")
