"""Which filings the LLM steps run on.

Ingest covers every configured company (SEC data is free). Claude steps cost money, so they run
on a smaller scope: a list of tickers and only their latest N filings per form type.
"""
from __future__ import annotations

from src.config import LLM_FILINGS_PER_FORM, LLM_TICKERS

_ALL = object()


def llm_scope_accessions(con, tickers=_ALL, per_form: int | None = None, limit: int | None = None) -> list[str]:
    """Accessions in LLM scope, ordered by ticker then form type.

    tickers: list of tickers, None for every company, or leave out to use LLM_TICKERS from config.
    per_form: latest N filings per ticker and form type (default LLM_FILINGS_PER_FORM).
    limit: cap on the number of filings, handy for a cheap first run.
    """
    tickers = LLM_TICKERS if tickers is _ALL else tickers
    per_form = per_form or LLM_FILINGS_PER_FORM
    sql = """
        SELECT accession FROM (
            SELECT accession, ticker, form_type,
                   row_number() OVER (PARTITION BY ticker, form_type ORDER BY filing_date DESC, accession DESC) AS rn
            FROM filings
        )
        WHERE rn <= ?
    """
    params: list = [per_form]
    if tickers is not None:
        sql += " AND list_contains(?, ticker)"
        params.append([t.upper() for t in tickers])
    sql += " ORDER BY ticker, form_type"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [r[0] for r in con.execute(sql, params).fetchall()]
