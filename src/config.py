"""Project configuration: companies, metrics, XBRL tag mappings, thresholds."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from src.reference_data import company_list, metric_definitions, predecessor_ciks

load_dotenv()

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
RAW_DIR = DATA_DIR / "raw"
DB_PATH = Path(os.getenv("DB_PATH", DATA_DIR / "finrecon.duckdb"))

# SEC requires a descriptive User-Agent with contact info and <= 10 requests/second.
SEC_USER_AGENT = os.getenv("SEC_USER_AGENT", "")
SEC_MIN_INTERVAL_SECONDS = float(os.getenv("SEC_MIN_INTERVAL_SECONDS", "0.15"))

# Model-agnostic: any provider with an adapter in src/llm/providers. ANTHROPIC_MODEL kept for older .env files.
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "anthropic")
LLM_MODEL = os.getenv("LLM_MODEL") or os.getenv("ANTHROPIC_MODEL") or "claude-sonnet-5-5"
LLM_BASE_URL = os.getenv("LLM_BASE_URL") or None  # for openai_compatible servers (vLLM, Ollama, ...)
# Prices per model live in reference_data/model_prices.yaml. These optional overrides (USD per million
# tokens) win when set above 0, e.g. for a negotiated rate.
LLM_INPUT_COST_PER_MTOK = float(os.getenv("LLM_INPUT_COST_PER_MTOK", "0"))
LLM_OUTPUT_COST_PER_MTOK = float(os.getenv("LLM_OUTPUT_COST_PER_MTOK", "0"))

FORM_TYPES = ("10-K", "10-Q")
# Ingest scope: SEC data is free, so ingest every company with this many filings per form type.
FILINGS_PER_FORM = int(os.getenv("FILINGS_PER_FORM", "2"))


@dataclass(frozen=True)
class Company:
    ticker: str
    name: str = ""  # filled from SEC's ticker file when empty
    cik: str = ""   # 10-digit, zero padded; filled from SEC's ticker file when empty
    # older CIKs of the same business, used when the current entity hasn't filed enough yet
    predecessor_ciks: tuple[str, ...] = ()


# Default universe: reference_data/companies.yaml (versioned data, like the definitions). Any SEC filer works:
# `python -m src.cli ingest --tickers SNOW,UBER`. Names, CIKs and industry (SIC code) come from SEC data.
DEFAULT_TICKERS: list[str] = company_list().tickers

def companies_for(tickers: list[str]) -> list[Company]:
    """Companies for any tickers; predecessor CIKs come from approved links in reference_data/entity_links.yaml."""
    return [Company(t.upper(), predecessor_ciks=predecessor_ciks(t)) for t in tickers]


COMPANIES: list[Company] = companies_for(DEFAULT_TICKERS)


def _csv_list(value: str) -> list[str]:
    return [v.strip().upper() for v in value.split(",") if v.strip()]


# LLM scope: the model steps (extract, investigate) run on these tickers, and only on their latest N filings
# per form type (LLM_FILINGS_PER_FORM). Default ALL: every ingested company. Set a list, e.g.
# LLM_TICKERS=TSLA,AMZN, to try a few cheaply. Already-extracted filings are skipped either way.
# Second source: read each filing's earnings press release (8-K, Item 2.02) too, about one more model call per
# filing. EARNINGS_RELEASES=off skips it.
EARNINGS_RELEASES = os.getenv("EARNINGS_RELEASES", "on").strip().lower() not in ("off", "0", "false", "no")
_llm_tickers_env = os.getenv("LLM_TICKERS") or "ALL"
LLM_TICKERS: list[str] | None = None if _llm_tickers_env.strip().upper() == "ALL" else _csv_list(_llm_tickers_env)
LLM_FILINGS_PER_FORM = int(os.getenv("LLM_FILINGS_PER_FORM", "1"))
# Most flagged rows investigated per run (rules first, the agent for the rest): a cost guard, not a target.
INVESTIGATE_LIMIT = int(os.getenv("INVESTIGATE_LIMIT", "200"))

# Metric definitions live in reference_data/metrics.yaml (versioned, reviewed data). This dict is a
# read-only view of it for the rest of the code: kind = instant (balance sheet) or duration (period).
_DEFS = metric_definitions()
DEFINITIONS_VERSION = _DEFS.version
METRICS: dict[str, dict] = {
    name: {"kind": d.period_type, "statement": d.statement, "sign": d.sign, "interim_period": d.interim_period,
           "tags": d.xbrl_concepts + d.fallback_concepts, "exact_tags": d.xbrl_concepts, "synonyms": d.labels,
           "definition": d.definition, "excludes": d.excludes, "role": d.role}
    for name, d in _DEFS.metrics.items()
}
METRIC_NAMES = list(METRICS)
CORE_METRICS = [m for m, spec in METRICS.items() if spec["role"] == "core"]  # labeled and evaluated

# Lake (phase 6). LAKE_URI is s3://<bucket> (from `terraform -chdir=infra/lake output -raw lake_bucket`) or a
# local folder for a dry run. AWS credentials and region come from the usual AWS settings (AWS_PROFILE, e.g.
# fin-recon-pipeline, and its region); AWS_REGION overrides the region.
LAKE_URI = os.getenv("LAKE_URI", "").strip()
AWS_REGION = os.getenv("AWS_REGION") or None
GLUE_DATABASES = {"silver": os.getenv("GLUE_SILVER_DATABASE", "fin_recon_silver"),
                  "gold": os.getenv("GLUE_GOLD_DATABASE", "fin_recon_gold")}
ATHENA_WORKGROUP = os.getenv("ATHENA_WORKGROUP", "fin-recon")

# Alerts (phase 7). Email through AWS SNS: the topic from `terraform -chdir=infra/lake output -raw alerts_topic_arn`,
# published with the pipeline role (AWS_PROFILE). Slack is optional: an incoming-webhook URL, a secret for .env
# only. With neither, `monitor` records alerts and prints them.
ALERT_SNS_TOPIC_ARN = os.getenv("ALERT_SNS_TOPIC_ARN", "").strip() or None
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "").strip() or None

# Reconciliation thresholds (fractions, not percent)
# Only when a filing has no revenue or total assets to set materiality from (reconciler.classify):
MINOR_TOLERANCE = 0.01    # <= 1% minor difference
HIGH_SEVERITY = 0.05      # > 5% is high severity

# Human review triggers
REVIEW_MIN_CONFIDENCE = 0.85
# A model call that hasn't answered in this many seconds is abandoned (and retried up to 3 times), so one stuck
# request fails its document, which the next run picks up, instead of holding the whole run.
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "120"))
