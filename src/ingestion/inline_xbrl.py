"""Read the numeric facts tagged in a filing's inline XBRL, with the table row each one sits in.

Since 2019 to 2021 (phased by filer size), 10-K and 10-Q filings are inline XBRL: every number in the
financial statements carries the concept the company chose for it, a context (period and any
dimensions) and a unit. Company Facts only says "this filing reported concept X = value". The inline
tags also say *which printed line* carries concept X, which is what we need to check that the line
the model cited is the line the company tagged.

No network: this reads the HTML that ingest already downloaded.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from pathlib import Path

import pandas as pd

from lxml import etree

from src.extraction.filing_parser import clean_cells
from src.logging_utils import get_logger, log

logger = get_logger(__name__)

NS = {
    "ix": "http://www.xbrl.org/2013/inlineXBRL",
    "xbrli": "http://www.xbrl.org/2003/instance",
    "xbrldi": "http://xbrl.org/2006/xbrldi",
}
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
XHTML = "{http://www.w3.org/1999/xhtml}"

_WORDS = {"no": 0, "none": 0, "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
          "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}


class InlineXbrlError(ValueError):
    """The document is not inline XBRL, or is too broken to read."""


def parse_number(text: str, fmt: str | None) -> float | None:
    """Displayed text -> number, following the ixt transformation named in `format`.

    Covers the transformations used for amounts in 10-K/10-Q statements. Returns None for a format it
    does not know rather than guessing; those facts are counted and skipped, not mis-read.
    """
    fmt_local = (fmt or "").split(":")[-1].lower()
    t = (text or "").strip()
    if fmt_local == "fixed-zero" or (fmt_local.endswith("zerodash") and not re.search(r"\d", t)):
        return 0.0  # a dash printed for zero
    if fmt_local in ("numwordsen", "num-word-en"):
        return float(_WORDS[t.lower()]) if t.lower() in _WORDS else None
    if fmt_local in ("num-dot-decimal", "numdotdecimal", "numcommadot", "num-dot-decimal-apos", ""):
        cleaned = re.sub(r"[,\s' ]", "", t)
    elif fmt_local in ("num-comma-decimal", "numcommadecimal", "numdotcomma"):
        cleaned = re.sub(r"[.\s' ]", "", t).replace(",", ".")
    else:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?", cleaned):
        return None
    return float(cleaned)


def _contexts(root) -> dict[str, dict]:
    out = {}
    for ctx in root.iterfind(".//xbrli:context", NS):
        period = ctx.find("xbrli:period", NS)
        if period is None:
            continue
        instant = period.findtext("xbrli:instant", namespaces=NS)
        start = period.findtext("xbrli:startDate", namespaces=NS)
        end = period.findtext("xbrli:endDate", namespaces=NS)
        dimensional = ctx.find(".//xbrldi:explicitMember", NS) is not None or \
            ctx.find(".//xbrldi:typedMember", NS) is not None
        out[ctx.get("id")] = {
            "period_start": date.fromisoformat(start.strip()[:10]) if start else None,
            "period_end": date.fromisoformat((instant or end).strip()[:10]) if (instant or end) else None,
            "is_instant": instant is not None,
            "dimensional": dimensional,
        }
    return out


def _units(root) -> dict[str, str]:
    out = {}
    for u in root.iterfind(".//xbrli:unit", NS):
        measures = [m.text.strip() for m in u.iterfind(".//xbrli:measure", NS) if m.text]
        # 'iso4217:USD' -> 'USD'; per-share units become 'USD/shares'
        out[u.get("id")] = "/".join(m.split(":")[-1] for m in measures)
    return out


def _cell_text(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _row(tr) -> tuple[str | None, str]:
    """(label, text) of a table row. The label is the first cell with letters in it (the printed line item);
    the text is every cell joined with ' | ', cleaned the same way filing_parser flattens tables, so it can be
    compared with the row the model quoted."""
    cells = [" ".join(s.strip() for s in cell.itertext() if s.strip())
             for cell in tr if cell.tag in (f"{XHTML}td", f"{XHTML}th", "td", "th")]
    cells = clean_cells(cells)
    label = next((c for c in cells if re.search(r"[A-Za-z]", c)), None)
    return label, " | ".join(cells)


def parse_inline_facts(content: bytes | list[bytes]) -> list[dict]:
    """All numeric (ix:nonFraction) facts in the document, in document order.

    `content` can also be a document set: the primary document and an exhibit that is part of the same inline
    XBRL filing (statements filed as Exhibit 13). Contexts and units can sit in any document of the set, and
    tables are numbered through the set in order.

    Each fact: concept ('us-gaap:Revenues'), context_id, period_start, period_end, is_instant,
    dimensional, unit, value (scale and sign applied), decimals, row_label (None outside a table, e.g.
    hidden facts), row_text (the whole printed row), table_index (0-based order of the table in the document, None outside a table).
    """
    parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True)
    roots = []
    for doc in ([content] if isinstance(content, bytes) else content):
        try:
            root = etree.fromstring(doc, parser)
        except etree.XMLSyntaxError as e:  # recover=True rarely raises, but an empty or binary file can
            raise InlineXbrlError(str(e)) from e
        if root is not None:
            roots.append(root)
    if not any(r.find(".//ix:header", NS) is not None for r in roots):
        raise InlineXbrlError("no ix:header: not an inline XBRL document")

    contexts, units = {}, {}
    for root in roots:
        contexts.update(_contexts(root))
        units.update(_units(root))
    # keep the table elements referenced: lxml reuses the Python proxy (and its id) only while it is alive
    table_list = [t for root in roots for t in root.iter(f"{XHTML}table", "table")]
    tables = {id(t): i for i, t in enumerate(table_list)}
    rows: dict[int, tuple] = {}  # id(tr) -> (tr, label, text); holding tr keeps its id stable
    facts, skipped = [], 0
    elements = [el for root in roots for el in root.iterfind(".//ix:nonFraction", NS)]
    for seq, el in enumerate(elements):
        if el.get(XSI_NIL) == "true":
            continue
        ctx = contexts.get(el.get("contextRef"))
        number = parse_number(_cell_text(el), el.get("format"))
        if ctx is None or number is None:
            skipped += 1
            continue
        scale = int(el.get("scale") or 0)
        value = number * (10 ** scale) * (-1 if el.get("sign") == "-" else 1)
        tr = table = None
        for anc in el.iterancestors():
            if tr is None and anc.tag in (f"{XHTML}tr", "tr"):
                tr = anc
            if anc.tag in (f"{XHTML}table", "table"):
                table = anc
                break
        label = text = None
        if tr is not None:
            if id(tr) not in rows:
                rows[id(tr)] = (tr, *_row(tr))
            _, label, text = rows[id(tr)]
        facts.append({
            "fact_seq": seq,
            "concept": el.get("name"),
            "context_id": el.get("contextRef"),
            **ctx,
            "unit": units.get(el.get("unitRef"), el.get("unitRef")),
            "value": value,
            "decimals": el.get("decimals"),
            "row_label": label,
            "row_text": text,
            "table_index": tables.get(id(table)) if table is not None else None,
        })
    if skipped:  # unknown context or a number format this parser does not read: counted, not guessed
        log(logger, "inline_facts_skipped", count=skipped)
    return facts


INLINE_COLUMNS = ["accession", "fact_seq", "concept", "context_id", "period_start", "period_end", "is_instant",
                  "dimensional", "unit", "value", "decimals", "row_label", "row_text", "table_index"]


def store_inline_facts(con, accession: str, content: bytes | list[bytes], sha256: str | None = None) -> dict:
    """Parse one filing and replace its rows in inline_facts. Records the outcome in inline_parse_log.

    A document that is not inline XBRL (old filings, exhibits) is recorded as not_inline_xbrl, not as an error:
    reconciliation then has no tag evidence for it and falls back to its stricter review rules.
    """
    try:
        facts = parse_inline_facts(content)
        status, detail = "parsed", None
    except InlineXbrlError as e:
        facts, status, detail = [], "not_inline_xbrl", str(e)[:300]
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("DELETE FROM inline_facts WHERE accession = ?", [accession])
        if facts:
            # read by name in the SQL below (a DuckDB replacement scan; see db.upsert)
            _inline_stage = pd.DataFrame([{"accession": accession, **f} for f in facts], columns=INLINE_COLUMNS)  # noqa: F841
            con.execute(f"INSERT INTO inline_facts ({', '.join(INLINE_COLUMNS)}) "
                        f"SELECT {', '.join(INLINE_COLUMNS)} FROM _inline_stage")
        con.execute("DELETE FROM inline_parse_log WHERE accession = ?", [accession])
        con.execute("INSERT INTO inline_parse_log (accession, status, facts, detail, source_sha256) VALUES (?, ?, ?, ?, ?)",
                    [accession, status, len(facts), detail, sha256])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return {"accession": accession, "status": status, "facts": len(facts)}


def document_set_sha(primary_sha: str | None, exhibit_sha: str | None = None) -> str | None:
    """Fingerprint of what was parsed: the primary document, plus the statements exhibit when there is one."""
    if not exhibit_sha:
        return primary_sha
    return hashlib.sha256(f"{primary_sha}|{exhibit_sha}".encode()).hexdigest()


def load_inline_facts(con, tickers: list[str] | None = None, force: bool = False) -> dict:
    """(Re)build inline_facts from the raw documents already downloaded. No network.

    Incremental: a filing whose raw document hash matches its last successful parse is skipped, unless force.
    One unreadable file is logged as failed and the rest continue.
    """
    sql = """SELECT d.accession, d.local_path, d.sha256, l.status, l.source_sha256, s.local_path, s.sha256
             FROM raw_documents d JOIN filings f USING (accession)
             LEFT JOIN inline_parse_log l USING (accession)
             LEFT JOIN statements_documents s ON s.accession = d.accession AND s.status = 'exhibit'"""
    params: list = []
    if tickers:
        sql += f" WHERE f.ticker IN ({', '.join('?' * len(tickers))})"
        params = list(tickers)
    stats = {"parsed": 0, "not_inline_xbrl": 0, "failed": 0, "skipped_unchanged": 0, "facts": 0}
    for acc, path, sha, last_status, last_sha, ex_path, ex_sha in con.execute(sql, params).fetchall():
        if not force and last_status in ("parsed", "not_inline_xbrl") and last_sha and last_sha == document_set_sha(sha, ex_sha):
            stats["skipped_unchanged"] += 1
            continue
        try:
            content = Path(path).read_bytes()
            docs = [content] + ([Path(ex_path).read_bytes()] if ex_path else [])
            r = store_inline_facts(con, acc, docs, document_set_sha(hashlib.sha256(content).hexdigest(), ex_sha))
            stats[r["status"]] += 1
            stats["facts"] += r["facts"]
        except Exception as e:  # unreadable file: record it, keep going
            con.execute("DELETE FROM inline_parse_log WHERE accession = ?", [acc])
            con.execute("INSERT INTO inline_parse_log (accession, status, facts, detail) VALUES (?, 'failed', 0, ?)",
                        [acc, f"{type(e).__name__}: {e}"[:300]])
            stats["failed"] += 1
    return stats
