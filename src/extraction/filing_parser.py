"""Turn a filing's HTML into plain text with table rows preserved, then chunk it.

Tables are flattened to 'cell | cell | cell' lines so financial statements stay readable
for the LLM and searchable for citation checks.
"""
from __future__ import annotations

import re

import warnings

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from src.config import METRICS

STATEMENT_HINTS = [
    "consolidated statements of operations", "consolidated statements of income",
    "consolidated balance sheets", "consolidated statements of cash flows",
    "condensed consolidated", "statement of financial condition",
]


def clean_cells(cells: list[str]) -> list[str]:
    """Drop empty and '$' cells. Many filings put a closing ')' or a '%' in its own table cell; attach it to
    the number before it instead of dropping it, so '( 115,948' stays '( 115,948 )' and the sign is clear."""
    out: list[str] = []
    for c in cells:
        if not c or c == "$":
            continue
        if c in (")", "%", ")%") and out:
            out[-1] = f"{out[-1]} {c}"
            continue
        out.append(c)
    return out


def html_to_text(html: bytes | str) -> str:
    # SEC filings are inline XBRL, i.e. XHTML with an XML declaration. Parsing them as HTML is what we want
    # (it keeps the visible text and tables), so BeautifulSoup's "XML parsed as HTML" warning is expected.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(html, "lxml")
    for t in soup(["script", "style"]):
        t.decompose()
    # hidden inline-XBRL header blocks are noise
    for t in soup.find_all(style=re.compile(r"display:\s*none", re.I)):
        t.decompose()
    for table in soup.find_all("table"):
        lines = []
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            cells = clean_cells(cells)
            if cells:
                lines.append(" | ".join(cells))
        table.replace_with(soup.new_string("\n" + "\n".join(lines) + "\n"))
    text = soup.get_text("\n")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def chunk_text(text: str, size: int = 6000, overlap: int = 500) -> list[dict]:
    chunks, start, i = [], 0, 0
    while start < len(text):
        end = min(len(text), start + size)
        chunks.append({"chunk_id": i, "char_start": start, "char_end": end, "text": text[start:end]})
        if end == len(text):
            break
        start, i = end - overlap, i + 1
    return chunks


def score_chunk(text: str) -> float:
    t = text.lower()
    score = sum(3 for h in STATEMENT_HINTS if h in t)
    for spec in METRICS.values():
        score += sum(1 for s in spec["synonyms"] if s in t)
    # financial statements are number-dense
    score += min(10, len(re.findall(r"\d{1,3}(?:,\d{3})+", text)) / 20)
    return score


def select_statement_chunks(chunks: list[dict], max_chars: int = 60000) -> list[dict]:
    ranked = sorted(chunks, key=lambda c: score_chunk(c["text"]), reverse=True)
    picked, total = [], 0
    for c in ranked:
        if total + len(c["text"]) > max_chars:
            continue
        picked.append(c)
        total += len(c["text"])
    return sorted(picked, key=lambda c: c["chunk_id"])


def normalize_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def quote_in_text(quote: str, text: str) -> bool:
    """Source traceability check: the cited quote must appear in the filing text."""
    q = normalize_ws(quote)
    return bool(q) and q in normalize_ws(text)
