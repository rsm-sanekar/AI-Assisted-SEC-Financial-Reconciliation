"""The document that holds a filing's financial statements.

Usually that is the 10-K or 10-Q itself. Some companies file the statements in an exhibit instead: IBM's 10-K
incorporates them by reference from Exhibit 13, its annual report to stockholders, so the primary document has
no balance sheet or income statement for the model to read and no tagged statement lines to compare with.

When the primary document's tagged facts contain no balance sheet or no income statement (found the same way
reconciliation finds them, src/reconciliation/statements.py), the filing's full submission is read and the
exhibit that completes them becomes the statements document: Exhibit 13 first, then any other exhibit. The
model reads that exhibit, and its tagged facts are added to the filing's (one inline XBRL document set). The
outcome is kept per filing, against the primary document's hash, so the check runs once per document.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from src.config import RAW_DIR
from src.db import upsert
from src.ingestion.inline_xbrl import InlineXbrlError, parse_inline_facts
from src.logging_utils import get_logger, log
from src.reconciliation.statements import statement_tables

logger = get_logger(__name__)

_DOC = re.compile(r"<DOCUMENT>(.*?)</DOCUMENT>", re.S | re.I)
_TAG = {k: re.compile(rf"<{k}>([^\n<]*)", re.I) for k in ("TYPE", "FILENAME", "DESCRIPTION")}
_TEXT = re.compile(r"<TEXT>(.*?)</TEXT>", re.S | re.I)
NEEDED = ("balance_sheet", "income_statement")


def submission_documents(submission_text: str) -> list[dict]:
    """The documents in a filing's full submission text file (accession.txt), in filing order."""
    out = []
    for doc in _DOC.findall(submission_text):
        text = _TEXT.search(doc)
        out.append({"type": (_TAG["TYPE"].search(doc) or [None, ""])[1].strip().upper(),
                    "filename": (_TAG["FILENAME"].search(doc) or [None, ""])[1].strip(),
                    "description": (_TAG["DESCRIPTION"].search(doc) or [None, ""])[1].strip(),
                    "html": text.group(1) if text else doc})
    return out


def _usd(facts: list[dict]) -> list[dict]:
    return [f for f in facts if not f["dimensional"] and f["unit"] == "USD"]


def missing_statements(facts: list[dict]) -> list[str]:
    """Which of the balance sheet and income statement the tagged facts don't contain."""
    tables = statement_tables(_usd(facts))
    return [s for s in NEEDED if not tables[s]]


def find_statements_exhibit(primary: bytes, submission_text: str) -> dict | None:
    """The exhibit that, read with the primary document, contains the statements; Exhibit 13 is tried first.
    None when no exhibit does."""
    docs = [d for d in submission_documents(submission_text)
            if d["type"].startswith("EX-") and not d["type"].startswith("EX-101")
            and d["filename"].lower().endswith((".htm", ".html"))]
    docs.sort(key=lambda d: (not d["type"].startswith("EX-13"), d["type"]))
    for doc in docs:
        try:
            facts = parse_inline_facts([primary, doc["html"].encode()])
        except InlineXbrlError:
            continue
        if not missing_statements(facts):
            return doc
    return None


def check_statements_document(con, client, ticker: str, cik: str, accession: str, primary: bytes,
                              primary_sha: str, archive_url: str) -> dict:
    """Record where the filing's statements are (statements_documents) and return that row."""
    known = con.execute("SELECT * FROM statements_documents WHERE accession = ? AND primary_sha256 = ?",
                        [accession, primary_sha]).fetchone()
    if known:
        cols = [d[0] for d in con.description]
        return dict(zip(cols, known))
    row = {"accession": accession, "primary_sha256": primary_sha, "status": "primary", "exhibit_type": None,
           "local_path": None, "document_url": None, "sha256": None, "detail": None,
           "checked_at": datetime.now(timezone.utc).replace(tzinfo=None)}
    try:
        missing = missing_statements(parse_inline_facts(primary))
    except InlineXbrlError:
        missing = []  # not inline XBRL (older filings): no tags to look for statements with
        row["detail"] = "primary document is not inline XBRL"
    if missing:
        try:
            text = client.filing_document(f"{archive_url}/{accession}.txt").decode("utf-8", "replace")
            ex = find_statements_exhibit(primary, text)
        except Exception as e:  # retried next run: nothing is recorded for a failed request
            log(logger, "statements_document_failed", ticker=ticker, accession=accession, error=str(e)[:300])
            return {**row, "status": "failed"}
        if ex is None:
            row.update(status="not_found", detail=f"primary document has no {' or '.join(missing)}; no exhibit has it")
        else:
            path = RAW_DIR / f"{ticker}_{accession}_{ex['type'].lower()}.htm"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(ex["html"])
            row.update(status="exhibit", exhibit_type=ex["type"], local_path=str(path),
                       document_url=f"{archive_url}/{ex['filename']}",
                       sha256=hashlib.sha256(ex["html"].encode()).hexdigest(),
                       detail=f"primary document has no {' or '.join(missing)}")
            log(logger, "statements_in_exhibit", ticker=ticker, accession=accession, exhibit=ex["type"])
    upsert(con, "statements_documents", [row], ["accession"])
    return row
