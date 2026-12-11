"""Deterministic normalization: scale, sign, units, periods. No LLM arithmetic."""
from __future__ import annotations

from datetime import date

SCALE = {"ones": 1, None: 1, "thousands": 1_000, "millions": 1_000_000, "billions": 1_000_000_000,
         "trillions": 1_000_000_000_000}


def apply_scale(value: float | None, unit_scale: str | None, is_negative: bool = False) -> float | None:
    if value is None:
        return None
    if unit_scale not in SCALE:
        raise ValueError(f"unknown unit scale: {unit_scale}")
    v = abs(float(value)) * SCALE[unit_scale]
    return -v if is_negative else v


def apply_sign_convention(value: float | None, sign: str) -> float | None:
    """Put a value into the metric's defined sign convention (reference_data/metrics.yaml)."""
    if value is None or sign == "as_reported":
        return value
    if sign == "magnitude":
        return abs(value)
    raise ValueError(f"unknown sign convention: {sign}")


def parse_number(text: str) -> tuple[float, bool]:
    """'(1,234.5)' -> (1234.5, True). Used by tests and the evaluation loader."""
    t = text.strip().replace("$", "").replace(",", "").replace(" ", "")
    neg = t.startswith("(") and t.endswith(")") or t.startswith("-")
    t = t.strip("()").lstrip("-")
    return float(t), neg


def periods_match(llm_end: date | None, xbrl_end: date | None,
                  llm_months: int | None, xbrl_months: int | None, kind: str) -> bool:
    if llm_end is None or xbrl_end is None or llm_end != xbrl_end:
        return False
    if kind == "instant":
        return True
    if llm_months is None or xbrl_months is None:
        return False
    return abs(llm_months - xbrl_months) <= 1
