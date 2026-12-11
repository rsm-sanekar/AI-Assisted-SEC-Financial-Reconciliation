"""Overall materiality for a filing, from the company's own XBRL (ontology.yaml, materiality)."""
from __future__ import annotations

from src.reference_data import ontology


def filing_materiality(xbrl_values: dict[str, float]) -> float | None:
    """The smallest benchmark (rate x the company's own XBRL value), or None when none is tagged."""
    amounts = [b.rate * abs(xbrl_values[b.metric]) for b in ontology().materiality.benchmarks
               if xbrl_values.get(b.metric)]
    return min(amounts) if amounts else None
