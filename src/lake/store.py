"""Where lake objects go: an S3 bucket, or a local folder for a dry run and for tests.

Both stores take object keys relative to the lake root (silver/xbrl_facts/cik=0000320193/data.parquet)."""
from __future__ import annotations

import shutil
from pathlib import Path
from urllib.parse import urlparse


class LocalStore:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.uri = str(self.root)

    def location(self, key: str) -> str:
        return str(self.root / key) + ("/" if key.endswith("/") else "")  # a folder keeps its slash, as on S3

    def put_file(self, key: str, path: Path) -> None:
        dest = self.root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)

    def exists(self, key: str) -> bool:
        return (self.root / key).is_file()

    def delete(self, key: str) -> None:
        (self.root / key).unlink(missing_ok=True)


class S3Store:
    def __init__(self, bucket: str, client):
        self.bucket = bucket
        self.client = client
        self.uri = f"s3://{bucket}"

    def location(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def put_file(self, key: str, path: Path) -> None:
        # upload_file switches to multipart for large files; the bucket encrypts with SSE-S3 by default
        self.client.upload_file(str(path), self.bucket, key)

    def exists(self, key: str) -> bool:
        # A listing, not HeadObject: the pipeline role may list only the lake prefixes, and HeadObject on a
        # missing key without a matching list permission answers 403, not 404.
        resp = self.client.list_objects_v2(Bucket=self.bucket, Prefix=key, MaxKeys=1)
        return any(o["Key"] == key for o in resp.get("Contents", []))

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def open_store(uri: str, session=None):
    """s3://bucket -> S3Store; anything else is a local folder."""
    if uri.startswith("s3://"):
        parsed = urlparse(uri)
        if parsed.path.strip("/"):
            raise ValueError(f"LAKE_URI {uri!r}: give the bucket only (s3://bucket); the layers sit at its root")
        if session is None:
            from src.lake.aws import session as aws_session
            session = aws_session()
        return S3Store(parsed.netloc, session.client("s3"))
    return LocalStore(uri)
