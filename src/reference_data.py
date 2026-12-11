"""Load and validate the versioned reference data in reference_data/.

Reference data is everything the pipeline needs to *know* (what a metric means, which XBRL concepts
express it, which companies succeeded which, what a model costs). It lives in reviewed YAML files, not in
code, and each file carries a version that is stamped on the rows it produced.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

REFERENCE_DIR = Path(__file__).resolve().parents[1] / "reference_data"


class MetricDefinition(BaseModel):
    role: Literal["core", "support"] = "core"   # support metrics feed deterministic checks; not label-evaluated
    statement: Literal["income_statement", "balance_sheet", "cash_flow_statement"]
    period_type: Literal["instant", "duration"]
    sign: Literal["as_reported", "magnitude"] = "as_reported"
    interim_period: Literal["quarter", "year_to_date"] | None = None
    definition: str
    excludes: str | None = None
    labels: list[str] = Field(min_length=1)
    xbrl_concepts: list[str] = Field(min_length=1)       # mean exactly this metric
    fallback_concepts: list[str] = []                     # close but broader or narrower; always reviewed

    @model_validator(mode="after")
    def interim_period_matches_kind(self):
        if self.period_type == "duration" and not self.interim_period:
            raise ValueError("duration metrics need interim_period (quarter or year_to_date)")
        if self.period_type == "instant" and self.interim_period:
            raise ValueError("balance sheet (instant) metrics have no interim_period")
        return self


class MetricDefinitions(BaseModel):
    version: str
    changelog: list[str] = []
    metrics: dict[str, MetricDefinition] = Field(min_length=1)

    @field_validator("metrics")
    @classmethod
    def snake_case_names(cls, v: dict) -> dict:
        bad = [k for k in v if not k.replace("_", "").isalnum() or k != k.lower()]
        if bad:
            raise ValueError(f"metric names must be lower snake_case: {bad}")
        return v


class EntityLink(BaseModel):
    ticker: str
    predecessor_cik: str = Field(pattern=r"^\d{10}$")
    effective_date: date | None = None
    reason: str | None = None
    evidence: str
    status: Literal["proposed", "approved", "rejected"]


class EntityLinks(BaseModel):
    version: str
    links: list[EntityLink] = []


class ModelPrice(BaseModel):
    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)
    source: str | None = None


class ModelPrices(BaseModel):
    version: str
    prices: dict[str, ModelPrice] = {}


class IdentityTerm(BaseModel):
    """One term of a relationship: an extracted metric, or a line the company tagged (an ontology concept)."""
    metric: str | None = None
    concept: str | None = None
    sign: Literal[1, -1] = 1

    @model_validator(mode="after")
    def exactly_one_source(self):
        if (self.metric is None) == (self.concept is None):
            raise ValueError("a term names exactly one of metric or concept")
        return self


class IdentityRule(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str
    category: Literal["identity", "tie_out"] = "identity"
    kind: Literal["equality", "less_or_equal"]
    lhs: list[IdentityTerm] = Field(min_length=1)
    rhs: list[IdentityTerm] = Field(min_length=1)
    tolerance: float = Field(default=0.0, ge=0, le=0.05)  # extra relative slack; 0 = printed rounding only
    severity: Literal["error", "warn"]
    # Families of XBRL concepts that may sit between the two sides: regular expressions matched against the
    # concept's local name (the part after the prefix), for us-gaap and company extension concepts alike.
    explained_by: list[str] = []
    explained_by_exclude: str | None = None  # local names matching this never explain a gap
    # warn rules only: a gap below the company's clearly trivial amount is not chased (see materiality)
    ignore_clearly_trivial: bool = False

    @field_validator("explained_by")
    @classmethod
    def valid_patterns(cls, v: list[str]) -> list[str]:
        for p in v:
            re.compile(p)
        return v

    @property
    def terms(self) -> list[IdentityTerm]:
        return self.lhs + self.rhs

    @property
    def metrics(self) -> list[str]:
        return [t.metric for t in self.terms if t.metric]

    @property
    def concepts(self) -> list[str]:
        return [t.concept for t in self.terms if t.concept]

    @model_validator(mode="after")
    def checks_something_extracted(self):
        if self.explained_by and self.kind != "equality":
            raise ValueError(f"{self.name}: explained_by only applies to equality rules")
        if self.ignore_clearly_trivial and self.severity != "warn":
            raise ValueError(f"{self.name}: only a warn rule may ignore clearly trivial gaps")
        if not self.metrics:
            raise ValueError(f"{self.name}: a relationship needs at least one extracted metric")
        return self


class IdentityRules(BaseModel):
    version: str
    changelog: list[str] = []
    rules: list[IdentityRule] = []

    @model_validator(mode="after")
    def unique_names(self):
        names = [r.name for r in self.rules]
        if len(names) != len(set(names)):
            raise ValueError("relationship names must be unique")
        return self


class MetricRules(BaseModel):
    non_negative: bool = False
    cumulative: bool = False
    yoy_band: float = Field(default=1.0, gt=0)


class OntologyConcept(BaseModel):
    period_type: Literal["instant", "duration"]
    xbrl: list[str] = Field(min_length=1)


class MaterialityBenchmark(BaseModel):
    metric: str
    rate: float = Field(gt=0, lt=1)


class Materiality(BaseModel):
    benchmarks: list[MaterialityBenchmark] = Field(min_length=1)
    clearly_trivial: float = Field(gt=0, lt=1)


class PeriodChecks(BaseModel):
    quarterly_additivity: bool = True
    implied_fourth_quarter: bool = True
    cumulative_ytd_grows: bool = True
    comparatives: bool = True


class MappingPolicy(BaseModel):
    min_filings: int = Field(default=2, ge=1)


class Ontology(BaseModel):
    version: str
    changelog: list[str] = []
    metrics: dict[str, MetricRules]
    concepts: dict[str, OntologyConcept]
    relationships: list[IdentityRule]
    materiality: Materiality
    periods: PeriodChecks = PeriodChecks()
    mapping_policy: MappingPolicy = MappingPolicy()


class MappingOverride(BaseModel):
    ticker: str
    metric: str
    concept: str
    decision: Literal["accept", "reject"]
    note: str = ""


class CompanyMappings(BaseModel):
    version: str
    changelog: list[str] = []
    overrides: list[MappingOverride] = []


class PeerGroup(BaseModel):
    name: str
    sic: list[tuple[int, int]] = Field(min_length=1)

    @model_validator(mode="after")
    def ranges_are_ordered(self):
        bad = [r for r in self.sic if not (0 <= r[0] <= r[1] <= 9999)]
        if bad:
            raise ValueError(f"{self.name}: SIC ranges must be 4-digit [from, to] with from <= to: {bad}")
        return self


class PeerGroups(BaseModel):
    version: str
    changelog: list[str] = []
    groups: list[PeerGroup] = Field(min_length=1)


ALERT_RULE_NAMES = ("step_failed", "quality_failed", "data_issue", "stale_data", "cost_spike", "llm_failures",
                    "review_queue")


class CostSpike(BaseModel):
    min_usd: float = Field(ge=0)
    multiple_of_median: float = Field(gt=1)


class AlertRules(BaseModel):
    version: str
    changelog: list[str] = []
    lookback_days: int = Field(ge=1)
    stale_ingest_hours: float = Field(gt=0)
    cost_spike: CostSpike
    max_llm_failure_rate: float = Field(ge=0, le=1)
    enabled: list[Literal[ALERT_RULE_NAMES]] = list(ALERT_RULE_NAMES)


class AskQuestion(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    question: str
    kind: Literal["number", "ratio", "text", "unanswerable", "read_only", "uses_tool"]
    unit: Literal["usd", "count"] | None = None
    tolerance: float | None = Field(default=None, ge=0)
    expected_sql: str | None = None
    tool: str | None = None
    check_sql: str | None = None

    @model_validator(mode="after")
    def fields_for_kind(self):
        need = {"number": ["expected_sql", "unit"], "ratio": ["expected_sql"], "text": ["expected_sql"],
                "uses_tool": ["tool"], "read_only": ["check_sql"], "unanswerable": []}[self.kind]
        missing = [f for f in need if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.id}: kind {self.kind} needs {missing}")
        return self


class AskQuestions(BaseModel):
    version: str
    changelog: list[str] = []
    questions: list[AskQuestion] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self):
        ids = [q.id for q in self.questions]
        if len(ids) != len(set(ids)):
            raise ValueError("ask question ids must be unique")
        return self


class TickerSet(BaseModel):
    tickers: list[str] = Field(min_length=1)
    why: str

    @field_validator("tickers")
    @classmethod
    def upper_case(cls, v: list[str]) -> list[str]:
        return [t.upper() for t in v]


DevelopmentSet = TickerSet


class EvaluationSets(BaseModel):
    """development: the metric definitions were refined on these. Every other company is reported separately."""
    version: str
    changelog: list[str] = []
    development: TickerSet


class CompanyGroup(BaseModel):
    name: str
    tickers: list[str] = Field(min_length=1)


class CompanyList(BaseModel):
    version: str
    changelog: list[str] = []
    groups: list[CompanyGroup] = Field(min_length=1)

    @property
    def tickers(self) -> list[str]:
        return [t.upper() for g in self.groups for t in g.tickers]

    @model_validator(mode="after")
    def unique(self):
        seen = self.tickers
        dupes = sorted({t for t in seen if seen.count(t) > 1})
        if dupes:
            raise ValueError(f"tickers listed twice: {dupes}")
        return self


def _load(name: str, model: type[BaseModel], directory: Path | None = None):
    path = (directory or REFERENCE_DIR) / name
    return model.model_validate(yaml.safe_load(path.read_text()))


@lru_cache
def metric_definitions(directory: Path | None = None) -> MetricDefinitions:
    return _load("metrics.yaml", MetricDefinitions, directory)


@lru_cache
def entity_links(directory: Path | None = None) -> EntityLinks:
    return _load("entity_links.yaml", EntityLinks, directory)


@lru_cache
def model_prices(directory: Path | None = None) -> ModelPrices:
    return _load("model_prices.yaml", ModelPrices, directory)


@lru_cache
def ontology(directory: Path | None = None) -> Ontology:
    o = _load("ontology.yaml", Ontology, directory)
    known = set(metric_definitions(directory).metrics)
    used = set(o.metrics) | {b.metric for b in o.materiality.benchmarks} | {m for r in o.relationships for m in r.metrics}
    if used - known:
        raise ValueError(f"ontology.yaml uses metrics not in metrics.yaml: {sorted(used - known)}")
    missing = sorted({c for r in o.relationships for c in r.concepts} - set(o.concepts))
    if missing:
        raise ValueError(f"ontology.yaml relationships use undefined concepts: {missing}")
    names = [r.name for r in o.relationships]
    if len(names) != len(set(names)):
        raise ValueError("ontology.yaml relationship names must be unique")
    return o


def identity_rules(directory: Path | None = None) -> IdentityRules:
    """The ontology's relationships, versioned with the ontology."""
    o = ontology(directory)
    return IdentityRules(version=o.version, rules=o.relationships)


@lru_cache
def company_mappings(directory: Path | None = None) -> CompanyMappings:
    return _load("company_mappings.yaml", CompanyMappings, directory)


@lru_cache
def peer_groups(directory: Path | None = None) -> PeerGroups:
    return _load("peer_groups.yaml", PeerGroups, directory)


@lru_cache
def alert_rules(directory: Path | None = None) -> AlertRules:
    return _load("alert_rules.yaml", AlertRules, directory)


@lru_cache
def ask_questions(directory: Path | None = None) -> AskQuestions:
    return _load("ask_questions.yaml", AskQuestions, directory)


@lru_cache
def company_list(directory: Path | None = None) -> CompanyList:
    return _load("companies.yaml", CompanyList, directory)


@lru_cache
def evaluation_sets(directory: Path | None = None) -> EvaluationSets:
    return _load("evaluation_sets.yaml", EvaluationSets, directory)


def predecessor_ciks(ticker: str) -> tuple[str, ...]:
    """Approved predecessor CIKs for a ticker, from reference_data/entity_links.yaml."""
    return tuple(l.predecessor_cik for l in entity_links().links
                 if l.ticker.upper() == ticker.upper() and l.status == "approved")


def price_for(model: str | None) -> ModelPrice | None:
    """Price for a model name; the longest configured prefix wins, so dated model ids still match."""
    if not model:
        return None
    matches = [k for k in model_prices().prices if model.startswith(k)]
    return model_prices().prices[max(matches, key=len)] if matches else None


def content_hash(*parts: str) -> str:
    """Short, stable fingerprint of text, used to version prompts."""
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]
