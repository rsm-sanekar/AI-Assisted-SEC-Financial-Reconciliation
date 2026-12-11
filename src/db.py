"""DuckDB connection helpers."""
from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd

from src.config import DB_PATH, ROOT


def connect(db_path: Path | str | None = None) -> duckdb.DuckDBPyConnection:
    """Open the database with the session time zone set to UTC.

    TIMESTAMP columns hold no zone. DuckDB converts timezone-aware values, and current_timestamp defaults,
    into the session time zone, which otherwise is the machine's: the same pipeline would then store New York
    time on one laptop and UTC in a container or on Airflow. Fixing the session to UTC makes every stored
    timestamp UTC wherever it runs.
    """
    path = Path(db_path or DB_PATH)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path))
    con.execute("SET TimeZone = 'UTC'")
    init_schema(con)
    return con


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute((ROOT / "sql" / "schema.sql").read_text())


def upsert(con, table: str, rows: list[dict], key: list[str], atomic: bool = True) -> int:
    """Insert or replace rows by key, as one batch: stage the rows, delete the keys they replace, insert them.

    atomic=True runs it in its own transaction, so a failure leaves the table as it was. A caller that already
    holds a transaction (to write several tables together) passes atomic=False and commits itself. Within a
    batch the last row for a key wins. Timezone-aware timestamps are stored in UTC.
    """
    if not rows:
        return 0
    cols = list(rows[0].keys())
    if any(r.keys() != rows[0].keys() for r in rows):
        raise ValueError(f"upsert into {table}: all rows need the same columns")
    missing = [k for k in key if k not in cols]
    if missing:
        raise ValueError(f"upsert into {table}: key columns {missing} not in rows")
    batch = list({tuple(r[k] for k in key): r for r in rows}.values())
    # DuckDB reads this local DataFrame by name (a replacement scan). register() is avoided on purpose: newer
    # DuckDB refuses it while an earlier query's result is still open on the connection.
    _upsert_stage = pd.DataFrame(batch, columns=cols)  # noqa: F841 (read by the SQL below)
    if atomic:
        con.execute("BEGIN TRANSACTION")
    try:
        match = " AND ".join(f"t.{k} IS NOT DISTINCT FROM s.{k}" for k in key)
        con.execute(f"DELETE FROM {table} t WHERE EXISTS (SELECT 1 FROM _upsert_stage s WHERE {match})")
        col_list = ", ".join(cols)
        con.execute(f"INSERT INTO {table} ({col_list}) SELECT {col_list} FROM _upsert_stage")
        if atomic:
            con.execute("COMMIT")
    except Exception:
        if atomic:
            con.execute("ROLLBACK")
        raise
    return len(batch)

