"""Publishing to the lake (phase 6), offline: a local folder stands in for S3, and small fakes stand in for Glue
and Athena. The Athena fake runs the rewritten check SQL in a separate DuckDB that reads only the published
Parquet, so the tests prove the lake alone reproduces the DuckDB quality results."""
from pathlib import Path

import duckdb
import pytest

from conftest import ACCESSION
from src.extraction.structured_extractor import extract_all
from src.lake.athena import Athena, athena_sql, compare_engines, run_checks_athena, table_databases
from src.lake.catalog import GlueCatalog, glue_type
from src.lake.datasets import load_datasets
from src.lake.publish import publish
from src.lake.store import LocalStore, S3Store, open_store
from src.quality.checks import load_checks, run_checks, store_results
from src.reconciliation.reconciler import reconcile
from test_pipeline_end_to_end import _load_xbrl

RUN = "test-run"
DBS = {"silver": "fin_recon_silver", "gold": "fin_recon_gold"}


class FakeGlue:
    class exceptions:
        class EntityNotFoundException(Exception):
            pass

    def __init__(self):
        self.tables, self.parts, self.calls = {}, {}, []

    def get_table(self, DatabaseName, Name):
        if (DatabaseName, Name) not in self.tables:
            raise self.exceptions.EntityNotFoundException(Name)
        return {"Table": self.tables[(DatabaseName, Name)]}

    def create_table(self, DatabaseName, TableInput):
        self.calls.append(("create", TableInput["Name"]))
        self.tables[(DatabaseName, TableInput["Name"])] = TableInput
        self.parts[(DatabaseName, TableInput["Name"])] = {}

    def update_table(self, DatabaseName, TableInput):
        self.calls.append(("update", TableInput["Name"]))
        self.tables[(DatabaseName, TableInput["Name"])] = TableInput

    def delete_table(self, DatabaseName, Name):
        self.tables.pop((DatabaseName, Name))
        self.parts.pop((DatabaseName, Name), None)

    def get_partitions(self, DatabaseName, TableName, NextToken=None):
        return {"Partitions": [{"Values": [v]} for v in self.parts[(DatabaseName, TableName)]]}

    def batch_create_partition(self, DatabaseName, TableName, PartitionInputList):
        for p in PartitionInputList:
            self.parts[(DatabaseName, TableName)][p["Values"][0]] = p["StorageDescriptor"]["Location"]
        return {"Errors": []}

    def batch_delete_partition(self, DatabaseName, TableName, PartitionsToDelete):
        for p in PartitionsToDelete:
            self.parts[(DatabaseName, TableName)].pop(p["Values"][0], None)
        return {"Errors": []}


class FakeAthenaClient:
    """Answers queries from the published Parquet only: each Glue database is a DuckDB schema of views."""

    def __init__(self, lake_root: Path, glue: FakeGlue):
        self.db = duckdb.connect()
        for layer, schema in DBS.items():
            self.db.execute(f"CREATE SCHEMA {schema}")
        for d in load_datasets():
            folder = lake_root / d.layer / d.name
            if not list(folder.glob("**/*.parquet")):  # a partitioned table with no rows has no files: use Glue's schema
                t = glue.tables[(DBS[d.layer], d.name)]
                cols = t["StorageDescriptor"]["Columns"] + t["PartitionKeys"]
                self.db.execute(f"CREATE VIEW {DBS[d.layer]}.{d.name} AS SELECT " + ", ".join(
                    f"CAST(NULL AS {c['Type'].replace('string', 'VARCHAR')}) AS {c['Name']}" for c in cols) + " WHERE false")
                continue
            self.db.execute(f"""CREATE VIEW {DBS[d.layer]}.{d.name} AS SELECT * FROM read_parquet('{folder}/**/*.parquet',
                                hive_partitioning = {str(bool(d.partition_by)).lower()}, hive_types_autocast = false,
                                union_by_name = true)""")
        self.results, self.seen = {}, []

    def start_query_execution(self, QueryString, WorkGroup, QueryExecutionContext, ExecutionParameters=()):
        sql = QueryString
        for p in ExecutionParameters:
            sql = sql.replace("?", p, 1)
        qid = str(len(self.seen))
        self.seen.append(QueryString)
        self.results[qid] = self.db.execute(sql).fetchone()[0]
        return {"QueryExecutionId": qid}

    def get_query_execution(self, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}, "Statistics": {"DataScannedInBytes": 10}}}

    def get_query_results(self, QueryExecutionId, MaxResults):
        return {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": "_col0"}]},
                                       {"Data": [{"VarCharValue": str(self.results[QueryExecutionId])}]}]}}


@pytest.fixture
def run_con(con, fake_llm, facts, tmp_path):
    _load_xbrl(con, facts)
    extract_all(con, fake_llm, RUN, tickers=["ACME"])
    reconcile(con, RUN)
    store_results(con, RUN, "duckdb", run_checks(con, RUN))
    return con


def _publish(con, root, glue, **kw):
    return publish(con, LocalStore(root), GlueCatalog(glue, DBS), RUN, raw_dir=root / "no-raw", **kw)


def test_datasets_are_well_formed():
    ds = load_datasets()
    assert len({d.name for d in ds}) == len(ds)
    assert {d.partition_by for d in ds} == {None, "cik", "run_id"}


def test_publish_writes_layers_and_registers_glue_tables(run_con, tmp_path):
    root, glue = tmp_path / "lake", FakeGlue()
    out = _publish(run_con, root, glue)
    assert out["bronze"]["uploaded"] == 1  # the sample filing
    assert (root / "bronze/sec/filings/cik=0000000001" / f"{ACCESSION}.htm").is_file()
    part = root / f"silver/extracted_facts/run_id={RUN}/data.parquet"
    assert part.is_file() and (root / "silver/xbrl_facts/cik=0000000001/data.parquet").is_file()
    assert (root / "gold/current_reconciliation_results/data.parquet").is_file()
    # Hive-style: the partition value lives in the folder name, not in the file
    cols = [r[0] for r in duckdb.sql(f"DESCRIBE SELECT * FROM read_parquet('{part}', hive_partitioning = false)").fetchall()]
    assert "run_id" not in cols and "value" in cols
    n = duckdb.sql(f"SELECT count(*) FROM read_parquet('{part}')").fetchall()[0][0]
    assert n == run_con.execute("SELECT count(*) FROM extracted_facts").fetchone()[0]

    assert {name for (_, name) in glue.tables} == {d.name for d in load_datasets()}
    t = glue.tables[("fin_recon_silver", "extracted_facts")]
    types = {c["Name"]: c["Type"] for c in t["StorageDescriptor"]["Columns"]}
    assert types["value"] == "double" and types["extracted_at"] == "timestamp" and types["period_end"] == "date"
    assert t["PartitionKeys"] == [{"Name": "run_id", "Type": "string"}] and "run_id" not in types
    assert glue.parts[("fin_recon_silver", "extracted_facts")] == {RUN: str(root / f"silver/extracted_facts/run_id={RUN}") + "/"}
    assert glue.tables[("fin_recon_gold", "quality_results")]["PartitionKeys"] == []


def test_republish_with_nothing_new_writes_nothing(run_con, tmp_path):
    root, glue = tmp_path / "lake", FakeGlue()
    _publish(run_con, root, glue)
    calls = len(glue.calls)
    again = _publish(run_con, root, glue)
    assert again["totals"]["partitions_written"] == 0 and again["bronze"]["uploaded"] == 0
    assert again["bronze"]["already_in_lake"] == 1
    assert len(glue.calls) == calls  # tables unchanged, no create or update


def test_new_run_adds_one_partition_and_a_removed_one_is_deleted(run_con, tmp_path):
    root, glue = tmp_path / "lake", FakeGlue()
    _publish(run_con, root, glue)
    run_con.execute("INSERT INTO extracted_facts SELECT * REPLACE ('run-2' AS run_id) FROM extracted_facts")
    out = _publish(run_con, root, glue)
    ef = out["tables"]["silver.extracted_facts"]
    assert (ef["partitions"], ef["written"], ef["unchanged"]) == (2, 1, 1)
    assert out["tables"]["silver.xbrl_facts"]["written"] == 0
    assert set(glue.parts[("fin_recon_silver", "extracted_facts")]) == {RUN, "run-2"}

    run_con.execute("DELETE FROM extracted_facts WHERE run_id = 'run-2'")
    out = _publish(run_con, root, glue)
    assert out["tables"]["silver.extracted_facts"]["removed"] == 1
    assert not (root / "silver/extracted_facts/run_id=run-2").joinpath("data.parquet").exists()
    assert set(glue.parts[("fin_recon_silver", "extracted_facts")]) == {RUN}


def test_changed_row_rewrites_only_its_partition_and_schema_change_rewrites_all(run_con, tmp_path):
    root, glue = tmp_path / "lake", FakeGlue()
    _publish(run_con, root, glue)
    run_con.execute("UPDATE xbrl_facts SET value = value + 1 WHERE metric = 'revenue'")
    out = _publish(run_con, root, glue)
    assert out["tables"]["silver.xbrl_facts"]["written"] == 1
    # nothing else: the semantic layer (and the peer comparison on it) changes when it is rebuilt, which the CLI
    # does before every publish
    assert {t for t, v in out["tables"].items() if v["written"]} == {"silver.xbrl_facts"}

    run_con.execute("ALTER TABLE xbrl_facts ADD COLUMN note VARCHAR")
    out = _publish(run_con, root, glue)
    xf = out["tables"]["silver.xbrl_facts"]
    assert xf["table"] == "updated" and xf["written"] == xf["partitions"]
    assert "note" in [c["Name"] for c in glue.tables[("fin_recon_silver", "xbrl_facts")]["StorageDescriptor"]["Columns"]]

    out = _publish(run_con, root, glue, full_refresh=True)
    assert out["totals"]["partitions_unchanged"] == 0


def test_athena_quality_checks_match_duckdb_from_the_lake_alone(run_con, tmp_path):
    root = tmp_path / "lake"
    glue = FakeGlue()
    _publish(run_con, root, glue)
    client = FakeAthenaClient(root, glue)
    athena = Athena(client, "fin-recon", "fin_recon_gold", poll_seconds=0)
    remote = run_checks_athena(athena, RUN, DBS)
    local = run_checks(run_con, RUN)
    assert len(remote) == len(load_checks()) and athena.queries == len(remote)
    assert compare_engines(local, remote) == []
    assert all("fin_recon_" in q for q in client.seen)  # every table read from the lake's databases

    # DuckDB changes after the publish: the lake is now stale, and the comparison says which check moved
    run_con.execute("UPDATE extracted_facts SET source_url = NULL WHERE metric = 'revenue'")
    differ = compare_engines(run_checks(run_con, RUN), remote)
    assert [d["check"] for d in differ] == ["source_url_present"]


def test_athena_sql_qualifies_tables_and_parameterizes_run_id():
    tables = table_databases(DBS)
    sql, n = athena_sql("-- note\nSELECT count(*) FROM extracted_facts e\nJOIN xbrl_facts x ON x.a = e.a "
                        "WHERE e.run_id = $run_id AND EXISTS (SELECT 1 FROM reconciliation_results r WHERE r.run_id = $run_id)",
                        tables)
    assert "fin_recon_silver.extracted_facts e" in sql and "fin_recon_silver.xbrl_facts x" in sql
    assert "fin_recon_gold.reconciliation_results r" in sql and "note" not in sql
    assert n == 2 and sql.count("?") == 2
    with pytest.raises(ValueError, match="not published"):
        athena_sql("SELECT count(*) FROM filing_chunks", tables)
    with pytest.raises(ValueError, match="run id"):
        run_checks_athena(None, "x'; DROP", DBS)


def test_glue_types():
    assert glue_type("VARCHAR") == "string" and glue_type("DECIMAL(18,3)") == "decimal(18,3)"
    with pytest.raises(ValueError, match="no Glue type"):
        glue_type("HUGEINT")


def test_s3_store_uses_listing_for_existence():
    class S3:
        def __init__(self):
            self.objects, self.calls = {}, []

        def upload_file(self, path, bucket, key):
            self.objects[key] = Path(path).read_bytes()

        def list_objects_v2(self, Bucket, Prefix, MaxKeys):
            self.calls.append(Prefix)
            return {"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)][:MaxKeys]}

        def delete_object(self, Bucket, Key):
            self.objects.pop(Key)

    s3, f = S3(), Path(__file__)
    store = S3Store("bucket", s3)
    assert not store.exists("silver/t/data.parquet")
    store.put_file("silver/t/data.parquet", f)
    assert store.exists("silver/t/data.parquet") and not store.exists("silver/t/data")
    assert store.location("gold/x/") == "s3://bucket/gold/x/"
    store.delete("silver/t/data.parquet")
    assert not s3.objects
    with pytest.raises(ValueError, match="bucket only"):
        open_store("s3://bucket/prefix", session=object())


def test_cli_publish_needs_a_lake_and_lake_quality_needs_s3(run_con, tmp_path, monkeypatch):
    import src.cli as cli
    monkeypatch.setattr(cli, "connect", lambda: run_con)
    monkeypatch.setattr(cli, "LAKE_URI", "")
    with pytest.raises(SystemExit) as e:
        cli.main(["publish"])
    assert e.value.code == 2
    cli.main(["publish", "--lake", str(tmp_path / "lake")])
    assert (tmp_path / "lake/gold/pipeline_runs/data.parquet").is_file()
    status = run_con.execute(f"SELECT status FROM pipeline_runs WHERE run_id = '{RUN}:publish'").fetchone()
    assert status == ("success",)
    with pytest.raises(SystemExit) as e:
        cli.main(["lake-quality", "--lake", str(tmp_path / "lake")])
    assert e.value.code == 2
