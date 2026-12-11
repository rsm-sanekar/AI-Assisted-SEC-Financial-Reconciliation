"""Publish the DuckDB tables to the lake as Parquet, and register them in the Glue Data Catalog.

    bronze/sec/filings/cik=<cik>/<accession>.htm           raw filing HTML, exactly as downloaded (add-only)
    bronze/sec/companyfacts/cik=<cik>/<sha256[:16]>.json   each distinct version of SEC Company Facts (add-only)
    silver/<table>/[<partition>=<value>/]data.parquet      cleaned source data
    gold/<table>/[<partition>=<value>/]data.parquet        pipeline results

Incremental by content, not by timestamp: each partition's fingerprint is an md5 over its schema and every
row. A partition whose fingerprint matches what was last published (lake_publish_state) is left alone, so a
re-run with nothing new uploads nothing, and a new pipeline run adds one partition per run-scoped table.
A partition that no longer has rows is deleted, from S3 and from Glue. A schema change rewrites every partition
of that table. Each file is replaced in one PUT, so a query never reads half a file.

Bronze is add-only: the pipeline role may add raw files but not delete them, and a filing's HTML never changes.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from src.config import RAW_DIR
from src.db import upsert
from src.lake.catalog import table_input
from src.lake.datasets import Dataset, load_datasets
from src.logging_utils import get_logger, log

logger = get_logger(__name__)

_STAGE = "_lake_ds"


def _now():
    return datetime.now(timezone.utc)


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _state(con, lake_uri: str, dataset: str) -> dict[str, dict]:
    rows = con.execute("""SELECT partition_key, object_key, fingerprint FROM lake_publish_state
                          WHERE lake_uri = ? AND dataset = ?""", [lake_uri, dataset]).fetchall()
    return {r[0]: {"object_key": r[1], "fingerprint": r[2]} for r in rows}


def _partitions(con, d: Dataset) -> dict[str, tuple[int, str]]:
    """{partition value ('' if unpartitioned): (rows, content fingerprint)} for the staged dataset."""
    if d.partition_by:
        rows = con.execute(f"""
            SELECT CAST(p AS VARCHAR), count(*), md5(string_agg(h, '' ORDER BY h))
            FROM (SELECT "{d.partition_by}" AS p, md5(CAST(s AS VARCHAR)) AS h FROM {_STAGE} s) GROUP BY 1""").fetchall()
        if any(r[0] is None for r in rows):
            raise ValueError(f"lake dataset {d.name}: rows with no {d.partition_by}; a partition value is required")
        return {r[0]: (r[1], r[2]) for r in rows}
    n, fp = con.execute(f"""SELECT count(*), coalesce(md5(string_agg(h, '' ORDER BY h)), md5(''))
                            FROM (SELECT md5(CAST(s AS VARCHAR)) AS h FROM {_STAGE} s)""").fetchone()
    return {"": (n, fp)}


def _object_key(d: Dataset, value: str) -> str:
    return f"{d.prefix}{d.partition_by}={quote(value, safe='')}/data.parquet" if d.partition_by else f"{d.prefix}data.parquet"


ALL_ROWS, NO_ROWS = object(), None


def _copy(con, d: Dataset, value, path: Path) -> None:
    """Write staged rows to a Parquet file, without the partition column: one partition's rows (value),
    every row (ALL_ROWS) or none (NO_ROWS, for the schema)."""
    exclude = f' EXCLUDE ("{d.partition_by}")' if d.partition_by else ""
    if value is NO_ROWS:
        where = " LIMIT 0"
    elif value is ALL_ROWS:
        where = ""
    else:
        where = f' WHERE CAST("{d.partition_by}" AS VARCHAR) = {_sql_literal(value)}'
    con.execute(f"COPY (SELECT *{exclude} FROM {_STAGE}{where}) TO {_sql_literal(str(path))} "
                "(FORMAT parquet, COMPRESSION zstd)")


def publish_dataset(con, d: Dataset, store, catalog, run_id: str | None, workdir: Path,
                    full_refresh: bool = False) -> dict:
    con.execute(f"CREATE OR REPLACE TEMP TABLE {_STAGE} AS {d.sql}")
    try:
        schema = [(r[0], r[1]) for r in con.execute(f"DESCRIBE {_STAGE}").fetchall()]
        if d.partition_by and d.partition_by not in [c for c, _ in schema]:
            raise ValueError(f"lake dataset {d.name}: partition column {d.partition_by} is not in its query")
        schema_sig = hashlib.md5(json.dumps(schema).encode()).hexdigest()
        current = _partitions(con, d)  # an empty unpartitioned table still gets a (empty) file, so Athena sees it
        state = _state(con, store.uri, d.id)

        # the table's columns, read back from a Parquet file written the same way as the data files
        schema_file = workdir / f"{d.name}.schema.parquet"
        _copy(con, d, NO_ROWS, schema_file)
        parquet_cols = [(r[0], r[1]) for r in con.execute(
            f"DESCRIBE SELECT * FROM read_parquet({_sql_literal(str(schema_file))})").fetchall()]

        written, unchanged, rows_written, bytes_written, state_rows = 0, 0, 0, 0, []
        for value, (n, content_fp) in sorted(current.items()):
            fp = hashlib.md5(f"{schema_sig}:{content_fp}:{n}".encode()).hexdigest()
            key = _object_key(d, value)
            if not full_refresh and state.get(value, {}).get("fingerprint") == fp:
                unchanged += 1
                continue
            path = workdir / f"{d.name}.part.parquet"
            _copy(con, d, value if d.partition_by else ALL_ROWS, path)
            store.put_file(key, path)
            size = path.stat().st_size
            written, rows_written, bytes_written = written + 1, rows_written + n, bytes_written + size
            state_rows.append({"lake_uri": store.uri, "dataset": d.id, "partition_key": value, "object_key": key,
                               "fingerprint": fp, "row_count": n, "byte_size": size, "run_id": run_id,
                               "published_at": _now()})

        removed = [v for v in state if v not in current]
        for v in removed:
            store.delete(state[v]["object_key"])

        table = None
        if catalog is not None:
            tinput = table_input(d.name, parquet_cols, store.location(d.prefix), d.partition_by,
                                 description=f"fin-recon-ai {d.layer} layer: {d.name}")
            table = catalog.ensure_table(d.layer, tinput)
            if d.partition_by:
                registered = catalog.partitions(d.layer, d.name)
                if table == "updated" and registered:  # columns changed: re-register so partitions match the table
                    catalog.remove_partitions(d.layer, d.name, list(registered))
                    registered = set()
                missing = {v: store.location(_object_key(d, v).rsplit("/", 1)[0] + "/") for v in current if v not in registered}
                if missing:
                    catalog.add_partitions(d.layer, tinput, missing)
                extra = [v for v in registered if v not in current]
                if extra:
                    catalog.remove_partitions(d.layer, d.name, extra)

        con.execute("BEGIN TRANSACTION")
        try:
            upsert(con, "lake_publish_state", state_rows, ["lake_uri", "dataset", "partition_key"], atomic=False)
            for v in removed:
                con.execute("DELETE FROM lake_publish_state WHERE lake_uri = ? AND dataset = ? AND partition_key = ?",
                            [store.uri, d.id, v])
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        return {"partitions": len(current), "written": written, "unchanged": unchanged, "removed": len(removed),
                "rows_written": rows_written, "bytes_written": bytes_written, "table": table}
    finally:
        con.execute(f"DROP TABLE IF EXISTS {_STAGE}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def bronze_files(con, raw_dir: Path) -> list[dict]:
    """Raw files to keep in bronze: each downloaded filing, and each Company Facts file."""
    items = []
    for accession, local_path, sha, cik in con.execute("""
            SELECT r.accession, r.local_path, r.sha256, f.cik FROM raw_documents r
            JOIN filings f ON f.accession = r.accession ORDER BY f.cik, r.accession""").fetchall():
        p = Path(local_path)
        items.append({"dataset": "bronze.filings", "path": p, "sha256": sha,
                      "key": f"bronze/sec/filings/cik={cik}/{accession}{p.suffix or '.htm'}"})
    for p in sorted(Path(raw_dir).glob("*_companyfacts.json")):
        cik = p.name.rsplit("_", 2)[-2]
        items.append({"dataset": "bronze.companyfacts", "path": p, "sha256": None, "cik": cik})
    return items


def publish_bronze(con, store, run_id: str | None, raw_dir: Path = RAW_DIR) -> dict:
    uploaded, present, missing, nbytes, state_rows = 0, 0, 0, 0, []
    known = {r[0] for r in con.execute("SELECT partition_key FROM lake_publish_state WHERE lake_uri = ? AND dataset LIKE 'bronze.%'",
                                       [store.uri]).fetchall()}
    items = bronze_files(con, raw_dir)
    log(logger, "bronze_start", files=len(items), lake=store.uri)
    for i, item in enumerate(items, 1):
        if i % 20 == 0:
            log(logger, "bronze_progress", done=i, of=len(items), uploaded=uploaded, mb_uploaded=round(nbytes / 1e6, 1))
        p = item["path"]
        if not p.is_file():
            missing += 1
            continue
        sha = item["sha256"] or _sha256(p)
        key = item.get("key") or f"bronze/sec/companyfacts/cik={item['cik']}/{sha[:16]}.json"
        if key in known:
            present += 1
            continue
        if store.exists(key):  # uploaded before this state table existed, or from another machine
            present += 1
        else:
            store.put_file(key, p)
            uploaded, nbytes = uploaded + 1, nbytes + p.stat().st_size
        state_rows.append({"lake_uri": store.uri, "dataset": item["dataset"], "partition_key": key, "object_key": key,
                           "fingerprint": sha, "row_count": None, "byte_size": p.stat().st_size, "run_id": run_id,
                           "published_at": _now()})
        known.add(key)
    upsert(con, "lake_publish_state", state_rows, ["lake_uri", "dataset", "partition_key"])
    log(logger, "bronze_done", uploaded=uploaded, already_in_lake=present, missing_locally=missing,
        mb_uploaded=round(nbytes / 1e6, 1))
    return {"uploaded": uploaded, "already_in_lake": present, "missing_locally": missing, "bytes_uploaded": nbytes}


def publish(con, store, catalog=None, run_id: str | None = None, full_refresh: bool = False,
            datasets: list[Dataset] | None = None, raw_dir: Path = RAW_DIR, bronze: bool = True) -> dict:
    """Publish bronze files and every dataset in sql/lake_datasets.sql. Returns a summary per dataset."""
    started = time.monotonic()
    out: dict = {"lake": store.uri}
    if bronze:
        out["bronze"] = publish_bronze(con, store, run_id, raw_dir)
    tables = {}
    with tempfile.TemporaryDirectory(prefix="fin-recon-lake-") as tmp:
        for d in datasets or load_datasets():
            tables[d.id] = publish_dataset(con, d, store, catalog, run_id, Path(tmp), full_refresh=full_refresh)
            t = tables[d.id]
            log(logger, "table_published", table=d.id, partitions=t["partitions"], written=t["written"],
                unchanged=t["unchanged"], removed=t["removed"], glue=t["table"])
    out["tables"] = tables
    out["totals"] = {
        "partitions_written": sum(t["written"] for t in tables.values()),
        "partitions_unchanged": sum(t["unchanged"] for t in tables.values()),
        "partitions_removed": sum(t["removed"] for t in tables.values()),
        "rows_written": sum(t["rows_written"] for t in tables.values()),
        "bytes_written": sum(t["bytes_written"] for t in tables.values()),
        "seconds": round(time.monotonic() - started, 1),
    }
    return out
