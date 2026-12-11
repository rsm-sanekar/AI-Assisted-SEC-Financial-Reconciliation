"""Pydantic schemas for LLM extraction output and the canonical financial fact."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from src.config import METRIC_NAMES

UnitScale = Literal["ones", "thousands", "millions", "billions", "trillions"]


class ExtractedMetric(BaseModel):
    """One metric as returned by Claude (raw, before deterministic normalization)."""
    metric: str
    found: bool
    value: float | None = Field(None, description="Number exactly as printed, without scale applied")
    unit_scale: UnitScale | None = None
    is_negative: bool = False
    period_end: date | None = None
    period_months: int | None = Field(None, description="3, 6, 9 or 12 for duration metrics; null for balance sheet")
    source_quote: str | None = Field(None, description="Verbatim line from the filing containing the value")
    chunk_id: int | None = None
    confidence: float = Field(0.0, ge=0, le=1)

    @field_validator("metric")
    @classmethod
    def known_metric(cls, v: str) -> str:
        if v not in METRIC_NAMES:
            raise ValueError(f"unknown metric {v}")
        return v


class ExtractionResult(BaseModel):
    company_name: str | None = None
    currency: str = "USD"
    metrics: list[ExtractedMetric]


def extraction_tool_schema() -> dict:
    """Tool definition (JSON Schema) the model must call, so output is always structured, whatever the provider."""
    return {
        "name": "record_financial_metrics",
        "description": "Record financial metrics found in the filing excerpts.",
        "parameters": {
            "type": "object",
            "properties": {
                "company_name": {"type": "string"},
                "currency": {"type": "string", "description": "ISO currency of the statements, e.g. USD"},
                "metrics": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "metric": {"type": "string", "enum": METRIC_NAMES},
                            "found": {"type": "boolean"},
                            "value": {"type": ["number", "null"],
                                      "description": "Number exactly as printed in the table (no scaling). Positive; use is_negative for parentheses."},
                            "unit_scale": {"type": ["string", "null"],
                                           "enum": ["ones", "thousands", "millions", "billions", "trillions", None],
                                           "description": "Scale stated in the table header, e.g. '(in millions)', or next to the number, e.g. '$4.4 trillion'"},
                            "is_negative": {"type": "boolean"},
                            "period_end": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
                            "period_months": {"type": ["integer", "null"]},
                            "source_quote": {"type": ["string", "null"],
                                             "description": "Copy the exact line from the excerpt that contains the value"},
                            "chunk_id": {"type": ["integer", "null"]},
                            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        },
                        "required": ["metric", "found", "confidence"],
                    },
                },
            },
            "required": ["metrics"],
        },
    }
