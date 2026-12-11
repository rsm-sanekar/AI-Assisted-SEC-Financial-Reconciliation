# Design and operation

The details behind the [README](../README.md): what each step does, the rules it applies, and how to run it.

## Scope

Two scopes, because SEC data is free and LLM calls are not:

- **Ingest (any SEC filer):** by default 70 large US companies across technology, consumer, industrials, healthcare, financials, insurance, real estate, utilities, energy and media (`reference_data/companies.yaml`), with the 2 latest 10-Ks and 2 latest 10-Qs each (`FILINGS_PER_FORM=2`), about 280 filings plus XBRL facts. Any other company works the same way: `python -m src.cli ingest --tickers SNOW,UBER`. Names and CIKs come from SEC's ticker file, and the industry (SIC code and description) from each company's SEC record. Nothing is configured per company, except entity successions such as Exxon's July 2026 reorganization under a new CIK, where older filings stay under the old CIK. One company failing is logged and skipped.
- **LLM steps:** extraction and investigation run on `LLM_TICKERS` (default `ALL`, every ingested company) and only their latest 10-K and 10-Q (`LLM_FILINGS_PER_FORM=1`). Set a list such as `LLM_TICKERS=TSLA,AMZN`, or pass `--tickers`, to run fewer. Filings already extracted with the same definitions, prompt and model are skipped.
- Metrics (10): revenue, net income, operating income, total assets, total liabilities, cash and equivalents, inventory, accounts receivable, operating cash flow, capital expenditures. Plus 2 support metrics for the identity checks (stockholders' equity, total liabilities and equity), not labeled.

The labeled evaluation set covers 5 companies (TSLA, AMZN, AAPL, MSFT, JPM): 10 filings × 10 metrics = 100 cases. Fiscal years differ across the companies (Microsoft ends in June, Apple in September, Walmart in January), which tests period matching.

## The checks, one by one

Scale, sign and period are normalized in code first. Then, without the model:

- *Against the statement line, at printed precision:* each value is compared with the figure on the face of its statement, found from the filing's own tags: the concept the company tagged on the row the model quoted, otherwise the metric's concepts where they appear on the statement. A figure the company tags only in the notes (an insurer's inventory) is reported as not presented on the statement, not as a value the model missed. The tolerance comes from the XBRL `decimals` attribute (a value reported in millions must agree to the million, rounding at most 2 units, as in the XBRL US DQC rules). A percentage would let a $2 billion error pass on $400 billion of revenue. A difference beyond rounding is graded by materiality (0.5% of revenue or total assets, whichever is smaller) and diagnosed as wrong period, sign flip or 10³/10⁶/10⁹ scale error where it is one.
- *Against the tagged line:* did the company tag this value on the very row the model quoted? This catches a right number read from the wrong place.
- *Accounting identities and cross-statement tie-outs:* assets = liabilities + equity and parts within totals, plus net income to the cash flow statement, operating + investing + financing = change in cash, cash to the cash flow statement, and gross profit footing. Terms can be extracted figures or lines the company tagged; a gap passes only if it equals items the company itself tagged (noncontrolling interests, FX effects, restricted cash, held-for-sale cash), to the printed rounding. The ontology names those items as families of concept names, so naming variants and a company's own extension concepts count, and lists lookalikes that never explain a gap (a gain on sale). A cash gap below the clearly trivial threshold (5% of materiality) passes as trivial; any other unexplained gap in a warning-level rule is flagged rather than failed.
- *Across periods:* this quarter plus the earlier quarters (each from its own 10-Q) must equal the year-to-date figure; full year minus nine months must leave a fourth quarter that respects the sign rule; amounts paid year to date never shrink from one quarter to the next. When a filing recasts its prior periods (a spin-off moved to discontinued operations), earlier filings are on another basis, so these checks are reported as not checkable instead of failing.
- *Analytical review:* sign rules, a year-over-year band per metric, and whether the prior-year column still shows what was originally reported (otherwise the company restated it).
- *Against the earnings release:* each figure the release shows must match the same statement line in the filing for the same period, at the precision the release printed it ($57.0 billion is to the hundred million); the release is read from its GAAP statement tables, not its headlines; a difference is flagged with both values and which of them the model's reading agrees with.

The reconciliation grid comes from the metric definitions, so every filing gets a row for every metric, even one the model left out of its answer.

## Reconciliation rules

Values are compared at the precision the company reported them, not as a percentage. The unit comes from the XBRL `decimals` attribute (`-6` means millions); without it, from the printed digits. The tolerances follow the XBRL US Data Quality Committee's rounding rule (DQC_0004).

| Status (reason) | Rule |
|---|---|
| match (`exact`) | difference ≤ 0.5 unit |
| match (`within_rounding`) | difference ≤ 2 units |
| mismatch (`sign_flip`, `unit_scale_mismatch`, period) | the same number with the wrong sign, off by 10³/10⁶/10⁹, or from another period |
| mismatch (`material_difference`) | beyond rounding and above materiality |
| minor_difference (`immaterial_difference`, `clearly_trivial_difference`) | beyond rounding but below materiality |
| missing_llm / missing_xbrl | value found on only one side |

Materiality is the smaller of 0.5% of revenue and 0.5% of total assets, from the filing's own XBRL; clearly trivial is 5% of that. Severity follows it, but any difference beyond rounding is a different number, so it goes to review (`value_differs_from_xbrl`). A row also goes to review when: confidence < 0.85 (on a value XBRL did not confirm), unit, sign or period mismatch (`unit_mismatch`, `sign_mismatch`, `period_mismatch`), source quote not found in the filing, the XBRL value came from a fallback concept with no evidence it fits this company (`fallback_xbrl_concept`, below), no XBRL value to check against, the extracted number is not tagged anywhere in the filing for that period, an error-severity identity or tie-out fails (`identity_failed:<rule>`), or an error-severity value check fails (`check_failed:<check>`).

### Accounting identities and cross-statement tie-outs

Reconciliation also checks the values against each other, with rules kept as versioned data in `reference_data/ontology.yaml` (`relationships`). Within a statement: total assets equal total liabilities and equity; total liabilities plus stockholders' equity equal total liabilities and equity; cash, receivables and inventory each within total assets; current assets within total assets and current liabilities within total liabilities; operating income within revenue and gross profit equal to revenue minus cost of revenue (warnings). Across statements: net income (including noncontrolling interests) ties to the cash flow statement; operating + investing + financing cash flows (plus FX and discontinued operations, where tagged) equal the change in cash; and cash ties to the cash flow statement's ending cash (restricted cash explains the gap). A term is either an extracted figure or a line the company tagged (`[concept]`), so tie-outs need no extra extraction. The tolerance is the printed rounding times the number of terms (at least 2 units). Two support metrics, `stockholders_equity` and `total_liabilities_and_equity`, are extracted for these checks and reconciled against XBRL like any metric, but are not part of the labeled evaluation (`role: support` in `metrics.yaml`).

Each rule gives `pass`, `fail` (`flag` for a warning-level rule) or `not_checkable` (a line the filing does not report, such as Amazon's total liabilities). An equality that is off can still pass as `pass_explained`, but only when the gap equals items the company itself tagged for the same date, to the rounding of the printed numbers. A rule's `explained_by` lists families of concept names (regular expressions on the local name, so `EffectOfExchangeRateOnCash.*` covers every naming variant and a company's own extension concepts), and `explained_by_exclude` lists lookalikes that never explain a gap (a gain on sale, a period change). A warning-level rule can set `ignore_clearly_trivial`: a gap under 5% of the filing's materiality passes as clearly trivial. Tesla shows redeemable noncontrolling interests and noncontrolling interests between liabilities and stockholders' equity, so its liabilities plus equity are 728 short of the total, which is exactly 58 + 670 as tagged. A failed error-severity rule sends every metric in it to review with `identity_failed:<rule>`, and the agent can read the checks with `get_identity_checks`. Results are in `identity_checks`, stamped with the ontology version and a category (identity or tie_out).

### Value checks

Each extracted figure is also checked against the company's own XBRL history (`src/validation/checks.py`, results in `validation_results`):

| Check | Severity | What it tests |
|---|---|---|
| `non_negative` | error | revenue, assets, cash, capex and similar can't be negative |
| `quarterly_additivity` | error | this quarter + the earlier quarters of the fiscal year (each from its own 10-Q) = the year-to-date figure |
| `implied_fourth_quarter` | error | full year minus nine months leaves a fourth quarter that respects the sign rule |
| `cumulative_ytd_grows` | error | an amount paid year to date can't shrink from one quarter to the next |
| `year_over_year` | flag | change against the same period a year earlier is within the metric's usual band (`yoy_band`) |
| `prior_year_as_originally_reported` | flag | the prior-year column still shows what was originally reported; if not, the company restated it |

A check that lacks the data it needs (an earlier quarter not yet ingested) is `not_checkable`; nothing is assumed. Failed error checks send the figure to review; flags are for a person to look at and don't block anything.

### Second source: the earnings release

XBRL comes from the same filing the model reads. The `releases` step (between `extract` and `reconcile`; `src/ingestion/earnings_release.py`) adds a document that doesn't: for each extracted filing it finds the company's earnings release in its SEC feed, the first 8-K under Item 2.02 ("Results of Operations and Financial Condition") filed after the period ended and no later than a week after the filing, downloads the 8-K's full submission once, and keeps the press-release exhibit (99.1, else the first 99.x). The model reads the same metrics from it with the same definitions, rules and schema; only the prompt header says which document it is and which column to use (for a 10-K, the full year, not the fourth quarter). Results are in `earnings_releases` (found, none, failed, with the reason) and `release_facts` (values, quotes, lineage); a release already read with the current lineage isn't read again.

The comparison is code (`agrees_with_earnings_release`, category `second_source` in `validation_results`): each figure the release shows is compared with the company's tagged figure for the same period (inline XBRL, else the filing's selected XBRL fact), to the printed rounding. A difference is a flag with both values and which of them the model's reading of the filing agrees with; with no tagged figure for that period, the release is compared with the model's reading. Flags don't send values to review on their own: a release can be revised before the filing, and that is a finding about the company, which a person should see, not an extraction error.

### Ontology and semantic layer

`reference_data/ontology.yaml` holds the metric rules (sign, cumulative, usual yearly change), the extra concepts the checks use (cost of revenue, gross profit, cash flow totals, current assets and liabilities, restricted cash), the relationships above, materiality and the mapping policy. `refresh_ontology` (run at the end of every reconcile, or `python -m src.cli ontology`, no model calls) builds:

- `ref_metrics` and `ref_relationships`: the definitions and rules as queryable tables;
- `company_concept_mappings`: which concept and printed label each company uses per metric, learned from evidence. A filing supports a mapping when the model quoted a line, the company tagged that line with exactly one concept, and the value matched XBRL. A mapping is `accepted` at two supporting filings (`mapping_policy.min_filings`) with no competing concept, `candidate` before that, and a person can accept or reject any mapping in `reference_data/company_mappings.yaml`. An accepted mapping stops a broader fallback concept from sending that company's figure to review;
- `semantic_facts`: one row per company, metric and period, with the value as of today (a later restatement applied), the value as filed, whether it was restated, and the concept and mapping behind it. `peer_metrics` and Ask read it.

### Restatement history

Company Facts lists every time a filing reported a value, so a value a later 10-K or 10-Q changed shows up as a new version. `xbrl_fact_history` keeps every version of the tracked concepts (slowly changing dimension, type 2), keyed by filer, concept, unit and period: the value, the filing that first reported it, `valid_from` / `valid_to` (when SEC received that filing and the one that replaced it), `is_current`, `change_type` (original or revision), and `detected_at`, when this pipeline first stored it. The two times separate "restated in February" from "we noticed in March". Only 10-K, 10-Q and their amendments count: proxy statements also tag net income in pay-versus-performance tables, with rounded or differently defined amounts. A version SEC stops listing is marked `removed_from_source_at`, never deleted. The merge is idempotent.

On the five companies' real Company Facts this finds, for example, Microsoft's FY2017 total assets restated from 241,086 to 250,312 (adoption of the new revenue standard), Tesla's 2024 capital expenditures from 11,339 to 11,342, and JPMorgan's 2019 and 2020 revenue, restated in its filings of November 2021 and February 2022. Revisions found after a company's history was first loaded raise one `restatement_detected` issue per restating filing. Reconciliation still checks the model against the value as the filing reported it, and marks `restated_later` with the current value when a later filing changed it. The agent's `get_metric_history` returns both.

### Grounding: which line did the model read?

Filings are inline XBRL: every printed number carries the concept, period and unit the company chose for it. `inline-facts` parses those tags from the HTML already downloaded (no network, incremental by document hash) into `inline_facts`, with the printed row each number sits on. Reconciliation then compares the row the model quoted with the tagged rows, and records for each extracted value:

| grounding | meaning |
|---|---|
| `cited_row` | the quoted row is tagged, and carries this value for this period; `cited_concepts` is the concept the company put on that line |
| `other_row` | the value is tagged, but on a different row than the one quoted (for example a table in management's discussion that repeats it) |
| `row_value_differs` | the quoted row is tagged, but not with this value for this period (wrong column, scale, or a made-up sum) |
| `not_tagged` | neither the value nor the quoted row is tagged |
| `no_inline_xbrl` | no parsed inline XBRL for the filing, so no evidence either way |

This replaces a blanket rule with evidence. A fallback XBRL concept (broader than the metric) used to send every such row to review. Now it does so only when the filing doesn't show that the company put that concept on the exact row the model quoted. Amazon tags its "Purchases of property and equipment" line `PaymentsToAcquireProductiveAssets`, so those rows clear, and no Amazon-specific rule is needed. The XBRL concept used for the check is still chosen by the metric definition, not by what the model cited, so the check stays independent of the model. `xbrl_row_label` shows the printed row that carries the checked fact.

## Investigation: rules first, then the agent

`src/agent/rules.py` writes the finding itself when the data proves the cause, with citations from the database, a suggested value and no model call:

| Cause | Proven when |
|---|---|
| `unit_mismatch` | the extracted value is the XBRL value times 10³, 10⁶ or 10⁹ |
| `sign_error` | the same amount with the opposite sign |
| `wrong_reporting_period` | the model's column ends on another date or covers another length than the XBRL fact, or its value is exactly what the company tagged for another period of the same concept (inline XBRL or the company's history) |
| `llm_extraction_error` | the company tagged the metric's exact concept for this period, on a line that was in the excerpts the model read, and the model found nothing |
| `not_in_excerpts` | the same, but the line was not in the excerpts: the excerpt selection missed it, so it doesn't count against the model |

A rule applies only when every reason the row was flagged follows from that cause (a wrong value also breaks the identities and checks it is part of, and isn't tagged anywhere). Anything else goes to the agent: an unexplained difference, a quote that isn't in the filing, a fallback concept, a value with no XBRL to compare. The `investigate` step reports how many rows each path handled; with nothing left for the agent, no model client is created.

Every finding's citations are then checked against the database (`src/agent/citations.py`): a filing quote must appear in the chunk it names, an XBRL citation's concept, period and value must exist for this filing or in the company's history. Results are stored per citation (`citation_checks`), and a finding that doesn't fully check out is kept but marked `citations_verified = false` and shown as unverified in the review queue.

For the rows left, the LLM runs a tool-use loop with 10 read-only tools:

`get_metric_definition`, `get_reconciliation_result`, `get_xbrl_fact`, `get_filing_metadata`, `search_filing_text`, `get_source_evidence`, `find_tagged_facts` (which concept sits on a line, or what a number is tagged as, including company extension concepts), `get_identity_checks`, `get_value_checks`, `get_metric_history`

A row is investigated once: it is due again only when its evidence fingerprint (values, status, reasons, grounding) changes, or with `investigate --full-refresh`. So `recheck`, which applies the current rules to everything already extracted, pays only for rows whose evidence changed.

The metric definition (from `reference_data/metrics.yaml`) is the standard: a value is confirmed only if its source line meets the definition, including its exclusions.

It ends by calling `report_finding` with one cause (`wrong_reporting_period`, `unit_mismatch`, `wrong_company`, `table_extraction_error`, `xbrl_tag_mismatch`, `restatement`, `llm_extraction_error`, `not_in_excerpts`, `rounding`, `not_reported`, `value_confirmed`, `unclear`), a short explanation and citations to both sources. The agent cannot change any value or status; a reviewer decides.

## Monitoring and alerts

`python -m src.cli monitor` rebuilds `run_metrics` from the run log and model calls, then checks the rules in `reference_data/alert_rules.yaml`:

| Rule | Severity | Fires when |
|---|---|---|
| `step_failed` | error | a step failed, including a refused step and `lake-quality` finding the engines disagree |
| `quality_failed` | error | an error-severity quality check failed, on DuckDB or Athena |
| `data_issue` | warn | a new exception for a person: a restatement, a possible successor company |
| `stale_data` | warn | no successful ingest for 36 hours (off by default; turn it on with the daily schedule) |
| `cost_spike` | warn | a run's model cost is over $1 and 3x the median of earlier runs |
| `llm_failures` | warn | over 10% of a run's model calls failed |
| `review_queue` | info | a run left rows waiting for a reviewer |

Each alert has a stable id (the rule plus the run, step, check or issue it is about), so it is sent once. New alerts go out as one email per monitor run through an AWS SNS topic made by Terraform (`ALERT_SNS_TOPIC_ARN` in `.env`; the pipeline role may publish to that topic only), and/or one Slack message (`SLACK_WEBHOOK_URL`, optional). With neither, they are recorded and printed. If a channel refuses, the alerts stay unsent and go out on the next run. `monitor --test-alert` sends one test message to check delivery. Events older than the lookback (7 days) are not alerted, so the first run doesn't replay history. `all` ends with `monitor` even when a step fails, and in the DAG it runs after every other task, failed or not.

The app (`streamlit run src/review/streamlit_app.py`) opens on an overview. **Explore:** company drill-down, peer comparison (any measure across every company, filtered by peer group from SEC industry codes in `reference_data/peer_groups.yaml`, values from each company's own XBRL), Ask, and a data explorer. **Quality:** review queue, checks, ontology. **Operations:** pipeline health (freshness, runs with duration, cost and failures, step timings, quality results per engine, alerts, open data issues, what is in the lake).

### Serving: the app reads the lake through Athena

The pipeline owns `data/finrecon.duckdb`; the app's read pages (overview, company, peers, checks, ontology, pipeline health, data explorer) read the published lake through Athena (`src/review/source.py`). A page names the tables it needs; they're fetched in parallel (four at a time, backing off if Athena throttles), with a filter where a page needs only part of a table: run-partitioned tables are read for the runs behind the latest results only, and a company's semantic facts for that company only. The results go into a small in-memory DuckDB the page queries, cached for five minutes ("Reload data" in the sidebar clears it). The data explorer sends its filters, counts and row limits to Athena directly. Every query goes to the `fin-recon` workgroup and its 1 GiB scan limit, with table names qualified by their Glue database.

The review queue and Ask stay on the pipeline's file: a decision must take effect at once, and the Ask agent makes many small queries that need DuckDB. They open the file only for one read, one write or one question. So the pipeline can run while the app is open; if it is writing at that moment, those two pages say so and work again when it finishes, while the lake pages are unaffected. The lake shows data as of the last `publish`, which `all` runs at the end. Without an `s3://` lake, or with `APP_DATA_SOURCE=local`, every page reads a millisecond copy of the local file instead.

## Ask

Ask a question in the app's Ask page, or `python -m src.cli ask "..."`. The model answers only from the data, using the investigation agent's 10 tools and two more: `describe_tables`, and `run_sql`, which runs a query in a sandbox. The sandbox is a separate in-memory DuckDB holding a snapshot of 17 analytics tables, with file, network and extension access switched off and locked, so a query can't change the pipeline's data or read anything else on the machine; only one SELECT runs at a time, results are capped at 200 rows, and slow queries are stopped. The model must finish with a structured answer: the answer, whether the data can answer it at all, and citations. The app shows the SQL, tool calls, tokens and cost under each answer, and every question is logged in `ask_log`.

`python -m src.cli ask-eval` scores it on the 22 questions in `reference_data/ask_questions.yaml`: values (dollar amounts, counts, ratios), names (by ticker or company name), questions the data can't answer (a year not ingested, a forecast), and a request to delete data. Expected answers are computed from the database when the eval runs, so the set stays valid as data changes, and grading is deterministic (numbers are read from the answer text with units and compared with a tolerance). Each question costs a few model calls: try `--limit 5` first.

## Running the pipeline

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # add SEC_USER_AGENT, pick LLM_PROVIDER / LLM_MODEL, add that provider's API key

python -m src.cli all       # ingest -> extract -> reconcile -> investigate -> quality -> evaluate -> monitor
streamlit run src/review/streamlit_app.py   # review queue, pipeline health, peer comparison, Ask
```

Individual steps: `ingest`, `extract`, `reconcile`, `investigate`, `quality`, `evaluate`, `publish`, `lake-quality`, `monitor`, `label-template`; and `ask`, `ask-eval`. With `LAKE_URI` set, `all` ends with `publish` (and `lake-quality` for an S3 lake).

**On demand, or daily if you choose.** The pipeline runs when someone starts it: `python -m src.cli all`, or a manual trigger of the Airflow DAG (`dags/financial_reconciliation_dag.py`). The DAG has a daily schedule but starts paused; unpause it (`airflow dags unpause financial_reconciliation`) to run every day, and pause it to stop. Because every step is incremental, a daily run with nothing new downloads one feed per company, makes no model calls and records the later steps as `skipped`. With the schedule on, also add `stale_data` to `enabled` in `reference_data/alert_rules.yaml`, so a missed day sends an alert.

Every step after `extract` works on one run (the latest, or `--run-id`) and checks first that what it reads is ready: `investigate` and `evaluate` refuse a run whose extracted facts are not all reconciled, instead of reporting "0 investigated" or a recall computed with no review flags. A refused or crashed step is recorded as `failed` in `pipeline_runs` and exits non-zero (2 for a refused step).

Quality checks (`sql/quality_checks.sql`) are scoped to the run, except the few on shared ingested tables. Each has a severity: an `error` failure fails the step and stops `all` before `evaluate`; a `warn` (for example, flagged rows not yet investigated because of `--limit`) is reported only.

XBRL coverage: `python -m src.cli xbrl-gaps` lists metrics with no XBRL match. Where the filing has similarly named tags they are listed for review; where it has none, the company most likely doesn't report that line (a bank has no inventory, many companies show no "Total liabilities" line).

`ingest` is incremental by default. Each company keeps a watermark, the newest 10-K, 10-Q or amendment filing date seen in SEC's feed; a run downloads only what was filed after it, and a company with nothing new costs one feed request and no downloads. Its first run takes the latest window (`FILINGS_PER_FORM` per form). `--backfill-from 2024-01-01` loads every 10-K and 10-Q filed since a date, reading only the older history pages that reach back that far; `--full-refresh` redoes the latest window. An amendment refreshes Company Facts even without a new 10-K or 10-Q. After any refresh, XBRL facts are re-selected for all of the company's filings, so a new metric reaches old filings; `python -m src.cli xbrl-facts` does the same offline from the cached Company Facts files.

`extract` skips filings already extracted with the same definitions version, prompt version, provider and model; changing any of them makes the filing due again, and `--full-refresh` re-extracts everything in scope. A run that finds nothing new is a successful empty run, and the steps after it are recorded as `skipped`. Evaluation only scores labels for filings the run extracted, so use `extract --full-refresh` to evaluate the labeled set. `current_extracted_facts` and `current_reconciliation_results` show the latest result per filing and metric across runs.

`ingest` also parses each new or changed filing's inline XBRL tags. For filings downloaded before that existed, run `python -m src.cli inline-facts` once (no network; skips unchanged filings, `--force` re-parses all).

Cheap first run: `python -m src.cli extract --limit 1` sends one filing to Claude, and `python -m src.cli investigate --limit 5` caps the agent. `--tickers AAPL,MSFT` overrides the LLM scope for one run.

AWS infrastructure: Terraform in `infra/`, with setup, the pipeline role and a least-privilege smoke test described in [`infra/README.md`](infra/README.md).

### Publish to the lake

```bash
# .env: LAKE_URI=s3://<bucket from `terraform -chdir=infra/lake output -raw lake_bucket`>
#       AWS_PROFILE=fin-recon-pipeline      (the pipeline role; see infra/README.md)
python -m src.cli publish                 # bronze files + silver / gold Parquet, Glue tables and partitions
python -m src.cli lake-quality            # the quality checks on Athena, compared with DuckDB
python -m src.cli publish --lake data/lake   # dry run into a local folder, no AWS
```

| Layer | Contents | Layout |
|---|---|---|
| bronze | each filing's HTML and each distinct version of SEC Company Facts, exactly as downloaded; add-only (the pipeline role can't delete) | `bronze/sec/filings/cik=<cik>/<accession>.htm`, `bronze/sec/companyfacts/cik=<cik>/<sha256 prefix>.json` |
| silver | companies, filings, XBRL facts, inline XBRL facts, parse log, restatement history, extracted facts | `silver/<table>/[cik=<cik> or run_id=<run>/]data.parquet` |
| gold | reconciliation results, identity checks, current views, investigations, reviews, restatements, data issues, run log, run metrics, model calls, quality results, peer metrics, alerts, Ask eval results (Ask questions themselves stay local) | `gold/<table>/[run_id=<run>/]data.parquet` |

What goes where is `sql/lake_datasets.sql`: one DuckDB query per table, with its layer and partition column. Company data is partitioned by CIK (tickers change, CIKs don't), run results by `run_id`, and small tables not at all, since many tiny files make Athena slower. Parquet is ZSTD-compressed, with the partition column in the folder name, not the file.

`publish` is incremental by content. Each partition's fingerprint is an md5 over its schema and every row; a partition that matches what was last published (`lake_publish_state`) is skipped, so a re-run with nothing new uploads nothing and a new run adds one partition per run table. A partition with no rows left is deleted from S3 and Glue, and a schema change rewrites that table's partitions. `--full-refresh` rewrites everything. Each file is replaced in one PUT, so a query never sees half a file.

Glue tables are defined by `publish` from the schema of the Parquet it writes (Terraform makes only the databases), so a column added in DuckDB reaches Athena on the next publish, and partitions are registered directly, with no crawler. `lake-quality` runs `sql/quality_checks.sql` on Athena, with each table qualified by its layer's database and the run id as a query parameter, runs the same checks on DuckDB, and fails if any check counts differently: then the lake doesn't hold what DuckDB holds.

Docker: `docker compose run pipeline`, then `docker compose up review` and open http://localhost:8501.

## Tests

```bash
pytest -q
```

Covers unit scaling, number parsing, XBRL period selection (annual vs quarterly vs comparative columns), reconciliation rules, source traceability, and an offline end-to-end run with a fake LLM that injects a scale error, a wrong-column error and a missing value. Also: the lake publisher against a local folder with fakes for Glue and Athena (the Athena fake answers only from the published Parquet), alert rules and Slack retry, the Ask sandbox's limits, the Ask grader with a model that answers correctly and one that doesn't, precision and materiality, tie-outs with company-tagged terms, period roll-ups, learned mappings and the semantic layer, and every app page rendered headless on pipeline output. CI runs on every push.

## Design principles

- **The model only reads, cites and explains.** Scaling, sign, period matching, differences and pass/fail are deterministic code.
- **Model agnostic.** The pipeline talks to one neutral interface (`src/llm/`): messages, tools as JSON Schema, a forced tool call for structured output, and token usage. Adapters translate it for Anthropic and for the OpenAI API, which also covers servers that copy it (vLLM, Ollama, LM Studio). Switch with `LLM_PROVIDER` and `LLM_MODEL`; the same labeled cases can then compare models on accuracy and cost.
- **Knowledge is versioned data, not code.** What each metric means, which XBRL concepts express it, which companies succeeded which, and what each model costs live in `reference_data/*.yaml`, validated on load. Changes go through review and bump the file's version.
- **Every output is traceable.** Each extracted row records the definitions version, prompt version (a hash of prompt and output schema), provider and model that produced it.
- **Works for any SEC filer.** No per-company rules. Unusual cases are raised as `data_issues` for a person to resolve (for example a filing history that starts recently, which often means a reorganization under a new CIK).
