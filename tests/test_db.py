"""Batch upsert: replaces by key, atomic, fast enough for bulk loads."""
import time
from datetime import date, datetime, timezone

import pytest

from src.db import connect, upsert


@pytest.fixture
def db(tmp_path):
    c = connect(tmp_path / "u.duckdb")
    c.execute("CREATE TABLE t (k VARCHAR, n INTEGER, d DATE, v DOUBLE, flag BOOLEAN, ts TIMESTAMP, PRIMARY KEY (k, n))")
    yield c
    c.close()


def row(k, n, v, **kw):
    return {"k": k, "n": n, "d": kw.get("d"), "v": v, "flag": kw.get("flag"), "ts": kw.get("ts")}


def test_insert_then_replace_by_key(db):
    assert upsert(db, "t", [row("a", 1, 1.0), row("a", 2, 2.0)], ["k", "n"]) == 2
    upsert(db, "t", [row("a", 1, 10.0, d=date(2025, 12, 31), flag=True)], ["k", "n"])
    assert db.execute("SELECT n, v, d, flag FROM t ORDER BY n").fetchall() == [
        (1, 10.0, date(2025, 12, 31), True), (2, 2.0, None, None)]


def test_last_row_wins_within_a_batch(db):
    assert upsert(db, "t", [row("a", 1, 1.0), row("a", 1, 3.0)], ["k", "n"]) == 1
    assert db.execute("SELECT v FROM t").fetchall() == [(3.0,)]


def test_failure_leaves_the_table_unchanged(db):
    upsert(db, "t", [row("a", 1, 1.0)], ["k", "n"])
    with pytest.raises(Exception):
        upsert(db, "t", [row("a", 1, 5.0), row(None, None, 6.0)], ["k", "n"])  # NULL primary key fails the insert
    assert db.execute("SELECT k, n, v FROM t").fetchall() == [("a", 1, 1.0)]  # the delete was rolled back too


def test_joins_a_callers_transaction(db):
    db.execute("BEGIN TRANSACTION")
    upsert(db, "t", [row("a", 1, 1.0)], ["k", "n"], atomic=False)
    db.execute("ROLLBACK")
    assert db.execute("SELECT count(*) FROM t").fetchone()[0] == 0


def test_works_with_an_open_result_on_the_connection(db):
    upsert(db, "t", [row("a", 1, 1.0), row("b", 1, 1.0)], ["k", "n"])
    db.execute("SELECT * FROM t").fetchone()                     # result left open
    upsert(db, "t", [row("c", 1, 1.0)], ["k", "n"])
    assert db.execute("SELECT count(*) FROM t").fetchone()[0] == 3


def test_timestamps_are_stored_in_utc(db):
    upsert(db, "t", [row("a", 1, 1.0, ts=datetime(2026, 12, 9, 3, 15, tzinfo=timezone.utc))], ["k", "n"])
    assert db.execute("SELECT ts FROM t").fetchone()[0] == datetime(2026, 12, 9, 3, 15)


def test_rows_must_share_columns(db):
    with pytest.raises(ValueError):
        upsert(db, "t", [row("a", 1, 1.0), {"k": "b", "n": 2}], ["k", "n"])
    with pytest.raises(ValueError):
        upsert(db, "t", [{"k": "a", "v": 1.0}], ["k", "n"])


def test_bulk_is_fast(db):
    rows = [row(f"k{i}", i, float(i)) for i in range(20_000)]
    t = time.perf_counter()
    upsert(db, "t", rows, ["k", "n"])
    upsert(db, "t", rows, ["k", "n"])          # full replace of every key
    assert time.perf_counter() - t < 10
    assert db.execute("SELECT count(*) FROM t").fetchone()[0] == 20_000


def test_session_time_zone_is_utc_whatever_the_machine(db):
    """Default timestamps (current_timestamp) are UTC too, not the laptop's local time."""
    assert db.execute("SELECT current_setting('TimeZone')").fetchone()[0] == "UTC"
    db.execute("CREATE TABLE d (t TIMESTAMP DEFAULT current_timestamp, x INTEGER)")
    db.execute("INSERT INTO d (x) VALUES (1)")
    stored = db.execute("SELECT t FROM d").fetchone()[0]
    assert abs((datetime.now(timezone.utc).replace(tzinfo=None) - stored).total_seconds()) < 120
