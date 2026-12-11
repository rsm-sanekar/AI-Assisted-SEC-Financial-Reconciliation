"""The tables published to the lake, read from sql/lake_datasets.sql."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from src.config import ROOT

LAYERS = ("silver", "gold")
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")  # Glue lowercases names; keep them already lowercase


@dataclass(frozen=True)
class Dataset:
    name: str
    layer: str
    sql: str
    partition_by: str | None = None

    @property
    def id(self) -> str:
        return f"{self.layer}.{self.name}"

    @property
    def prefix(self) -> str:
        """Folder of the table in the lake, relative to the bucket: silver/xbrl_facts/"""
        return f"{self.layer}/{self.name}/"


def load_datasets(path: Path | None = None) -> list[Dataset]:
    text = (path or ROOT / "sql" / "lake_datasets.sql").read_text()
    parts = re.split(r"^--\s*dataset:\s*(\S+)\s*$", text, flags=re.M)
    out = []
    for i in range(1, len(parts), 2):
        name, body = parts[i], parts[i + 1]
        layer = re.search(r"^--\s*layer:\s*(\S+)\s*$", body, flags=re.M)
        part = re.search(r"^--\s*partition_by:\s*(\S+)\s*$", body, flags=re.M)
        sql = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("--")).strip().rstrip(";")
        if not _NAME.match(name):
            raise ValueError(f"lake dataset {name!r}: use lowercase letters, digits and _")
        if not layer or layer.group(1) not in LAYERS:
            raise ValueError(f"lake dataset {name}: layer must be one of {LAYERS}")
        if part and not _NAME.match(part.group(1)):
            raise ValueError(f"lake dataset {name}: bad partition column {part.group(1)!r}")
        if not sql:
            raise ValueError(f"lake dataset {name}: no query")
        out.append(Dataset(name, layer.group(1), sql, part.group(1) if part else None))
    names = [d.name for d in out]
    if len(names) != len(set(names)):
        raise ValueError("lake_datasets.sql has duplicate dataset names")
    return out
