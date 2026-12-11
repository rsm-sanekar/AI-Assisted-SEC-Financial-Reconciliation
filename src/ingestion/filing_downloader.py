"""Ingest filing metadata, raw filing documents, and XBRL facts for any SEC filer, by ticker."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from src.config import COMPANIES, FILINGS_PER_FORM, FORM_TYPES, METRIC_NAMES, RAW_DIR, companies_for
from src.db import upsert
from src.ingestion.earnings_release import archive_url
from src.ingestion.fact_history import merge_fact_history, raise_restatement_issues
from src.ingestion.inline_xbrl import document_set_sha, store_inline_facts
from src.ingestion.sec_client import SecClient, filing_url, ticker_to_cik
from src.ingestion.statements_document import check_statements_document
from src.ingestion.xbrl import select_fact
from src.logging_utils import get_logger, log

logger = get_logger(__name__)


def _pick(block: dict, counts: dict, targets: dict, out: list, ticker: str = "") -> None:
    """Take the newest filings of each wanted form from one columnar block of the submissions JSON."""
    for i, form in enumerate(block.get("form", [])):
        if form in targets and counts[form] < targets[form]:
            report = block["reportDate"][i]
            if not report:  # no period end means we can't match XBRL facts to it
                log(logger, "filing_skipped_no_period", ticker=ticker, accession=block["accessionNumber"][i])
                continue
            counts[form] += 1
            out.append({
                "accession": block["accessionNumber"][i],
                "form_type": form,
                "filing_date": date.fromisoformat(block["filingDate"][i]),
                "period_end": date.fromisoformat(report),
                "primary_doc": block["primaryDocument"][i],
            })
        if all(counts[f] >= n for f, n in targets.items()):
            return


def latest_filings(submissions: dict, forms=FORM_TYPES, per_form: int = FILINGS_PER_FORM,
                   client: SecClient | None = None, ticker: str = "",
                   targets: dict[str, int] | None = None) -> list[dict]:
    """Newest filings of each form type: per_form of each, or the counts given in targets.

    The first submissions page only holds the most recent ~1,000 filings. Companies that file a lot
    (big banks issue thousands of note filings a year) can push older 10-Ks onto extra pages, so
    those pages are read too, oldest last, until every form type has enough filings.
    """
    targets = targets or {f: per_form for f in forms}
    out, counts = [], {f: 0 for f in targets}
    _pick(submissions["filings"]["recent"], counts, targets, out, ticker)
    if client is not None:
        for page in submissions["filings"].get("files", []):
            if all(counts[f] >= n for f, n in targets.items()):
                break
            _pick(client.submissions_page(page["name"]), counts, targets, out, ticker)
    return out


def resolve_ciks(client: SecClient, companies=COMPANIES) -> list:
    """Fill in missing CIKs from SEC's ticker file. Companies that can't be resolved are skipped with a log line."""
    if all(c.cik and c.name for c in companies):
        return list(companies)
    path = RAW_DIR / "company_tickers.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    if not data or any(not c.cik and c.ticker.upper() not in ticker_to_cik(data) for c in companies):
        data = client.company_tickers()  # first run, or a ticker newer than the cached file
        path.write_text(json.dumps(data))
    mapping = ticker_to_cik(data)
    names = {row["ticker"].upper(): row["title"] for row in data.values()}
    out = []
    for c in companies:
        cik = c.cik or mapping.get(c.ticker.upper())
        if not cik:
            log(logger, "cik_not_found", ticker=c.ticker)
            continue
        out.append(replace(c, cik=cik, name=c.name or names.get(c.ticker.upper(), c.ticker)))
    return out


def history_start(submissions: dict | None) -> date | None:
    """Earliest filing date in a company's SEC history (first page plus the ranges of older pages)."""
    if not submissions:
        return None
    dates = list(submissions["filings"]["recent"].get("filingDate", []))
    dates += [p.get("filingFrom") for p in submissions["filings"].get("files", []) if p.get("filingFrom")]
    return min((date.fromisoformat(d) for d in dates if d), default=None)


def looks_like_successor(start: date | None, have: dict, per_form: int, today: date | None = None,
                         recent_days: int = 730) -> bool:
    """True when filings are missing and the entity's history is younger than about two years."""
    today = today or date.today()
    return bool(start) and (today - start).days <= recent_days and any(n < per_form for n in have.values())


def record_issue(con, issue_type: str, ticker: str, cik: str, detail: str, key_extra: str = "") -> int:
    """Raise an issue for a person once. key_extra separates several issues of one type for one company."""
    issue_id = hashlib.sha1(f"{issue_type}|{ticker}|{cik}{'|' + key_extra if key_extra else ''}".encode()).hexdigest()[:16]
    if con.execute("SELECT 1 FROM data_issues WHERE issue_id = ?", [issue_id]).fetchone():
        return 0  # already raised; keep its status (a person may have closed it)
    con.execute("INSERT INTO data_issues (issue_id, issue_type, ticker, cik, detail) VALUES (?, ?, ?, ?, ?)",
                [issue_id, issue_type, ticker, cik, detail])
    log(logger, issue_type, ticker=ticker, cik=cik, detail=detail)
    return 1


def facts_path(ticker: str, cik: str):
    return RAW_DIR / f"{ticker}_{cik}_companyfacts.json"


# Forms whose XBRL can add or change facts. Only 10-K and 10-Q are ingested as filings, but an amendment
# (10-K/A, 10-Q/A) can restate values, so it is a reason to refresh Company Facts.
XBRL_FORMS = ("10-K", "10-Q", "10-K/A", "10-Q/A")
MODES = ("incremental", "backfill", "full_refresh")


def _rows(block: dict):
    for i, form in enumerate(block.get("form", [])):
        yield {"accession": block["accessionNumber"][i], "form_type": form,
               "filing_date": date.fromisoformat(block["filingDate"][i]),
               "report": block["reportDate"][i], "primary_doc": block["primaryDocument"][i]}


def filings_since(submissions: dict, since: date, forms=FORM_TYPES, client: SecClient | None = None,
                  ticker: str = "") -> list[dict]:
    """Every filing of `forms` filed on or after `since`, newest first. Older history pages are read only if
    their date range reaches back past `since`."""
    blocks = [submissions["filings"]["recent"]]
    if client is not None:
        for page in submissions["filings"].get("files", []):
            if page.get("filingTo") and date.fromisoformat(page["filingTo"]) < since:
                continue
            blocks.append(client.submissions_page(page["name"]))
    out = []
    for block in blocks:
        for r in _rows(block):
            if r["form_type"] in forms and r["filing_date"] >= since:
                if not r["report"]:
                    log(logger, "filing_skipped_no_period", ticker=ticker, accession=r["accession"])
                    continue
                out.append({"accession": r["accession"], "form_type": r["form_type"], "filing_date": r["filing_date"],
                            "period_end": date.fromisoformat(r["report"]), "primary_doc": r["primary_doc"]})
    return sorted(out, key=lambda f: f["filing_date"], reverse=True)


def newest_xbrl_filing_date(submissions: dict) -> date | None:
    """Watermark: the newest filing date among forms that carry financial XBRL (amendments included)."""
    dates = [r["filing_date"] for r in _rows(submissions["filings"]["recent"]) if r["form_type"] in XBRL_FORMS]
    return max(dates, default=None)


def ingest_state(con, ticker: str) -> dict | None:
    r = con.execute("SELECT watermark_filing_date, last_mode, last_checked_at FROM ingest_state WHERE ticker = ?",
                    [ticker]).fetchone()
    return {"watermark": r[0], "last_mode": r[1], "last_checked_at": r[2]} if r else None


def select_xbrl_facts(con, ticker: str, facts_by_cik: dict[str, dict]) -> int:
    """(Re)select the XBRL value for every metric of every ingested filing of a company, from Company Facts.

    Runs for all of the company's filings, not only new ones, so a metric added to metrics.yaml, or a changed
    concept list, reaches filings ingested earlier. Values are matched by accession, so each filing keeps the
    value as it was filed, even if a later filing restated it.
    """
    filings = con.execute("SELECT accession, cik, form_type, period_end FROM filings WHERE ticker = ?",
                          [ticker]).fetchall()
    rows = []
    for acc, filer_cik, form, period_end in filings:
        facts = facts_by_cik.get(filer_cik)
        if facts is None:
            continue
        for metric in METRIC_NAMES:
            fact = select_fact(facts, metric, acc, period_end, form)
            if fact:
                rows.append({
                    "cik": filer_cik, "accession": acc, "metric": metric, "xbrl_tag": fact["xbrl_tag"], "unit": fact["unit"],
                    "value": fact["value"], "period_start": fact["period_start"], "period_end": fact["period_end"],
                    "fiscal_year": fact["fiscal_year"], "fiscal_period": fact["fiscal_period"], "form_type": fact["form_type"],
                })
    covered = [a for a, c, _, _ in filings if c in facts_by_cik]
    if covered:
        # a concept that disappeared from the definitions must not leave a stale fact behind
        con.execute(f"DELETE FROM xbrl_facts WHERE accession IN ({', '.join('?' * len(covered))})", covered)
    return upsert(con, "xbrl_facts", rows, ["accession", "metric"])


def ingest_company(con, client: SecClient, co, stats: dict, per_form: int = FILINGS_PER_FORM,
                   mode: str = "incremental", since: date | None = None) -> None:
    """Bring one company up to date.

    incremental  (default) only filings filed since the company's watermark. A company seen for the first time
                 gets the initial window: the latest `per_form` of each form, topped up from predecessor CIKs
                 when the current entity has too few (it was reorganized under a new CIK, like Exxon in 2026).
    backfill     every 10-K and 10-Q filed on or after `since`, from the current and predecessor CIKs.
    full_refresh the initial window again, whatever the watermark says.
    Company Facts is downloaded only when there is something new to read from it (a new 10-K, 10-Q or an
    amendment since the watermark), or in backfill / full refresh mode.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "backfill" and since is None:
        raise ValueError("backfill needs a since date")
    state = ingest_state(con, co.ticker)
    subs = client.submissions(co.cik)
    upsert(con, "companies", [{"cik": co.cik, "ticker": co.ticker, "name": co.name,
                               "sic": str(subs.get("sic") or "") or None,
                               "sic_description": subs.get("sicDescription") or None}], ["cik"])
    watermark = newest_xbrl_filing_date(subs)
    have = {a for (a,) in con.execute("SELECT accession FROM filings WHERE ticker = ?", [co.ticker]).fetchall()}
    initial = mode == "full_refresh" or (mode == "incremental" and state is None)

    if mode == "incremental" and not initial:
        if watermark is None or (state["watermark"] and watermark <= state["watermark"]):
            _save_state(con, co, state["watermark"] or watermark, mode, 0)
            stats["unchanged_companies"] = stats.get("unchanged_companies", 0) + 1
            return  # nothing filed since the last check: no downloads at all
        if state["watermark"] is None:
            initial = True  # checked before, but nothing with XBRL had been filed yet
        else:
            since = state["watermark"]

    facts_by_cik: dict[str, dict] = {}
    new = 0
    ciks = (co.cik, *co.predecessor_ciks) if (initial or mode == "backfill") else (co.cik,)
    counts = {f: 0 for f in FORM_TYPES}
    for filer_cik in ciks:
        filer_subs = subs if filer_cik == co.cik else client.submissions(filer_cik)
        if initial:
            need = {f: per_form - counts[f] for f in FORM_TYPES if counts[f] < per_form}
            if not need:
                break
            picked = latest_filings(filer_subs, client=client, ticker=co.ticker, targets=need)
        else:
            picked = filings_since(filer_subs, since, client=client, ticker=co.ticker)
        facts_by_cik[filer_cik] = client.company_facts(filer_cik)
        facts_path(co.ticker, filer_cik).write_text(json.dumps(facts_by_cik[filer_cik]))
        _update_history(con, co.ticker, filer_cik, facts_by_cik[filer_cik], stats)
        for f in picked:
            counts[f["form_type"]] += 1
            if f["accession"] in have and not initial:
                continue
            new += f["accession"] not in have
            _ingest_filing(con, client, co, filer_cik, f, stats)
    stats["new_filings"] = stats.get("new_filings", 0) + new
    stats["xbrl_facts"] += select_xbrl_facts(con, co.ticker, facts_by_cik)
    _save_state(con, co, watermark, mode, new)

    if initial and any(n < per_form for n in counts.values()):
        log(logger, "fewer_filings_than_requested", ticker=co.ticker, found=str(counts), wanted=per_form)
        start = history_start(subs)
        if not co.predecessor_ciks and looks_like_successor(start, counts, per_form):
            # a short, recent filing history often means a reorganization under a new CIK; a person
            # confirms the predecessor and adds it to reference_data/entity_links.yaml
            stats["data_issues"] = stats.get("data_issues", 0) + record_issue(
                con, "possible_successor_entity", co.ticker, co.cik,
                f"filing history starts {start}; found {counts}, wanted {per_form} per form")


def _update_history(con, ticker: str, cik: str, facts: dict, stats: dict) -> None:
    """Merge the restatement history; alert on revisions found after the company's history was first loaded."""
    h = merge_fact_history(con, cik, facts)
    stats["new_revisions"] = stats.get("new_revisions", 0) + len(h["new_revisions"])
    if h["new_revisions"]:
        stats["data_issues"] = stats.get("data_issues", 0) + raise_restatement_issues(con, ticker, h["new_revisions"])


def _save_state(con, co, watermark: date | None, mode: str, new: int) -> None:
    upsert(con, "ingest_state", [{"ticker": co.ticker, "cik": co.cik, "watermark_filing_date": watermark,
                                  "last_mode": mode, "last_new_filings": new,
                                  "last_checked_at": datetime.now(timezone.utc)}], ["ticker"])


def _ingest_filing(con, client: SecClient, co, filer_cik: str, f: dict, stats: dict) -> None:
    url = filing_url(filer_cik, f["accession"], f["primary_doc"])
    upsert(con, "filings", [{**f, "cik": filer_cik, "ticker": co.ticker, "source_url": url}], ["accession"])
    stats["filings"] += 1

    path = RAW_DIR / f"{co.ticker}_{f['accession']}.htm"
    if not path.exists():
        path.write_bytes(client.filing_document(url))
        stats["downloaded"] = stats.get("downloaded", 0) + 1
    content = path.read_bytes()
    sha = hashlib.sha256(content).hexdigest()
    upsert(con, "raw_documents", [{
        "accession": f["accession"], "local_path": str(path), "byte_size": len(content), "sha256": sha,
    }], ["accession"])
    stats["documents"] += 1
    _statements_and_facts(con, client, co.ticker, filer_cik, f["accession"], content, sha, stats)
    log(logger, "filing_ingested", ticker=co.ticker, accession=f["accession"], form=f["form_type"], filer_cik=filer_cik)


def _statements_and_facts(con, client, ticker: str, cik: str, accession: str, content: bytes, sha: str,
                          stats: dict) -> None:
    """Find where the filing's statements are (this document, or an exhibit such as Exhibit 13) and parse the
    tagged facts of that document set; unchanged documents keep their parsed facts."""
    where = check_statements_document(con, client, ticker, cik, accession, content, sha, archive_url(cik, accession))
    docs, set_sha = [content], sha
    if where["status"] == "exhibit":
        docs.append(Path(where["local_path"]).read_bytes())
        set_sha = document_set_sha(sha, where["sha256"])
        stats["statements_in_exhibit"] = stats.get("statements_in_exhibit", 0) + 1
    last = con.execute("SELECT source_sha256 FROM inline_parse_log WHERE accession = ? AND status <> 'failed'",
                       [accession]).fetchone()
    if not last or last[0] != set_sha:
        stats["inline_facts"] = stats.get("inline_facts", 0) + store_inline_facts(con, accession, docs, set_sha)["facts"]


def check_ingested_statements(con, client, tickers: list[str], stats: dict) -> None:
    """Filings ingested before the statements check existed (or whose document changed) get it now. Reads the
    saved documents; the SEC is asked for the full submission only when a document lacks its statements."""
    if not tickers:
        return
    rows = con.execute(f"""
        SELECT f.ticker, f.cik, f.accession, r.local_path, r.sha256
        FROM filings f JOIN raw_documents r USING (accession)
        LEFT JOIN statements_documents s ON s.accession = f.accession AND s.primary_sha256 = r.sha256
        WHERE s.accession IS NULL AND f.ticker IN ({', '.join('?' * len(tickers))})""", list(tickers)).fetchall()
    for ticker, cik, accession, path, sha in rows:
        try:
            _statements_and_facts(con, client, ticker, cik, accession, Path(path).read_bytes(), sha, stats)
            stats["statements_checked"] = stats.get("statements_checked", 0) + 1
        except Exception as e:  # one unreadable document doesn't stop the rest; it is tried again next run
            log(logger, "statements_check_failed", ticker=ticker, accession=accession, error=str(e)[:300])


def ingest(con, client: SecClient | None = None, companies=COMPANIES, tickers: list[str] | None = None,
           mode: str = "incremental", since: date | None = None) -> dict:
    """Ingest companies (default list, or any tickers given). One company failing is logged and skipped."""
    client = client or SecClient()
    if tickers:
        companies = companies_for(tickers)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    stats = {"mode": mode, "companies": 0, "new_filings": 0, "unchanged_companies": 0, "filings": 0,
             "documents": 0, "downloaded": 0, "xbrl_facts": 0, "failed_companies": []}
    done = []
    for co in resolve_ciks(client, companies):
        try:
            ingest_company(con, client, co, stats, mode=mode, since=since)
            stats["companies"] += 1
            done.append(co.ticker)
        except Exception as e:  # keep going: one bad company shouldn't stop the others
            log(logger, "company_ingest_failed", ticker=co.ticker, error=str(e)[:300])
            stats["failed_companies"].append(co.ticker)
    check_ingested_statements(con, client, done, stats)
    return stats


def reselect_xbrl_facts(con, tickers: list[str] | None = None) -> dict:
    """Offline: re-select XBRL facts for ingested filings, and merge the restatement history, from the Company
    Facts files already on disk. Use after changing metrics.yaml (a new metric, a different concept list);
    no SEC requests."""
    sql = "SELECT DISTINCT f.ticker, f.cik FROM filings f"
    params: list = []
    if tickers:
        sql += f" WHERE f.ticker IN ({', '.join('?' * len(tickers))})"
        params = list(tickers)
    by_ticker: dict[str, dict[str, dict]] = {}
    missing = []
    for ticker, cik in con.execute(sql, params).fetchall():
        path = facts_path(ticker, cik)
        if path.exists():
            by_ticker.setdefault(ticker, {})[cik] = json.loads(path.read_text())
        else:
            missing.append(f"{ticker}:{cik}")
    stats: dict = {}
    facts = 0
    for ticker, by_cik in by_ticker.items():
        facts += select_xbrl_facts(con, ticker, by_cik)
        for cik, company_facts in by_cik.items():
            _update_history(con, ticker, cik, company_facts, stats)
    return {"companies": len(by_ticker), "xbrl_facts": facts, "new_revisions": stats.get("new_revisions", 0),
            "data_issues": stats.get("data_issues", 0), "missing_companyfacts_files": missing}
