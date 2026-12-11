"""Label template and loader: printed numbers in, full dollars out, incomplete rows rejected."""
import csv

import pytest

from src.evaluation.dataset import LABEL_COLUMNS, column_to_use, load_labels


def _write(tmp_path, rows):
    path = tmp_path / "labels.csv"
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LABEL_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


def test_printed_values_become_full_dollars_with_sign_rules(tmp_path):
    path = _write(tmp_path, [
        {"accession": "a", "metric": "revenue", "true_value_as_printed": "97,690", "true_unit_scale": "millions",
         "true_period_end": "2025-12-31", "true_period_months": "12", "verified": "yes"},
        # capex shown in parentheses is stored as the amount paid, like the pipeline does
        {"accession": "a", "metric": "capital_expenditures", "true_value_as_printed": "(9,041)",
         "true_unit_scale": "millions", "verified": "yes"},
        # a net loss keeps its sign
        {"accession": "a", "metric": "net_income", "true_value_as_printed": "(1,200)", "true_unit_scale": "Thousands",
         "verified": "yes"},
        {"accession": "a", "metric": "inventory", "not_reported": "yes", "verified": "yes"},
        {"accession": "a", "metric": "total_assets", "true_value_as_printed": "", "verified": ""},  # not verified yet
    ])
    labels = {l["metric"]: l for l in load_labels(path)}
    assert labels["revenue"]["true_value"] == 97_690_000_000 and labels["revenue"]["true_period_months"] == 12
    assert labels["capital_expenditures"]["true_value"] == 9_041_000_000
    assert labels["net_income"]["true_value"] == -1_200_000
    assert labels["inventory"]["not_reported"] and labels["inventory"]["true_value"] is None
    assert "total_assets" not in labels


def test_incomplete_verified_rows_are_rejected_with_line_numbers(tmp_path):
    path = _write(tmp_path, [
        {"accession": "a", "metric": "revenue", "true_value_as_printed": "", "verified": "yes"},
        {"accession": "a", "metric": "net_income", "true_value_as_printed": "100", "true_unit_scale": "lakh", "verified": "yes"},
        {"accession": "a", "metric": "inventory", "true_value_as_printed": "5", "not_reported": "yes",
         "true_unit_scale": "millions", "verified": "yes"},
    ])
    with pytest.raises(ValueError) as e:
        load_labels(path)
    msg = str(e.value)
    assert "line 2" in msg and "line 3" in msg and "line 4" in msg


def test_column_guidance_follows_definitions():
    assert column_to_use("operating_cash_flow", "10-Q", "2026-09-30", "Q3") == ("year to date ended 2026-09-30 (9 months)", 9)
    assert column_to_use("revenue", "10-Q", "2026-09-30", "Q3") == ("three months ended 2026-09-30", 3)
    assert column_to_use("total_assets", "10-K", "2025-12-31", "FY")[1] is None
    assert column_to_use("revenue", "10-K", "2025-12-31", "FY")[1] == 12


def test_template_has_one_row_per_metric_grouped_by_statement(con, tmp_path):
    from conftest import ACCESSION
    from src.config import CORE_METRICS
    from src.evaluation.dataset import write_template
    path = write_template(con, tmp_path / "t.csv", accessions=[ACCESSION])
    rows = list(csv.DictReader(path.open()))
    assert len(rows) == len(CORE_METRICS)  # support metrics are not labeled
    assert not {r['metric'] for r in rows} & {'stockholders_equity', 'total_liabilities_and_equity'}
    statements = [r["statement"] for r in rows]
    assert statements == sorted(statements, key=["income statement", "balance sheet", "cash flow statement"].index)
    assert all(r["definitions_version"] and r["true_value_as_printed"] == "" for r in rows)


def test_spreadsheet_formats_are_accepted(tmp_path):
    path = _write(tmp_path, [
        {"accession": "a", "metric": "revenue", "true_value_as_printed": "-9041", "true_unit_scale": "millions",
         "true_period_end": "12/31/25", "true_period_months": "12.0", "verified": "Yes"}])
    lab = load_labels(path)[0]
    assert (lab["true_period_end"], lab["true_period_months"], lab["true_value"]) == ("2025-12-31", 12, -9_041_000_000)


def test_agreement_between_two_labelers(tmp_path):
    from src.evaluation.agreement import compare_labels
    base = {"accession": "a", "true_unit_scale": "millions", "true_period_end": "2025-12-31"}
    a = _write(tmp_path, [{**base, "metric": "revenue", "true_value_as_printed": "97,690", "true_period_months": "12"},
                          {**base, "metric": "inventory", "not_reported": "yes"},
                          {**base, "metric": "net_income", "true_value_as_printed": "3,794", "true_period_months": "12"}])
    (tmp_path / "a.csv").write_text(a.read_text())
    b = _write(tmp_path, [{**base, "metric": "revenue", "true_value_as_printed": "97690", "true_period_months": "12.0"},
                          {**base, "metric": "inventory", "not_reported": "yes"},
                          {**base, "metric": "net_income", "true_value_as_printed": "3,855", "true_period_months": "12"}])
    # unverified rows are compared too: labelers fill these before anyone verifies
    r = compare_labels(tmp_path / "a.csv", b)
    assert r["rows_in_both"] == 3 and r["agreement_rate"] == round(2 / 3, 4)
    assert [d["metric"] for d in r["disagreements"]] == ["net_income"]


def test_evaluation_reports_how_many_labels_a_person_checked(con, fake_llm, tmp_path):
    import csv
    from conftest import ACCESSION
    from src.evaluation.dataset import LABEL_COLUMNS, load_labels
    from src.evaluation.metrics import label_metrics
    from src.extraction.structured_extractor import extract_all
    from src.reconciliation.reconciler import reconcile
    assert {"labeler", "human_checked"} <= set(LABEL_COLUMNS)
    path = tmp_path / "l.csv"
    rows = [dict(accession=ACCESSION, ticker="ACME", form_type="10-K", metric=m, true_value_as_printed=v,
                 true_unit_scale="millions", true_period_end="2025-12-31", true_period_months=12, verified="yes",
                 labeler="model-drafted", human_checked=h) for m, v, h in
            [("revenue", "97,690", "yes"), ("net_income", "7,130", "")]]
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LABEL_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    labels = load_labels(path)
    extract_all(con, fake_llm, "r", tickers=["ACME"])
    reconcile(con, "r")
    m = label_metrics(con, "r", labels)
    assert m["labeled_cases"] == 2 and m["labels_human_checked"] == 1
