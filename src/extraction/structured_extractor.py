"""Claude structured extraction of financial metrics from filing text.

The LLM only reads and cites. Scaling, sign handling, period checks and comparisons
happen later in deterministic Python.
"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError

from src.config import DEFINITIONS_VERSION, METRICS
from src.db import upsert
from src.extraction.filing_parser import chunk_text, html_to_text, quote_in_text, select_statement_chunks
from src.extraction.schemas import ExtractionResult, extraction_tool_schema
from src.llm import LLM, tracked_call
from src.scope import _ALL, llm_scope_accessions
from src.logging_utils import get_logger, log
from src.normalization.financial_normalizer import apply_scale, apply_sign_convention
from src.reference_data import content_hash

logger = get_logger(__name__)

SYSTEM = """You extract financial statement values from SEC filing excerpts.
Rules:
- Only report a value you can see in the excerpts. If a metric is not present, set found=false.
- Report the number exactly as printed (no scaling). Put the table's scale in unit_scale
  (e.g. '(in millions)' -> millions). Parentheses mean negative: set is_negative=true.
- Use the column for the filing's own reporting period (the most recent period), not prior-year comparatives.
  In a 10-Q, use the column each definition names (three months ended, or year to date); never a trailing
  twelve months column.
- period_end is the date the column ends. period_months: 12 for annual, 3 for quarter, 6/9 for year-to-date.
  Balance sheet items have period_months=null.
- source_quote must be copied verbatim from the excerpt line containing the value; chunk_id is the [chunk N] it came from.
- confidence reflects how sure you are this is the right line, column and scale.
- Read the metric as the company presents it on the face of its statement: its own total line for the metric.
  Use a component line only when the statement shows no total for the metric.
- Use only a line whose label means the metric as defined below. Never add lines together or work a value out.
  If a line combines the metric with a different item, or is a broader or narrower total than the definition,
  set found=false rather than reporting it.
- Not every metric exists in every industry. If the statements have no line that matches a definition,
  set found=false rather than picking a lookalike. The company's industry is given with the excerpts.
Metric definitions:
""" + "\n".join(
    f"- {m} ({s['statement'].replace('_', ' ')}, {'point in time' if s['kind'] == 'instant' else 'period'}): "
    f"{s['definition']}"
    + {"quarter": " In a 10-Q: the three months ended column.",
       "year_to_date": " In a 10-Q: the year-to-date column (e.g. nine months ended for a third quarter).",
       None: ""}[s["interim_period"]]
    + f" Usual labels: {', '.join(s['synonyms'])}." + (f" Not: {s['excludes']}" if s['excludes'] else "")
    for m, s in METRICS.items())

# Room for the model's own reasoning (some models think by default) plus every metric with its quote.
# Only tokens actually used are billed.
EXTRACTION_MAX_TOKENS = 16000

# The prompt and the output schema together decide what the model does, so both go into its version.
PROMPT_VERSION = content_hash(SYSTEM, json.dumps(extraction_tool_schema(), sort_keys=True))


def build_prompt(filing: dict, chunks: list[dict]) -> str:
    industry = f" | Industry: {filing['industry']}" if filing.get("industry") else ""
    header = (f"Company: {filing['ticker']}{industry} | Form: {filing['form_type']} | "
              f"Reporting period end: {filing['period_end']}\n\n")
    body = "\n\n".join(f"[chunk {c['chunk_id']}]\n{c['text']}" for c in chunks)
    return header + body


def _read_metrics(con, llm: LLM, run_id: str, doc: dict, html: bytes | str, purpose: str = "extraction"):
    """Have the model read every metric from one document. Returns (result, response, text, chunks).
    doc: accession (of the document), ticker, form_type, period_end, industry, for the prompt header."""
    text = html_to_text(html)
    chunks = chunk_text(text)
    upsert(con, "filing_chunks",
           [{"accession": doc["accession"], **c} for c in chunks], ["accession", "chunk_id"])
    selected = select_statement_chunks(chunks)

    messages = [{"role": "user", "content": build_prompt(doc, selected)}]
    raw, resp = None, None
    for attempt in range(2):  # a model may answer in text instead of calling the tool; ask once more
        resp = tracked_call(
            con, llm, run_id, doc["accession"], purpose,
            max_tokens=EXTRACTION_MAX_TOKENS,
            system=SYSTEM,
            tools=[extraction_tool_schema()],
            tool_choice={"name": "record_financial_metrics"},
            messages=messages,
        )
        raw = resp.tool_input("record_financial_metrics")
        if raw is not None:
            break
        log(logger, "extraction_no_tool_call", accession=doc["accession"], attempt=attempt + 1,
            stop_reason=resp.stop_reason)
        messages = messages + [resp.as_message(),
                               {"role": "user", "content": "Record the metrics by calling record_financial_metrics."}]
    if raw is None:
        raise RuntimeError(f"model returned no structured output (stop_reason={resp.stop_reason})")
    try:
        result = ExtractionResult.model_validate(raw)
    except ValidationError as e:
        # fail the document rather than store nothing: it is retried on the next run instead of looking done
        log(logger, "extraction_schema_invalid", accession=doc["accession"], error=str(e)[:300])
        raise RuntimeError(f"structured output failed validation: {str(e)[:200]}") from e
    return result, resp, text, chunks


def extract_filing(con, llm: LLM, run_id: str, filing: dict, html: bytes | str) -> list[dict]:
    result, resp, text, chunks = _read_metrics(con, llm, run_id, filing, html)

    xbrl_tags = dict(con.execute(
        "SELECT metric, xbrl_tag FROM xbrl_facts WHERE accession = ?", [filing["accession"]]).fetchall())

    by_id = {c["chunk_id"]: c["text"] for c in chunks}
    rows, seen = [], set()
    for m in result.metrics:
        if m.metric in seen:
            continue
        seen.add(m.metric)
        value = apply_scale(m.value, m.unit_scale, m.is_negative) if m.found else None
        value = apply_sign_convention(value, METRICS[m.metric]["sign"])
        rows.append({
            "run_id": run_id, "accession": filing["accession"], "cik": filing["cik"],
            "ticker": filing["ticker"], "form_type": filing["form_type"], "metric": m.metric,
            "value": value, "raw_value": m.value, "unit_scale": m.unit_scale,
            "unit": (result.currency or "").upper() or None, "currency": result.currency, "period_end": m.period_end,
            "source_text": m.source_quote, "source_url": filing["source_url"], "chunk_id": m.chunk_id,
            "citation_found": quote_in_text(m.source_quote or "", text) if m.found else None,
            "citation_in_chunk": (quote_in_text(m.source_quote or "", by_id[m.chunk_id]) if m.chunk_id in by_id
                                  else False) if m.found else None,
            "xbrl_tag": xbrl_tags.get(m.metric), "confidence": m.confidence, "not_found": not m.found,
            "period_months": m.period_months,
            # lineage: which definitions, prompt and model produced this row
            "definitions_version": DEFINITIONS_VERSION, "prompt_version": PROMPT_VERSION,
            "provider": resp.provider or getattr(llm, "provider", None), "model": resp.model or getattr(llm, "model", None),
            "document_sha256": filing.get("document_sha256"),
        })
    lineage = {"document_sha256": filing.get("document_sha256"),
               "definitions_version": DEFINITIONS_VERSION, "prompt_version": PROMPT_VERSION,
               "provider": resp.provider or getattr(llm, "provider", None), "model": resp.model or getattr(llm, "model", None)}
    for r in rows:
        r["omitted"] = False
    # every metric gets a row: one the model left out is recorded as omitted (not found, no confidence), so a
    # gap is visible downstream instead of being an absent row
    for metric in METRICS:
        if metric not in seen:
            rows.append({
                "run_id": run_id, "accession": filing["accession"], "cik": filing["cik"], "ticker": filing["ticker"],
                "form_type": filing["form_type"], "metric": metric, "value": None, "raw_value": None,
                "unit_scale": None, "unit": (result.currency or "").upper() or None, "currency": result.currency,
                "period_end": None, "source_text": None, "source_url": filing["source_url"], "chunk_id": None,
                "citation_found": None, "citation_in_chunk": None,
                "xbrl_tag": xbrl_tags.get(metric), "confidence": None, "not_found": True, "period_months": None,
                **lineage, "omitted": True})
    upsert(con, "extracted_facts", rows, ["run_id", "accession", "metric"])
    log(logger, "filing_extracted", accession=filing["accession"], metrics=len(rows),
        omitted=sum(r["omitted"] for r in rows))
    return rows


def extraction_plan(con, llm: LLM, accessions: list[str], full_refresh: bool = False) -> tuple[list[str], list[str]]:
    """Split filings into (to_extract, already_done).

    A filing is done when an earlier run extracted every metric for it from the same reading: the same document
    (its hash; the statements exhibit when the statements are filed as one), prompt version, provider and model.
    The prompt version hashes everything the model sees, every metric's definition, labels, exclusions and
    period included, so a new metric, a reworded definition or a prompt edit makes the filing due again, and so
    does another model. A change in metrics.yaml the model doesn't see (the XBRL concepts a metric is checked
    against) changes only the checks: `recheck` applies it without reading any filing again. Each row still
    records the definitions version it was read with. The model
    matches by prefix because providers may return a dated id for the configured name.
    """
    if full_refresh or not accessions:
        return list(accessions), []
    provider, model = getattr(llm, "provider", None), getattr(llm, "model", None) or ""
    done = {a for (a,) in con.execute("""
        SELECT e.accession FROM extracted_facts e
        JOIN raw_documents r ON r.accession = e.accession
        LEFT JOIN statements_documents s ON s.accession = e.accession AND s.status = 'exhibit'
        WHERE list_contains(?, e.accession) AND e.prompt_version = ?
          AND e.provider IS NOT DISTINCT FROM ? AND starts_with(e.model, ?)
          AND e.document_sha256 IS NOT DISTINCT FROM coalesce(s.sha256, r.sha256)
        GROUP BY e.accession, e.run_id
        HAVING count(DISTINCT e.metric) >= ?
    """, [accessions, PROMPT_VERSION, provider, model, len(METRICS)]).fetchall()}
    return [a for a in accessions if a not in done], [a for a in accessions if a in done]


def extract_all(con, llm: LLM, run_id: str, tickers=_ALL, limit: int | None = None,
                full_refresh: bool = True, stats: dict | None = None) -> int:
    """Extract filings in LLM scope (see src/scope.py). One failed filing is logged, not fatal.

    full_refresh=False skips filings already extracted with the current lineage (extraction_plan); the CLI
    does that by default. Counts go into `stats` when given: filings, skipped_already_extracted, failed.
    """
    stats = stats if stats is not None else {}
    scope = llm_scope_accessions(con, tickers=tickers, limit=limit)
    accessions, done = extraction_plan(con, llm, scope, full_refresh)
    stats.update(filings=len(accessions), skipped_already_extracted=len(done), failed=0)
    if not scope:
        log(logger, "extraction_scope_empty", tickers=str(tickers))
    if not accessions:
        return 0
    filings = con.execute("""
        SELECT f.accession, f.cik, f.ticker, f.form_type, f.period_end,
               -- the statements document: the filing itself, or the exhibit that holds its statements
               coalesce(s.document_url, f.source_url), coalesce(s.local_path, r.local_path), coalesce(s.sha256, r.sha256),
               (SELECT any_value(c.sic_description) FROM companies c WHERE c.ticker = f.ticker) AS industry
        FROM filings f JOIN raw_documents r USING (accession)
        LEFT JOIN statements_documents s ON s.accession = f.accession AND s.status = 'exhibit'
        WHERE list_contains(?, f.accession)
        ORDER BY f.ticker, f.form_type
    """, [accessions]).fetchall()
    cols = ["accession", "cik", "ticker", "form_type", "period_end", "source_url", "local_path", "document_sha256",
            "industry"]
    n = 0
    for row in filings:
        filing = dict(zip(cols, row))
        try:
            n += len(extract_filing(con, llm, run_id, filing, Path(filing["local_path"]).read_bytes()))
        except Exception as e:
            stats["failed"] += 1
            log(logger, "extraction_failed", accession=filing["accession"], error=str(e)[:300])
    return n


# The release is read with the same definitions, rules and schema as the filing; only the header differs,
# telling the model which document it is and which column to use.
RELEASE_NOTE = ("earnings press release ({exhibit}) announcing the results that the company's {form} reports. "
                "Use the column for that {form}'s reporting period; for a 10-K that is the full fiscal year "
                "(twelve months), not the fourth quarter. Read the figures from the release's financial statement "
                "tables (GAAP, as reported), not from headlines, highlights or adjusted (non-GAAP) measures; if the "
                "release has no such table for a metric, read the GAAP figure stated in the text")
RELEASE_PROMPT_VERSION = content_hash(PROMPT_VERSION, RELEASE_NOTE)


def extract_release(con, llm: LLM, run_id: str, filing: dict, release: dict) -> list[dict]:
    """Read the metrics from a filing's earnings release into release_facts (one row per metric)."""
    doc = {"accession": release["release_accession"], "ticker": filing["ticker"], "industry": filing.get("industry"),
           "period_end": filing["period_end"],
           "form_type": RELEASE_NOTE.format(exhibit=release["exhibit_type"], form=filing["form_type"])}
    result, resp, text, chunks = _read_metrics(con, llm, run_id, doc, Path(release["local_path"]).read_bytes(),
                                               purpose="release_extraction")
    by_id = {c["chunk_id"]: c["text"] for c in chunks}
    lineage = {"run_id": run_id, "definitions_version": DEFINITIONS_VERSION, "prompt_version": RELEASE_PROMPT_VERSION,
               "provider": resp.provider or getattr(llm, "provider", None),
               "model": resp.model or getattr(llm, "model", None)}
    rows, seen = [], set()
    for m in result.metrics:
        if m.metric in seen:
            continue
        seen.add(m.metric)
        value = apply_scale(m.value, m.unit_scale, m.is_negative) if m.found else None
        rows.append({
            "filing_accession": filing["accession"], "release_accession": release["release_accession"],
            "ticker": filing["ticker"], "metric": m.metric,
            "value": apply_sign_convention(value, METRICS[m.metric]["sign"]), "raw_value": m.value,
            "unit_scale": m.unit_scale, "currency": result.currency, "period_end": m.period_end,
            "period_months": m.period_months, "source_text": m.source_quote, "chunk_id": m.chunk_id,
            "citation_found": quote_in_text(m.source_quote or "", text) if m.found else None,
            "citation_in_chunk": (quote_in_text(m.source_quote or "", by_id[m.chunk_id]) if m.chunk_id in by_id
                                  else False) if m.found else None,
            "confidence": m.confidence, "not_found": not m.found, "omitted": False,
            "document_url": release.get("document_url"), **lineage})
    blank = dict.fromkeys(rows[0] if rows else (), None)
    for metric in METRICS:
        if metric not in seen:
            rows.append({**blank, "filing_accession": filing["accession"], "release_accession": release["release_accession"],
                         "ticker": filing["ticker"], "metric": metric, "not_found": True, "omitted": True,
                         "document_url": release.get("document_url"), **lineage})
    con.execute("DELETE FROM release_facts WHERE filing_accession = ?", [filing["accession"]])
    upsert(con, "release_facts", rows, ["filing_accession", "metric"])
    log(logger, "release_extracted", filing=filing["accession"], release=release["release_accession"],
        found=sum(1 for r in rows if not r["not_found"]))
    return rows


def extract_releases(con, llm: LLM, run_id: str, accessions: list[str], full_refresh: bool = False,
                     stats: dict | None = None) -> int:
    """Read the earnings release of each filing that has one and isn't read yet with the current lineage."""
    stats = stats if stats is not None else {}
    stats.update(releases=0, skipped_already_extracted=0, failed=0)
    if not accessions:
        return 0
    provider, model = getattr(llm, "provider", None), getattr(llm, "model", None) or ""
    rows = con.execute(f"""
        SELECT f.accession, f.ticker, f.form_type, f.period_end,
               (SELECT any_value(c.sic_description) FROM companies c WHERE c.ticker = f.ticker) AS industry,
               e.release_accession, e.exhibit_type, e.local_path, e.document_url,
               (SELECT count(DISTINCT r.metric) FROM release_facts r
                WHERE r.filing_accession = f.accession AND r.release_accession = e.release_accession
                  AND r.prompt_version = ?
                  AND r.provider IS NOT DISTINCT FROM ? AND starts_with(r.model, ?)) AS done
        FROM filings f JOIN earnings_releases e ON e.filing_accession = f.accession AND e.status = 'found'
        WHERE f.accession IN ({', '.join('?' * len(accessions))}) ORDER BY f.ticker, f.period_end""",
        [RELEASE_PROMPT_VERSION, provider, model, *accessions]).fetchall()
    n = 0
    for acc, ticker, form, end, industry, rel_acc, exhibit, path, url, done in rows:
        stats["releases"] += 1
        if done >= len(METRICS) and not full_refresh:
            stats["skipped_already_extracted"] += 1
            continue
        try:
            n += len(extract_release(con, llm, run_id,
                                     {"accession": acc, "ticker": ticker, "form_type": form, "period_end": end,
                                      "industry": industry},
                                     {"release_accession": rel_acc, "exhibit_type": exhibit, "local_path": path,
                                      "document_url": url}))
        except Exception as e:
            stats["failed"] += 1
            log(logger, "release_extraction_failed", filing=acc, error=str(e)[:300])
    return n
