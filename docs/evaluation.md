# Evaluation

1. `python -m src.cli label-template` writes `labels/labels_template.csv`: one row per filing and metric in the LLM scope, grouped by filing and statement, with the filing link, the statement and column the definition asks for, and the XBRL value as a hint for finding the line.
2. From the filing itself (by a person, or by a labeler whose answers a person then checks), fill `true_value_as_printed` (e.g. `97,690` or `(9,041)`), `true_unit_scale`, check the prefilled period, or set `not_reported=yes`. Set `verified=yes` and save as `labels/labels.csv`. The loader applies the same scale and sign rules as the pipeline and rejects incomplete verified rows.
3. `python -m src.cli evaluate` writes `data/evaluation_report.json`.
4. To measure how reliable the labels are, have a second labeler fill the same template independently and compare: `python -m src.cli label-agreement labels/a.csv labels/b.csv`. The label file records who labeled each row and whether a person checked it (`human_checked`).

Reported metrics:
- **On verified labels:** case accuracy (found exactly when reported, with the right value and period), field detection, numeric, unit, period and citation accuracy; **error detection** recall and precision (were wrong extractions sent to review, and were reviewed rows actually wrong), with the list of errors and any missed ones, and how many of the scored labels a person checked (`labels_human_checked`).
- **Operational:** human review rate, XBRL agreement, quoted-row grounding rate (share of extracted values tied to the exact row the model quoted) with the full grounding breakdown, identity check results by status, extraction latency (avg and p95), LLM failure rate, tokens and cost per record by model.

## Scorecard

`python -m src.cli scorecard` measures the current results with no labels and no model calls, and saves them under `reports/` (each records the commit, definitions, ontology and models; the folder keeps the latest). It reports the development set (`reference_data/evaluation_sets.yaml`, the companies the definitions were refined on) and the validation set, every other company, side by side. The validation set is not a held-out test: checks and XBRL concept lists were adjusted after reviewing its results. The scorecard reports agreement with XBRL at printed precision and why the rest differ, tagged values the model missed, grounding, identities and tie-outs, period checks, the earnings-release cross-check, what went to review and how the findings were made, and the cost and time of the model calls behind those results.

A note on XBRL: the filing text and its XBRL come from the same filing, so agreement with XBRL is a cross-representation consistency check, not independent ground truth. It is reported separately from label-based accuracy.
