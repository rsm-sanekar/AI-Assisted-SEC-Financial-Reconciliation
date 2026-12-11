"""Restatement history of XBRL facts (slowly changing dimension, type 2).

Company Facts lists every time a filing reported a value: a 10-K reports this year and repeats last year as a
comparative, the next 10-K repeats it again, and so on. Usually the repeats agree. When a later filing reports
a different value for the same concept and period, the company restated or revised it.

For each business key (filer CIK, concept, unit, period start, period end) this keeps one row per version:

  value, first_accession     the value, and the filing that first reported it
  valid_from / valid_to      business time: when SEC received that filing, and when a later filing replaced the
                             value (open while current)
  last_accession             the latest filing that repeated the value
  is_current, change_type    original (first value seen) or revision
  detected_at                system time: when this pipeline first stored the version. With valid_from it tells
                             "restated in February" from "we noticed in March"
  removed_from_source_at     set if SEC no longer lists the version (a withdrawn filing), never deleted here

Only financial statement forms count. Proxy statements also tag a few concepts (net income in pay-versus-
performance tables) with rounded or differently defined amounts, which would otherwise look like restatements.
Only the concepts in metrics.yaml are tracked.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone

from src.config import METRICS
from src.db import upsert

FINANCIAL_FORMS = ("10-K", "10-Q", "10-K/A", "10-Q/A", "10-KT", "10-QT")
KEY = ["cik", "concept", "unit", "period_start", "period_end"]


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def tracked_concepts() -> list[str]:
    return sorted({t for m in METRICS.values() for t in m["tags"]})


def utc_naive(t: datetime) -> datetime:
    """System times are stored as naive UTC, the form DuckDB returns them in, so old and new rows compare
    cleanly. A datetime without a zone is taken to be UTC already (not the machine's local time)."""
    return t.replace(tzinfo=None) if t.tzinfo is None else t.astimezone(timezone.utc).replace(tzinfo=None)


def version_id(v: dict) -> str:
    ident = "|".join(str(v[k]) for k in KEY + ["first_accession"])
    return hashlib.sha1(ident.encode()).hexdigest()[:20]


def versions_from_facts(cik: str, company_facts: dict, concepts: list[str] | None = None) -> list[dict]:
    """All versions for a company, derived from the full list of observations in Company Facts."""
    us_gaap = company_facts.get("facts", {}).get("us-gaap", {})
    obs: dict[tuple, list] = {}
    for concept in concepts or tracked_concepts():
        for unit, facts in us_gaap.get(concept, {}).get("units", {}).items():
            for f in facts:
                if f.get("form") not in FINANCIAL_FORMS or f.get("val") is None or not f.get("filed"):
                    continue
                key = (cik, concept, unit, _d(f.get("start")), _d(f["end"]))
                obs.setdefault(key, []).append((_d(f["filed"]), f["accn"], float(f["val"])))
    out = []
    for key, seen in obs.items():
        seen.sort(key=lambda o: (o[0], o[1]))
        versions: list[dict] = []
        for filed, accn, val in seen:
            if versions and versions[-1]["value"] == val:
                versions[-1]["last_accession"] = accn
                versions[-1]["last_reported_filed"] = filed
                continue
            versions.append({"cik": key[0], "concept": key[1], "unit": key[2], "period_start": key[3],
                             "period_end": key[4], "value": val, "first_accession": accn, "valid_from": filed,
                             "last_accession": accn, "last_reported_filed": filed,
                             "change_type": "original" if not versions else "revision"})
        for i, v in enumerate(versions):
            v["version_id"] = version_id(v)
            v["valid_to"] = versions[i + 1]["valid_from"] if i + 1 < len(versions) else None
            v["is_current"] = i + 1 == len(versions)
            v["previous_value"] = versions[i - 1]["value"] if i else None
        out.extend(versions)
    return out


def merge_fact_history(con, cik: str, company_facts: dict, now: datetime | None = None) -> dict:
    """Merge a company's versions into xbrl_fact_history. Idempotent: running it again on the same Company
    Facts changes nothing. A version is identified by its key plus the filing that first reported it."""
    now = utc_naive(now or datetime.now(timezone.utc))
    incoming = versions_from_facts(cik, company_facts)
    # a revision is news only for a concept already tracked for this company: a concept newly added to the
    # definitions brings its whole past with it, which was not detected now
    known = {c for (c,) in con.execute("SELECT DISTINCT concept FROM xbrl_fact_history WHERE cik = ?", [cik]).fetchall()}
    first_load = not known
    existing = dict(con.execute(
        "SELECT version_id, detected_at FROM xbrl_fact_history WHERE cik = ? AND removed_from_source_at IS NULL",
        [cik]).fetchall())
    rows, new_revisions = [], []
    for v in incoming:
        detected = existing.pop(v["version_id"], None)
        if detected is None and v["change_type"] == "revision" and v["concept"] in known:
            new_revisions.append(v)
        rows.append({**v, "detected_at": detected or now, "removed_from_source_at": None})
    con.execute("BEGIN TRANSACTION")
    try:
        upsert(con, "xbrl_fact_history", rows, ["version_id"], atomic=False)
        # versions SEC no longer lists: keep them, marked, so history is never silently rewritten
        if existing:
            con.execute(f"""UPDATE xbrl_fact_history SET removed_from_source_at = ?, is_current = false
                            WHERE version_id IN ({', '.join('?' * len(existing))})""", [now, *existing])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return {"versions": len(rows), "new_revisions": new_revisions, "removed": len(existing), "first_load": first_load}


def raise_restatement_issues(con, ticker: str, revisions: list[dict], examples: int = 5) -> int:
    """One issue per restating filing (a filing that changes many values at once, as when a company adopts a
    new accounting standard, is one event for a person to look at), listing the first few changes."""
    from src.ingestion.filing_downloader import record_issue
    by_filing: dict[str, list[dict]] = {}
    for v in revisions:
        by_filing.setdefault(v["first_accession"], []).append(v)
    n = 0
    for accession, changes in by_filing.items():
        changes.sort(key=lambda v: (v["period_end"], v["concept"]), reverse=True)
        lines = []
        for v in changes[:examples]:
            period = f"{v['period_start']} to {v['period_end']}" if v["period_start"] else f"as of {v['period_end']}"
            lines.append(f"{v['concept']} {period}: {v['previous_value']:,.0f} -> {v['value']:,.0f}")
        more = f"; and {len(changes) - examples} more" if len(changes) > examples else ""
        n += record_issue(con, "restatement_detected", ticker, changes[0]["cik"],
                          f"{len(changes)} value(s) changed by {accession} filed {changes[0]['valid_from']}: "
                          + "; ".join(lines) + more, key_extra=accession)
    return n
