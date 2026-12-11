"""Throttled, retrying client for SEC EDGAR public APIs.

SEC fair-access rules: declare a User-Agent with contact info and stay under 10 requests/second.
https://www.sec.gov/search-filings/edgar-application-programming-interfaces
"""
from __future__ import annotations

import threading
import time

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.config import SEC_MIN_INTERVAL_SECONDS, SEC_USER_AGENT
from src.logging_utils import get_logger, log

logger = get_logger(__name__)


class SecRateLimited(Exception):
    pass


class SecClient:
    def __init__(self, user_agent: str | None = None, min_interval: float = SEC_MIN_INTERVAL_SECONDS):
        ua = user_agent or SEC_USER_AGENT
        if not ua or "@" not in ua:
            raise ValueError("Set SEC_USER_AGENT to 'Your Name your.email@example.com' (SEC requirement).")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": ua, "Accept-Encoding": "gzip, deflate"})
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last = 0.0

    def _throttle(self) -> None:
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    @retry(
        reraise=True,
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        retry=retry_if_exception_type((requests.ConnectionError, requests.Timeout, SecRateLimited)),
    )
    def get(self, url: str) -> requests.Response:
        self._throttle()
        resp = self.session.get(url, timeout=30)
        if resp.status_code in (429, 503):
            log(logger, "sec_rate_limited", url=url, status=resp.status_code)
            raise SecRateLimited(url)
        resp.raise_for_status()
        return resp

    def submissions(self, cik: str) -> dict:
        return self.get(f"https://data.sec.gov/submissions/CIK{cik}.json").json()

    def submissions_page(self, name: str) -> dict:
        """An older page of a company's filing history, e.g. 'CIK0000019617-submissions-001.json'."""
        return self.get(f"https://data.sec.gov/submissions/{name}").json()

    def company_facts(self, cik: str) -> dict:
        return self.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json").json()

    def filing_document(self, url: str) -> bytes:
        return self.get(url).content

    def company_tickers(self) -> dict:
        """SEC's official ticker -> CIK file: {"0": {"cik_str": 320193, "ticker": "AAPL", "title": ...}, ...}"""
        return self.get("https://www.sec.gov/files/company_tickers.json").json()


def ticker_to_cik(company_tickers: dict) -> dict[str, str]:
    """Map ticker -> 10-digit zero-padded CIK from SEC's company_tickers.json."""
    return {row["ticker"].upper(): str(row["cik_str"]).zfill(10) for row in company_tickers.values()}


def filing_url(cik: str, accession: str, primary_doc: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{primary_doc}"
