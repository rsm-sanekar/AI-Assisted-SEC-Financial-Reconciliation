"""The app read from the lake through Athena: every read page renders from a fake Athena that answers only from
the published tables, each query names its Glue database, and run-partitioned tables are read for the latest
runs only. Also the Athena reader on its own: paging, types, parameters."""
import shutil
import threading
import tempfile
from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import src.review.source as source
from src.config import GLUE_DATABASES
from src.lake.datasets import load_datasets

APP = Path(__file__).resolve().parents[1] / "src" / "review"


def _athena_type(t: str) -> str:
    t = t.upper()
    if "INT" in t:
        return "bigint"
    if t.startswith(("DOUBLE", "FLOAT", "DECIMAL", "REAL")):
        return "double"
    if t == "BOOLEAN":
        return "boolean"
    if t == "DATE":
        return "date"
    if t.startswith("TIMESTAMP"):
        return "timestamp"
    return "varchar"


def _text(v):
    if v is None:
        return {}
    if isinstance(v, bool):
        return {"VarCharValue": "true" if v else "false"}
    if isinstance(v, datetime):
        return {"VarCharValue": v.strftime("%Y-%m-%d %H:%M:%S.%f")}
    if isinstance(v, date):
        return {"VarCharValue": v.isoformat()}
    return {"VarCharValue": str(v)}


class FakeAthena:
    """Each Glue database is a DuckDB schema holding the published datasets; results come back as Athena does:
    strings, a header row on the first page, column types in the metadata, pages of MaxResults rows."""

    def __init__(self, src_con):
        self.db = duckdb.connect()
        self.db.execute("SET TimeZone = 'UTC'")
        for schema in GLUE_DATABASES.values():
            self.db.execute(f"CREATE SCHEMA {schema}")
        tmp = Path(tempfile.mkdtemp())
        try:
            for d in load_datasets():
                part = tmp / f"{d.name}.parquet"
                src_con.execute(f"COPY ({d.sql}) TO '{part}' (FORMAT parquet)")
                self.db.execute(f"CREATE TABLE {GLUE_DATABASES[d.layer]}.{d.name} AS SELECT * FROM '{part}'")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.queries, self.results, self.lock = [], {}, threading.Lock()

    def start_query_execution(self, QueryString, WorkGroup, QueryExecutionContext, ExecutionParameters=()):
        sql = QueryString
        for p in ExecutionParameters:
            sql = sql.replace("?", p, 1)
        cur = self.db.cursor()
        cur.execute(sql)
        cols = [(c[0], _athena_type(str(c[1]))) for c in cur.description]
        with self.lock:  # the app runs a page's queries in parallel
            self.queries.append(QueryString)
            qid = str(len(self.queries))
            self.results[qid] = (cols, cur.fetchall())
        return {"QueryExecutionId": qid}

    def get_query_execution(self, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId, MaxResults, NextToken=None):
        cols, rows = self.results[QueryExecutionId]
        start = int(NextToken or 0)
        page = [{"Data": [_text(v) for v in r]} for r in rows[start:start + MaxResults]]
        if start == 0:
            page = [{"Data": [{"VarCharValue": n} for n, _ in cols]}] + page
        out = {"ResultSet": {"Rows": page,
                             "ResultSetMetadata": {"ColumnInfo": [{"Name": n, "Type": t} for n, t in cols]}}}
        if start + MaxResults < len(rows):
            out["NextToken"] = str(start + MaxResults)
        return out


@pytest.fixture
def lake_app(pipeline_con, tmp_path, monkeypatch):
    from src.monitoring.analytics import refresh_analytics
    refresh_analytics(pipeline_con)
    fake = FakeAthena(pipeline_con)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "missing.duckdb"))  # the read pages must not need the local file
    monkeypatch.setenv("APP_DATA_SOURCE", "lake")
    monkeypatch.setattr(source, "_athena_client", lambda: fake)
    st.cache_resource.clear()
    st.cache_data.clear()
    yield fake
    st.cache_resource.clear()
    st.cache_data.clear()


def _run(path: Path) -> AppTest:
    at = AppTest.from_file(str(path), default_timeout=60)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    assert not at.warning, [w.value for w in at.warning]
    return at


@pytest.mark.parametrize("page", ["overview", "company", "checks", "ontology", "peer_comparison", "pipeline_health"])
def test_read_pages_render_from_the_lake(lake_app, page):
    _run(APP / "views" / f"{page}.py")
    assert lake_app.queries, "the page read nothing through Athena"
    for q in lake_app.queries:
        assert any(f"{db}." in q for db in GLUE_DATABASES.values()), q


def test_overview_numbers_match_the_local_pipeline(lake_app):
    at = _run(APP / "views" / "overview.py")
    assert at.metric[3].value == "60.0%"  # 3 of 5


def test_latest_runs_only_for_run_partitioned_tables(lake_app):
    _run(APP / "views" / "checks.py")
    q = next(q for q in lake_app.queries if "validation_results" in q.split("WHERE")[0])
    assert "run_id IN (SELECT DISTINCT run_id FROM fin_recon_gold.current_reconciliation_results)" in q


def test_data_explorer_filters_in_athena(lake_app):
    at = _run(APP / "views" / "data_explorer.py")
    assert at.selectbox[1].value == "current_reconciliation_results"
    at.multiselect[0].select("ACME").run()
    at.text_input[0].input("revenue").run()
    assert not at.exception
    q = lake_app.queries[-1]
    assert "ticker IN (?)" in q and "LIKE ?" in q and "LIMIT 1000" in q  # filtered and limited by Athena
    assert any("rows match" in c.value for c in at.caption)
    assert all(t != "ask_log" for t in at.selectbox[1].options)  # not published, so not offered


def test_athena_unreachable_is_explained(pipeline_con, monkeypatch):
    def broken():
        raise source.DataUnavailable("No AWS access for Athena (expired token).")
    monkeypatch.setenv("APP_DATA_SOURCE", "lake")
    monkeypatch.setattr(source, "_athena_client", broken)
    st.cache_resource.clear()
    at = AppTest.from_file(str(APP / "views" / "overview.py"), default_timeout=60)
    at.run()
    assert not at.exception
    assert "No AWS access" in at.warning[0].value


def test_athena_reader_pages_types_and_parameters():
    fake = FakeAthena.__new__(FakeAthena)
    fake.db = duckdb.connect()
    fake.db.execute("CREATE TABLE t AS SELECT range AS n, range * 1.5 AS x, range % 2 = 0 AS even, "
                    "DATE '2025-01-01' + range::INTEGER AS d, 'it''s' AS s FROM range(2500)")
    fake.queries, fake.results, fake.lock = [], {}, threading.Lock()
    df = source.AthenaReader(fake, poll_seconds=0).query("SELECT * FROM t WHERE s = ? ORDER BY n", ["it's"])
    assert len(df) == 2500  # three pages
    assert str(df.n.dtype) == "Int64" and df.x.iloc[3] == 4.5
    assert bool(df.even.iloc[0]) is True and bool(df.even.iloc[1]) is False
    assert df.d.iloc[1] == date(2025, 1, 2)
    assert "'it''s'" not in fake.queries[0]  # parameters travel separately, quoted by the reader


def test_athena_reader_backs_off_when_throttled():
    class Busy(Exception):
        pass

    class Client:
        calls = 0

        def start_query_execution(self, **kw):
            Client.calls += 1
            if Client.calls < 3:
                raise Busy("TooManyRequestsException: Rate exceeded")
            return {"QueryExecutionId": "q"}

        def get_query_execution(self, QueryExecutionId):
            return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

        def get_query_results(self, **kw):
            return {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": "n"}]}, {"Data": [{"VarCharValue": "7"}]}],
                                  "ResultSetMetadata": {"ColumnInfo": [{"Name": "n", "Type": "bigint"}]}}}

    import time as _t
    sleep, _t.sleep = _t.sleep, lambda s: None
    try:
        df = source.AthenaReader(Client(), poll_seconds=0).query("SELECT 7 AS n")
    finally:
        _t.sleep = sleep
    assert Client.calls == 3 and df.n.iloc[0] == 7
