"""Earnings releases: the company's own press release for a filing's period, as a second source.

XBRL comes from the same filing the model reads, so agreeing with it shows the model read the filing correctly,
not that the number is right. A company announces its results earlier, in an 8-K under Item 2.02 ("Results of
Operations and Financial Condition"), with the press release as exhibit 99.1. That is a separate, unaudited
document. When it shows the same number as the filed statements, two documents agree; when it doesn't, the
number changed between the announcement and the filing, or one of the readings is wrong. Either is worth a look.

For each filing the model read, this finds the release (the first Item 2.02 8-K filed after the period ended and
no later than a week after the filing), keeps its press-release exhibit, and has the model read the same metrics
from it with the same definitions, rules and quotes. The comparison itself is code (src/validation/checks.py).
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone

from src.config import RAW_DIR
from src.db import upsert
from src.ingestion.statements_document import submission_documents
from src.logging_utils import get_logger, log

logger = get_logger(__name__)

AFTER_FILING = timedelta(days=7)  # some companies file the release and the 10-Q the same week


def _d(s) -> date | None:
    if isinstance(s, date):
        return s
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def find_release(submissions: dict, period_end: date, filing_date: date) -> dict | None:
    """The earnings release for a filing's period, from the company's submissions feed, or None."""
    block = submissions.get("filings", {}).get("recent", {})
    best = None
    for i, form in enumerate(block.get("form", [])):
        if form != "8-K" or "2.02" not in (block.get("items", [""] * (i + 1))[i] or "").split(","):
            continue
        filed = _d(block["filingDate"][i])
        if filed is None or not (period_end < filed <= filing_date + AFTER_FILING):
            continue
        cand = {"release_accession": block["accessionNumber"][i], "release_date": filed, "items": block["items"][i]}
        if best is None or (filed, cand["release_accession"]) < (best["release_date"], best["release_accession"]):
            best = cand
    return best


def press_release_exhibit(submission_text: str) -> dict | None:
    """The press release in an 8-K's full submission text: exhibit 99.1, else the first 99.x exhibit."""
    exhibits = [{"exhibit_type": d["type"], "filename": d["filename"], "description": d["description"], "html": d["html"]}
                for d in submission_documents(submission_text) if d["type"].startswith("EX-99")]
    exhibits.sort(key=lambda e: (e["exhibit_type"] != "EX-99.1", e["exhibit_type"]))
    return exhibits[0] if exhibits else None


def archive_url(cik: str, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}"


def find_releases(con, client, accessions: list[str], refresh: bool = False) -> dict:
    """Make sure each filing has an earnings_releases row: found (exhibit saved), none, or failed.

    A filing already looked up is skipped (refresh=True looks again). One submissions request per company."""
    stats = {"filings": 0, "found": 0, "none": 0, "failed": 0, "already_known": 0}
    if not accessions:
        return stats
    filings = con.execute(f"""
        SELECT f.accession, f.cik, f.ticker, f.period_end, f.filing_date, e.status
        FROM filings f LEFT JOIN earnings_releases e ON e.filing_accession = f.accession
        WHERE f.accession IN ({', '.join('?' * len(accessions))}) ORDER BY f.ticker, f.period_end""",
        accessions).fetchall()
    feeds: dict[str, dict] = {}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for acc, cik, ticker, period_end, filing_date, known in filings:
        stats["filings"] += 1
        if known in ("found", "none") and not refresh:
            stats["already_known"] += 1
            continue
        row = {"filing_accession": acc, "ticker": ticker, "cik": cik, "checked_at": now}
        try:
            if cik not in feeds:
                feeds[cik] = client.submissions(cik)
            rel = find_release(feeds[cik], period_end, filing_date)
            if rel is None:
                upsert(con, "earnings_releases", [{**row, "status": "none",
                       "detail": f"no Item 2.02 8-K filed between {period_end} and {filing_date + AFTER_FILING}"}],
                       ["filing_accession"])
                stats["none"] += 1
                continue
            base = archive_url(cik, rel["release_accession"])
            text = client.filing_document(f"{base}/{rel['release_accession']}.txt").decode("utf-8", "replace")
            ex = press_release_exhibit(text)
            if ex is None:
                upsert(con, "earnings_releases", [{**row, **rel, "status": "none",
                       "detail": "the Item 2.02 8-K has no exhibit 99"}], ["filing_accession"])
                stats["none"] += 1
                continue
            path = RAW_DIR / f"{ticker}_{rel['release_accession']}_{ex['exhibit_type'].lower()}.htm"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(ex["html"])
            upsert(con, "earnings_releases", [{
                **row, **rel, "status": "found", "exhibit_type": ex["exhibit_type"],
                "description": ex["description"] or None, "document_url": f"{base}/{ex['filename']}",
                "local_path": str(path), "sha256": hashlib.sha256(ex["html"].encode()).hexdigest(), "detail": None,
            }], ["filing_accession"])
            stats["found"] += 1
            log(logger, "earnings_release_found", ticker=ticker, filing=acc, release=rel["release_accession"])
        except Exception as e:  # one company's feed failing doesn't stop the others; it's retried next run
            upsert(con, "earnings_releases", [{**row, "status": "failed", "detail": f"{type(e).__name__}: {e}"[:300]}],
                   ["filing_accession"])
            stats["failed"] += 1
            log(logger, "earnings_release_failed", ticker=ticker, filing=acc, error=str(e)[:300])
    return stats
