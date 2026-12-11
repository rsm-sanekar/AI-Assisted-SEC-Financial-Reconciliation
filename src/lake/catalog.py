"""Glue Data Catalog tables for the published Parquet, so Athena can query the lake.

Terraform creates only the databases. Each table is defined here from the schema of the Parquet file the
publisher writes, so the catalog can't drift from the data: a new column in DuckDB reaches Glue on the next
publish. Partitions are registered explicitly (no crawler, no MSCK REPAIR), one per folder written.
"""
from __future__ import annotations

import re

PARQUET_FORMAT = {
    "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
    "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
    "SerdeInfo": {"SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
                  "Parameters": {"serialization.format": "1"}},
}

_SIMPLE_TYPES = {
    "VARCHAR": "string", "BOOLEAN": "boolean", "TINYINT": "tinyint", "SMALLINT": "smallint",
    "INTEGER": "int", "BIGINT": "bigint", "FLOAT": "float", "DOUBLE": "double", "DATE": "date",
    "TIMESTAMP": "timestamp", "TIMESTAMP WITH TIME ZONE": "timestamp",
}


def glue_type(duckdb_type: str) -> str:
    """Hive/Glue type for a DuckDB column type as it appears in a Parquet file's schema."""
    t = duckdb_type.upper().strip()
    if t in _SIMPLE_TYPES:
        return _SIMPLE_TYPES[t]
    m = re.fullmatch(r"DECIMAL\((\d+),\s*(\d+)\)", t)
    if m:
        return f"decimal({m.group(1)},{m.group(2)})"
    raise ValueError(f"no Glue type for DuckDB type {duckdb_type!r}; cast the column in sql/lake_datasets.sql")


def table_input(name: str, columns: list[tuple[str, str]], location: str, partition_by: str | None,
                description: str = "") -> dict:
    """Glue TableInput for a Parquet table. columns: (name, DuckDB type) from the Parquet file."""
    cols = [{"Name": c.lower(), "Type": glue_type(t)} for c, t in columns]
    return {
        "Name": name,
        "Description": description,
        "TableType": "EXTERNAL_TABLE",
        "Parameters": {"classification": "parquet", "EXTERNAL": "TRUE", "parquet.compression": "ZSTD",
                       "published_by": "fin-recon-ai src/lake/publish.py"},
        "PartitionKeys": [{"Name": partition_by, "Type": "string"}] if partition_by else [],
        "StorageDescriptor": {"Columns": cols, "Location": location, **PARQUET_FORMAT},
    }


class GlueCatalog:
    def __init__(self, client, databases: dict[str, str]):
        self.client = client
        self.databases = databases  # layer -> Glue database

    def database(self, layer: str) -> str:
        return self.databases[layer]

    def ensure_table(self, layer: str, tinput: dict) -> str:
        """Create the table, or update it when its columns, partition key or location changed.
        Returns 'created', 'updated' or 'unchanged'."""
        db, name = self.database(layer), tinput["Name"]
        try:
            current = self.client.get_table(DatabaseName=db, Name=name)["Table"]
        except self.client.exceptions.EntityNotFoundException:
            self.client.create_table(DatabaseName=db, TableInput=tinput)
            return "created"
        want_cols = tinput["StorageDescriptor"]["Columns"]
        have_cols = [{"Name": c["Name"], "Type": c["Type"]} for c in current.get("StorageDescriptor", {}).get("Columns", [])]
        have_keys = [{"Name": c["Name"], "Type": c["Type"]} for c in current.get("PartitionKeys", [])]
        if have_keys != tinput["PartitionKeys"]:
            # Glue can't change a table's partition key in place: drop it (and its partitions) and create it again
            self.client.delete_table(DatabaseName=db, Name=name)
            self.client.create_table(DatabaseName=db, TableInput=tinput)
            return "created"
        if have_cols != want_cols or current.get("StorageDescriptor", {}).get("Location") != tinput["StorageDescriptor"]["Location"]:
            self.client.update_table(DatabaseName=db, TableInput=tinput)
            return "updated"
        return "unchanged"

    def partitions(self, layer: str, name: str) -> set[str]:
        values, token = set(), None
        while True:
            kw = {"DatabaseName": self.database(layer), "TableName": name}
            if token:
                kw["NextToken"] = token
            resp = self.client.get_partitions(**kw)
            values.update(p["Values"][0] for p in resp.get("Partitions", []))
            token = resp.get("NextToken")
            if not token:
                return values

    def add_partitions(self, layer: str, tinput: dict, locations: dict[str, str]) -> int:
        """Register partitions {value: folder location}."""
        sd = tinput["StorageDescriptor"]
        items = [{"Values": [v], "StorageDescriptor": {**sd, "Location": loc}} for v, loc in sorted(locations.items())]
        for i in range(0, len(items), 100):  # Glue's batch limit
            resp = self.client.batch_create_partition(DatabaseName=self.database(layer), TableName=tinput["Name"],
                                                      PartitionInputList=items[i:i + 100])
            errors = [e for e in resp.get("Errors", [])
                      if e.get("ErrorDetail", {}).get("ErrorCode") != "AlreadyExistsException"]
            if errors:
                raise RuntimeError(f"Glue refused partitions for {tinput['Name']}: {errors[:3]}")
        return len(items)

    def remove_partitions(self, layer: str, name: str, values: list[str]) -> int:
        vals = sorted(values)
        for i in range(0, len(vals), 25):  # Glue's batch limit
            resp = self.client.batch_delete_partition(DatabaseName=self.database(layer), TableName=name,
                                                      PartitionsToDelete=[{"Values": [v]} for v in vals[i:i + 25]])
            errors = [e for e in resp.get("Errors", [])
                      if e.get("ErrorDetail", {}).get("ErrorCode") != "EntityNotFoundException"]
            if errors:
                raise RuntimeError(f"Glue refused to remove partitions of {name}: {errors[:3]}")
        return len(vals)
