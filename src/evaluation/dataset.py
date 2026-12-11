"""Hand-labeled evaluation set: a template to fill in from the filings, and a strict loader.

Workflow:
1. `python -m src.cli label-template` writes labels/labels_template.csv: one row per filing x metric in the
   LLM scope (100 rows by default), grouped by filing and statement, with the filing link, which statement and
   column the metric definition asks for, and the XBRL value as a hint for *finding* the line.
2. Open each filing and fill in, from the statement itself:
     true_value_as_printed  the number as shown, e.g. 97,690 or (9,041)
     true_unit_scale        ones | thousands | millions | billions | trillions, from the table header
     true_period_end / true_period_months   prefilled from the rules; correct them if the filing differs
     not_reported           yes when the statement has no line that meets the definition (leave value empty)
     verified               yes once you've checked the row
   Label from the filing, not from the hint: copying the XBRL value would only re-measure XBRL agreement.
3. Save as labels/labels.csv and run `python -m src.cli evaluate`.

The loader turns the printed number into full dollars with the same scale and sign rules as the pipeline
(reference_data/metrics.yaml), and rejects verified rows that are incomplete, listing them by line.
"""
from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

from src.config import CORE_METRICS, DEFINITIONS_VERSION, METRICS, ROOT
from src.ingestion.xbrl import ytd_months
from src.normalization.financial_normalizer import SCALE, apply_scale, apply_sign_convention, parse_number
from src.scope import llm_scope_accessions

LABEL_COLUMNS = [
    "accession", "ticker", "form_type", "fiscal_period", "metric", "statement", "column_to_use", "source_url",
    "xbrl_hint_millions",
    "true_value_as_printed", "true_unit_scale", "true_period_end", "true_period_months", "not_reported",
    "true_source_quote", "verified", "notes", "definitions_version",
    # provenance: who produced the label, and whether a person checked it against the filing
    "labeler", "label_confidence", "judgment_note", "human_checked", "second_labeler", "adjudicated_by",
    "adjudication_evidence",
]
LABEL_DIR = ROOT / "labels"
STATEMENT_ORDER = {"income_statement": 0, "balance_sheet": 1, "cash_flow_statement": 2}


def column_to_use(metric: str, form_type: str, period_end, fiscal_period: str | None) -> tuple[str, int | None]:
    """Which statement column the definition asks for, and its expected length in months."""
    m = METRICS[metric]
    if m["kind"] == "instant":
        return f"balance sheet as of {period_end}", None
    if form_type == "10-K":
        return f"fiscal year ended {period_end} (12 months)", 12
    if m["interim_period"] == "quarter":
        return f"three months ended {period_end}", 3
    months = ytd_months(fiscal_period)
    return (f"year to date ended {period_end} ({months} months)", months) if months else \
        (f"year to date ended {period_end}", None)


def write_template(con, path: Path | None = None, accessions: list[str] | None = None) -> Path:
    path = path or LABEL_DIR / "labels_template.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = con.execute("""
        SELECT f.accession, f.ticker, f.form_type, f.period_end, f.source_url, m.metric, x.value,
               (SELECT any_value(fiscal_period) FROM xbrl_facts WHERE accession = f.accession) AS fiscal_period
        FROM filings f
        CROSS JOIN (SELECT unnest(?) AS metric) m
        LEFT JOIN xbrl_facts x ON x.accession = f.accession AND x.metric = m.metric
        WHERE list_contains(?, f.accession)
    """, [CORE_METRICS, accessions if accessions is not None else llm_scope_accessions(con)]).fetchall()
    rows.sort(key=lambda r: (r[1], r[2], STATEMENT_ORDER[METRICS[r[5]]["statement"]], CORE_METRICS.index(r[5])))
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LABEL_COLUMNS)
        w.writeheader()
        for acc, ticker, form, period_end, url, metric, xv, fp in rows:
            column, months = column_to_use(metric, form, period_end, fp)
            w.writerow({
                "accession": acc, "ticker": ticker, "form_type": form, "fiscal_period": fp or "", "metric": metric,
                "statement": METRICS[metric]["statement"].replace("_", " "), "column_to_use": column,
                "source_url": url, "xbrl_hint_millions": "" if xv is None else round(xv / 1e6, 1),
                "true_period_end": period_end, "true_period_months": months or "",
                "definitions_version": DEFINITIONS_VERSION,
            })
    return path


def _date(v: str | None) -> str | None:
    """ISO date from what a spreadsheet may have saved: 2025-12-31, 12/31/2025 or 12/31/25."""
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(v)


def _int(v: str | None) -> int | None:
    v = (v or "").strip()
    return int(float(v)) if v else None  # spreadsheets may save 12 as 12.0


def _yes(v) -> bool:
    return (v or "").strip().lower() in ("yes", "y", "true", "1")


def load_labels(path: Path | None = None, require_verified: bool = True) -> list[dict]:
    """Verified rows only (or every row, for comparing labelers), with true_value in full dollars and the
    metric's sign convention."""
    path = path or LABEL_DIR / "labels.csv"
    if not path.exists():
        return []
    out, problems = [], []
    with path.open() as fh:
        for line, r in enumerate(csv.DictReader(fh), start=2):
            if require_verified and not _yes(r.get("verified")):
                continue
            metric, printed = r.get("metric"), (r.get("true_value_as_printed") or "").strip()
            scale = (r.get("true_unit_scale") or "").strip().lower() or None
            not_reported = _yes(r.get("not_reported"))
            if metric not in METRICS:
                problems.append(f"line {line}: unknown metric {metric!r}")
                continue
            if not_reported and printed:
                problems.append(f"line {line}: not_reported=yes but a value is filled in")
            if not not_reported and not printed:
                problems.append(f"line {line}: verified but no value and not_reported is not yes")
            true_value = None
            if printed and not not_reported:
                if scale not in SCALE or scale is None:
                    problems.append(f"line {line}: true_unit_scale must be ones, thousands, millions, billions or trillions")
                    continue
                try:
                    number, negative = parse_number(printed)
                except ValueError:
                    problems.append(f"line {line}: can't read number {printed!r}")
                    continue
                true_value = apply_sign_convention(apply_scale(number, scale, negative), METRICS[metric]["sign"])
            try:
                period_end, months = _date(r.get("true_period_end")), _int(r.get("true_period_months"))
            except ValueError:
                problems.append(f"line {line}: can't read period end {r.get('true_period_end')!r} or months")
                continue
            out.append({
                "accession": r["accession"], "ticker": r.get("ticker"), "form_type": r.get("form_type"),
                "metric": metric, "not_reported": not_reported, "true_value": true_value, "true_unit_scale": scale,
                "true_period_end": period_end, "true_period_months": months,
                "definitions_version": r.get("definitions_version"),
                "human_checked": _yes(r.get("human_checked")),
                "line": line,
            })
    if problems:
        raise ValueError("labels.csv has incomplete verified rows:\n" + "\n".join(problems))
    return out
