"""Where the app reads its data: the S3 lake through Athena, or the local DuckDB file.

The pipeline owns the DuckDB file: it needs row updates, transactions and millisecond queries. Everyone else reads
the published lake. So the app's read pages load the tables they need through Athena (in parallel, partitions
pruned where a page only needs the latest runs) into a small in-memory DuckDB that the page then queries, cached
for a few minutes. Nothing in the app holds the pipeline's file open, so the CLI can run while the app is up.

    lake    Glue + Athena over s3://<bucket> (the default when LAKE_URI is an s3:// lake)
    local   a read-only copy of the needed tables from data/finrecon.duckdb, taken in milliseconds (offline use,
            tests, or a machine without AWS access)

APP_DATA_SOURCE=lake|local overrides the default. The review queue and Ask always use the local file: a reviewer's
decision must show up at once, and the Ask agent makes many small queries that need DuckDB's speed. They open it
only for the moment they read or write.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

from src.config import ATHENA_WORKGROUP, DB_PATH, GLUE_DATABASES, LAKE_URI
from src.lake.athena import athena_sql, table_databases

# run-partitioned tables: a page needs only the runs behind the latest results, so Athena reads those partitions
CURRENT_RUNS = "run_id IN (SELECT DISTINCT run_id FROM current_reconciliation_results)"
LAKE_TTL, LOCAL_TTL = 300, 15


_ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")


def redact(value):
    """Hide the AWS account ID in anything the app shows: bucket names (fin-recon-lake-<account>-us-east-2),
    ARNs and AWS error messages. Only text that looks like an S3 location or an ARN is touched."""
    if isinstance(value, str) and ("s3://" in value or "arn:aws" in value or "fin-recon-" in value):
        return _ACCOUNT.sub("…", value)
    return value


def redact_frame(df: pd.DataFrame) -> pd.DataFrame:
    """redact() over every text column."""
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == object:
            out[c] = out[c].map(redact)
    return out


class DataUnavailable(RuntimeError):
    """The data source can't be read right now (pipeline writing, no AWS access, ...); the message says why."""

    def __init__(self, message: str):
        super().__init__(redact(message))


def mode() -> str:
    m = (os.getenv("APP_DATA_SOURCE") or "").strip().lower()
    if m in ("lake", "local"):
        return m
    uri = os.getenv("LAKE_URI", LAKE_URI).strip()
    return "lake" if uri.startswith("s3://") else "local"


def db_path() -> str:
    return os.getenv("DB_PATH") or str(DB_PATH)


def published() -> dict[str, str]:
    """Table name -> Glue database, for every table in the lake."""
    return table_databases(GLUE_DATABASES)


def describe() -> str:
    if mode() == "lake":
        return (f"Reading the S3 lake through Athena (workgroup {ATHENA_WORKGROUP}, databases "
                f"{GLUE_DATABASES['silver']} and {GLUE_DATABASES['gold']}), as of the last publish.")
    return f"Reading the local pipeline database ({db_path()})."


# ---------------------------------------------------------------- Athena

_INT = ("tinyint", "smallint", "integer", "int", "bigint")
_FLOAT = ("double", "float", "real", "decimal")


def literal(v) -> str:
    """Athena execution parameters are spliced in as SQL literals."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def _typed(values: list, athena_type: str) -> pd.Series:
    t = athena_type.lower().split("(")[0].strip()
    s = pd.Series(values, dtype="object")
    if t in _INT:
        return pd.to_numeric(s).astype("Int64")
    if t in _FLOAT:
        return pd.to_numeric(s).astype("float64")
    if t == "boolean":
        return s.map({"true": True, "false": False}).astype("boolean")
    if t == "date":
        return s.map(lambda x: None if x is None else date.fromisoformat(x[:10]))
    if t.startswith("timestamp"):
        return pd.to_datetime(s, errors="coerce")
    return s


class AthenaReader:
    """One query at a time: start, wait, page through the result, return a typed DataFrame."""

    def __init__(self, client, workgroup: str = ATHENA_WORKGROUP, poll_seconds: float = 0.3,
                 timeout_seconds: float = 120):
        self.client, self.workgroup = client, workgroup
        self.poll, self.timeout = poll_seconds, timeout_seconds

    def query(self, sql: str, params: list | None = None) -> pd.DataFrame:
        kw = {"QueryString": sql, "WorkGroup": self.workgroup,
              "QueryExecutionContext": {"Database": GLUE_DATABASES["gold"]}}
        if params:
            kw["ExecutionParameters"] = [literal(p) for p in params]
        for attempt in range(4):  # new accounts allow few concurrent queries; back off when Athena says so
            try:
                qid = self.client.start_query_execution(**kw)["QueryExecutionId"]
                break
            except Exception as e:
                if attempt == 3 or not any(w in type(e).__name__ + str(e) for w in ("TooManyRequests", "Throttl")):
                    raise
                time.sleep(0.5 * 2 ** attempt)
        deadline = time.monotonic() + self.timeout
        while True:
            status = self.client.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
            if status["State"] == "SUCCEEDED":
                break
            if status["State"] in ("FAILED", "CANCELLED"):
                raise DataUnavailable(f"Athena query {status['State'].lower()}: {status.get('StateChangeReason', '')}")
            if time.monotonic() > deadline:
                self.client.stop_query_execution(QueryExecutionId=qid)
                raise DataUnavailable(f"Athena query took longer than {self.timeout} s")
            time.sleep(self.poll)
        columns, rows, token, first = None, [], None, True
        while True:
            kw = {"QueryExecutionId": qid, "MaxResults": 1000}
            if token:
                kw["NextToken"] = token
            page = self.client.get_query_results(**kw)
            rs = page["ResultSet"]
            if columns is None:
                columns = [(c["Name"], c["Type"]) for c in rs["ResultSetMetadata"]["ColumnInfo"]]
            data = rs["Rows"][1:] if first else rs["Rows"]  # the first row of the first page is the header
            first = False
            rows += [[cell.get("VarCharValue") for cell in r["Data"]] for r in data]
            token = page.get("NextToken")
            if not token:
                break
        return pd.DataFrame({name: _typed([r[i] for r in rows], typ) for i, (name, typ) in enumerate(columns)})


@st.cache_resource
def _athena_client():
    try:
        from src.lake.aws import session
        return session().client("athena")
    except Exception as e:
        raise DataUnavailable(f"No AWS access for Athena ({e}). Check AWS_PROFILE in .env, or set "
                              "APP_DATA_SOURCE=local to read the local database.") from e


def athena() -> AthenaReader:
    return AthenaReader(_athena_client())


def lake_query(sql: str, params: list | None = None) -> pd.DataFrame:
    """Any SELECT against the lake, written with plain table names; they're qualified with their Glue database."""
    q, _ = athena_sql(sql, published())
    try:
        return athena().query(q, params)
    except DataUnavailable:
        raise
    except Exception as e:  # botocore errors: expired credentials, missing permission, ...
        raise DataUnavailable(f"Athena isn't reachable: {e}") from e


# ---------------------------------------------------------------- snapshots for the read pages

def _spec(tables) -> tuple[tuple[str, str | None], ...]:
    items = tables.items() if isinstance(tables, dict) else ((t, None) for t in tables)
    return tuple(sorted(items))


def _load(con, name: str, df: pd.DataFrame) -> None:
    con.register("_incoming", df)
    con.execute(f"CREATE TABLE {name} AS SELECT * FROM _incoming")
    con.unregister("_incoming")


@st.cache_resource(ttl=LAKE_TTL, show_spinner="Reading from the lake through Athena...")
def _lake_snapshot(spec):
    lake = published()
    missing = [n for n, _ in spec if n not in lake]
    if missing:
        raise DataUnavailable(f"not published to the lake: {', '.join(missing)}")
    reader = athena()

    def fetch(item):
        name, where = item
        sql, _ = athena_sql(f"SELECT * FROM {name}" + (f" WHERE {where}" if where else ""), lake)
        return name, reader.query(sql)

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            frames = list(pool.map(fetch, spec))
    except DataUnavailable:
        raise
    except Exception as e:
        raise DataUnavailable(f"Athena isn't reachable: {e}") from e
    con = duckdb.connect(":memory:")
    con.execute("SET TimeZone = 'UTC'")
    for name, df in frames:
        _load(con, name, df)
    return con


@st.cache_resource(ttl=LOCAL_TTL, show_spinner=False)
def _local_snapshot(path: str, spec):
    mem = duckdb.connect(":memory:")
    mem.execute("SET TimeZone = 'UTC'")
    tmp = Path(tempfile.mkdtemp(prefix="fin-recon-app-"))
    try:
        with local_db(path=path) as src:  # open for milliseconds; Parquet keeps every column type exactly
            for name, where in spec:
                part = tmp / f"{name}.parquet"
                body = f"SELECT * FROM {name}" + (f" WHERE {where}" if where else "")
                src.execute(f"COPY ({body}) TO '{part}' (FORMAT parquet)")
        for name, _ in spec:
            mem.execute(f"CREATE TABLE {name} AS SELECT * FROM read_parquet('{tmp / f'{name}.parquet'}')")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return mem


def snapshot(tables):
    """A cursor on an in-memory copy of these tables, from the lake or the local file.

    tables: a list of names, or {name: WHERE clause} to read only part of a table (for example CURRENT_RUNS)."""
    spec = _spec(tables)
    con = _lake_snapshot(spec) if mode() == "lake" else _local_snapshot(db_path(), spec)
    return con.cursor()


def refresh() -> None:
    """Drop cached snapshots so the next page load reads again."""
    _lake_snapshot.clear()
    _local_snapshot.clear()


def page_data(tables):
    """snapshot() for a page: on failure, explain it on the page and stop instead of showing a traceback."""
    try:
        return snapshot(tables)
    except DataUnavailable as e:
        st.warning(str(e))
        st.stop()


# ---------------------------------------------------------------- the local file, held only briefly

def _lock_message(e: Exception) -> str:
    if "lock" in str(e).lower():
        return ("The pipeline is writing to the local database right now. This page will work again when it "
                "finishes; the lake-backed pages keep working meanwhile.")
    return f"Can't open the local database: {e}"


@contextmanager
def local_db(write: bool = False, path: str | None = None):
    """The pipeline's DuckDB file for one short read or write; closed straight after.

    Always the same open mode: DuckDB shares one database between connections of a process only when they're
    opened the same way, and across processes the file is one writer at a time either way."""
    try:
        if write:
            from src.db import connect
            con = connect(path or db_path())  # also makes sure the schema exists
        else:
            if not Path(path or db_path()).exists():
                raise DataUnavailable(f"There's no local pipeline database at {path or db_path()} on this machine.")
            con = duckdb.connect(path or db_path())
            con.execute("SET TimeZone = 'UTC'")
    except duckdb.Error as e:
        raise DataUnavailable(_lock_message(e)) from e
    try:
        yield con
    finally:
        con.close()
