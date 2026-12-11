# AI-Assisted SEC Financial Reconciliation

**An LLM reads SEC filings. Deterministic code decides whether it read them right.**

[![tests](https://github.com/rsm-sanekar/AI-Assisted-SEC-Financial-Reconciliation/actions/workflows/tests.yml/badge.svg)](https://github.com/rsm-sanekar/AI-Assisted-SEC-Financial-Reconciliation/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.11-blue)
![duckdb](https://img.shields.io/badge/DuckDB-pipeline-yellow)
![aws](https://img.shields.io/badge/AWS-S3%20%C2%B7%20Glue%20%C2%B7%20Athena%20%C2%B7%20SNS-orange)
![terraform](https://img.shields.io/badge/IaC-Terraform-7B42BC)

The pipeline pulls 10-K and 10-Q filings for 70 companies from SEC EDGAR and has an LLM extract ten financial metrics, each with a verbatim quote from the filing. Then it checks every value without the model:

- against the company's own XBRL, on the face of the statement, at the precision the company printed it
- against the exact line the company tagged in the filing
- against the company's earnings press release, a separate document published before the filing
- against the checks a financial data team runs before publishing: accounting identities, cross-statement tie-outs, quarter roll-ups, year-over-year review and restated comparatives

When the data already proves why a value is wrong (scale, sign, another period, a missed line), code writes the finding. Only the rest go to a tool-using investigation agent, whose citations are then checked against the database. A person decides. Results land in an S3 data lake served through Athena, with monitoring, email alerts, a review app, and a question box that answers only from the data and shows its evidence.

```mermaid
flowchart LR
    SEC[SEC EDGAR<br/>filings, XBRL] --> ING[Ingest<br/>incremental, SCD2 history]
    ING --> EXT[LLM extract<br/>value + quote]
    ING --> RELS[Earnings release<br/>8-K exhibit 99.1]
    RELS --> CHK
    EXT --> CHK[Check<br/>statement line, precision,<br/>tie-outs, periods, analytics,<br/>second source]
    CHK -->|flagged| RULES[Rules<br/>cause proven by the data]
    RULES -->|unexplained| AGT[Investigation agent<br/>read-only tools]
    RULES --> REV[Human review]
    AGT -->|citations verified| REV
    CHK --> ONT[Ontology<br/>mappings, semantic facts]
    ONT --> QG[Quality gate<br/>16 SQL checks]
    QG --> LAKE[(S3 lake<br/>bronze / silver / gold)]
    LAKE --> ATH[Glue + Athena]
    QG --> MON[Monitor<br/>email alerts]
    ATH --> APP[Review app<br/>served from the lake]
    ONT -.-> ASK[Ask<br/>sandboxed SQL + evidence]
```

## Results

One run on real filings: 70 companies, from banks, insurers and REITs to utilities, airlines and chipmakers, the latest 10-K and 10-Q of each, 140 filings ([scorecard](reports/scorecard-20261211T040306Z.md)).

| | |
|---|---|
| Figures extracted | **1,505** |
| Agree with the company's XBRL at printed precision | **1,454 / 1,460 (99.6%)** |
| Tied to the exact row the model quoted | **1,484 / 1,505 (98.6%)** |
| Agree with the company's earnings release | **1,128 / 1,147 (98.3%)** of the figures both documents show |
| Accounting identities | **911 / 911** checkable pass, 40 of them with the gap explained by the company's own tagged items |
| Cross-statement tie-outs | **321 / 335** pass, 14 flagged for a person |
| Quarter roll-ups and year-to-date checks | **317 / 319** pass |
| Sent to review | **64 (4.2%)**, every one investigated: 7 proven by rules, 57 by the agent, citations verified on 62 |
| Cost and speed | **$0.15 per filing** including the earnings release and investigations, 7.5 s to read a filing |
| Quality checks on Athena and DuckDB | **16 / 16**, identical counts on both engines |
| Ask: 22 graded test questions | **22 / 22**, including declining a forecast and a request to delete data |
| Re-run with nothing new | 0 downloads, 0 model calls |

The metric definitions were refined on 5 companies (the development set); `scorecard` reports them and every other company separately and saves each measurement under `reports/`:

| | Development set (5) | Other companies (65) |
|---|---|---|
| Agree with XBRL | 110 / 110 | 1,344 / 1,350 (99.6%) |
| Tagged by the company, missed by the model | 0 | 8 |
| Labeled cases correct (value, period, reported or not) | 100 / 100 | not labeled |

**Where it disagreed.** The 6 differences from XBRL are lines an industry presents its own way, which is what review is for: an insurer's premiums and reinsurance receivables read as accounts receivable, an oil company's total revenues including other income, an airline's flight equipment purchases next to the capex line the company tagged, and a utility's customer accounts line. Each went to review with both figures and the reason. The 2 failed roll-ups (quarters that don't add up to the year-to-date revenue at American Express and ConocoPhillips) are flagged the same way, and the 14 flagged tie-outs are gaps the filing doesn't explain with its own tagged items, mostly between balance-sheet cash and the cash flow statement. Of the 8 tagged values the model did not report, 5 come from one utility's combined 10-K, which carries several registrants' statements.

XBRL is the company's own machine-readable tagging of the same filing, so agreement shows the model read the filing correctly, not that the company's numbers are right. It works as a calibration harness: it measures the model where an answer key exists, so the same checks can be trusted on documents that have none (private company financials, fund reports, untagged KPIs). The 100 labeled cases come from two independent LLM labelers that agreed on all of them and have not yet been reviewed by a person.

## How it works

**1. Ingest.** SEC submissions, Company Facts (XBRL) and filing HTML for any SEC filer, 70 companies by default (`reference_data/companies.yaml`). Each company keeps a watermark, so a run downloads only what was filed since. Every version of every tracked XBRL value is kept as a slowly changing dimension (type 2) with business and system time, so restatements are visible: about 71,000 versions across 70 companies, about 4,600 of them revisions. Inline XBRL tags are parsed from each filing, so the pipeline knows which number sits on which printed line. When the filing's own tags show no balance sheet or income statement (IBM files its statements as Exhibit 13), the exhibit that holds them is found in the full submission, and the model reads that instead.

**2. Extract.** The model gets the relevant statement tables and must answer through a forced tool call validated with Pydantic: value as printed, scale, period, a verbatim source quote and a confidence. Prompts are built from versioned metric definitions, and every row records the definitions, prompt, provider and model that produced it. Filings already extracted with the same lineage are skipped. Every quote is checked in code: it must appear in the filing, and in the very chunk the model said it came from.

*Second source.* For each filing, the pipeline finds the company's earnings release (the first 8-K under Item 2.02 filed after the period ended, exhibit 99.1) and has the model read the same metrics from it with the same definitions and rules. XBRL comes from the filing the model reads, so it shows the model read the filing correctly; the release is a different document, so agreement means two documents say the same thing, and a difference means the number changed between the announcement and the filing, or one reading is wrong. About one more model call per filing (`EARNINGS_RELEASES=off` skips it).

**3. Check, without the model.** Scale, sign and period are normalized in code first.
- *Against the statement line, at printed precision:* each value is compared with the figure on the face of its statement, found from the filing's own tags: the concept the company tagged on the row the model quoted, otherwise the metric's concepts where they appear on the statement. A figure the company tags only in the notes (an insurer's inventory) is reported as not presented on the statement, not as a value the model missed. The tolerance comes from the XBRL `decimals` attribute (a value reported in millions must agree to the million, rounding at most 2 units, as in the XBRL US DQC rules). A percentage would let a $2 billion error pass on $400 billion of revenue. A difference beyond rounding is graded by materiality (0.5% of revenue or total assets, whichever is smaller) and diagnosed as wrong period, sign flip or 10³/10⁶/10⁹ scale error where it is one.
- *Against the tagged line:* did the company tag this value on the very row the model quoted? This catches a right number read from the wrong place.
- *Accounting identities and cross-statement tie-outs:* assets = liabilities + equity and parts within totals, plus net income to the cash flow statement, operating + investing + financing = change in cash, cash to the cash flow statement, and gross profit footing. Terms can be extracted figures or lines the company tagged; a gap passes only if it equals items the company itself tagged (noncontrolling interests, FX effects, restricted cash, held-for-sale cash), to the printed rounding. The ontology names those items as families of concept names, so naming variants and a company's own extension concepts count, and lists lookalikes that never explain a gap (a gain on sale). A cash gap below the clearly trivial threshold (5% of materiality) passes as trivial; any other unexplained gap in a warning-level rule is flagged rather than failed.
- *Across periods:* this quarter plus the earlier quarters (each from its own 10-Q) must equal the year-to-date figure; full year minus nine months must leave a fourth quarter that respects the sign rule; amounts paid year to date never shrink from one quarter to the next. When a filing recasts its prior periods (a spin-off moved to discontinued operations), earlier filings are on another basis, so these checks are reported as not checkable instead of failing.
- *Analytical review:* sign rules, a year-over-year band per metric, and whether the prior-year column still shows what was originally reported (otherwise the company restated it).
- *Against the earnings release:* each figure the release shows must match the same statement line in the filing for the same period, at the precision the release printed it ($57.0 billion is to the hundred million); the release is read from its GAAP statement tables, not its headlines; a difference is flagged with both values and which of them the model's reading agrees with.

The reconciliation grid comes from the metric definitions, so every filing gets a row for every metric, even one the model left out of its answer.

**4. Investigate, rules first.** When the numbers prove the cause (the value is the XBRL value times 10³/10⁶/10⁹, the same amount with the opposite sign, what the company tagged for another period, or a value the company tagged with the metric's own concept that the model missed, on a line that was in the excerpts the model read), code writes the finding with citations from the database and a suggested value: no model call. A missed line that was not in those excerpts is recorded as an excerpt-selection gap, not a model error. Only unexplained rows go to an agent with 10 read-only tools (definitions, XBRL facts, filing text, tagged facts, identity and value checks, restatement history), which reports one cause with structured citations. Every citation, from either path, is checked against the database (the quote is in that chunk; the XBRL concept, period and value exist); a finding that doesn't check out is shown as unverified. A finding is reused while the row's evidence is unchanged, so re-running the checks costs nothing. Nothing here changes a value; a reviewer decides in the review queue.

**5. Ontology and semantic layer.** `reference_data/ontology.yaml` defines each metric's statement, period type, sign and usual yearly change, the extra concepts the checks need, and every relationship between them. From evidence (the model quoted a line, the company tagged it with a concept, and the value matched XBRL) the pipeline learns which concept and printed label each company uses per metric, accepting a mapping once it holds in two filings; a person can accept or reject any mapping in `company_mappings.yaml`. `semantic_facts` then gives one row per company, metric and period with restatements applied, which the peer comparison and Ask read.

**6. Quality gate.** 16 SQL checks with severities, only for what the code and schema don't already guarantee (currency and scale, quotes found in the filing and in their cited chunk, lineage, every value reconciled, every flagged row investigated, among others); an error stops the run before evaluation and publishing.

**7. Lake.** `publish` writes raw filings to an add-only bronze layer and 30 tables to silver and gold as ZSTD Parquet, partitioned by CIK or run. It is incremental by content: a partition is rewritten only when an md5 of its schema and rows changes, so a re-publish with nothing new uploads nothing. Glue tables are defined from the Parquet schema itself, and the same quality checks then run on Athena and must match DuckDB.

**8. Monitor.** Per-run metrics (steps, duration, rows, flags, model cost, quality, lake writes) feed a pipeline-health page and seven alert rules kept as versioned data. New alerts are emailed through AWS SNS, each exactly once.

**9. Ask.** Questions in plain English, answered only from the data: the agent's tools plus SQL run in a locked in-memory sandbox (no file or network access, one SELECT at a time). Every answer shows its SQL and citations, and a 22-question test set is graded automatically.

The app (`streamlit run src/review/streamlit_app.py`) opens on an overview of every company and explains each result in plain words. **Explore:** a company drill-down (every figure with its source line and checks, values over time, restatements), a peer comparison by SEC industry, Ask, and a data explorer that shows any table with filters and CSV download. **Quality:** the review queue, all checks with what each one tests, and the ontology. **Operations:** pipeline health.

**Where the data lives.** The pipeline works in `data/finrecon.duckdb`. `publish` copies the results to the S3 lake, cataloged in Glue (`fin_recon_silver`, `fin_recon_gold`), and the app's read pages are served from there through Athena: each page loads the tables it needs in parallel, reading only the latest runs' partitions, and caches them for five minutes; the data explorer filters and limits in Athena itself. The review queue and Ask use the pipeline's file directly, opened only for the moment they read or write, because a reviewer's decision must show at once and the agent needs millisecond queries. Nothing in the app holds the file open, so the pipeline can run while the app is up. Without an `s3://` lake (or with `APP_DATA_SOURCE=local`) the whole app reads the local file.

## Design decisions

- **The model reads; code decides.** Every pass or fail is deterministic and reproducible. The LLM extracts, cites and explains, and is checked by sources it doesn't control.
- **DuckDB builds the data, the lake serves it.** The pipeline needs row-level upserts, SCD2 merges, transactions and many small queries, which an embedded columnar engine does in milliseconds, offline, with fast tests. S3 makes the result durable and shareable, Glue makes it discoverable, and Athena serves it: the app reads through Athena, so any other consumer gets the same governed SQL without touching the pipeline. At larger scale, the next step is Iceberg tables on S3.
- **Rules before the model.** Where the data proves why a value is wrong, code says so; the agent only gets rows rules can't explain, and its citations are checked like any other claim.
- **A second document, not just a second format.** XBRL is the filing's own tagging; the earnings release is a separate document, so it is the cross-check that can find a number the filing itself got wrong or changed.
- **Knowledge is versioned data, not code.** The company list, evaluation sets, metric definitions, the ontology and its relationships, company mapping overrides, entity successions, peer groups, alert rules, model prices and test questions live in `reference_data/*.yaml`, validated on load and versioned. There are no per-company rules in code.
- **Model agnostic.** One neutral interface with adapters for Anthropic and OpenAI-compatible APIs (vLLM, Ollama). Switching models is a setting, and the same labeled cases can compare them on accuracy and cost.
- **Incremental everywhere.** Ingest by watermark, extraction by lineage, investigations once per change, publishing by content fingerprint. Runs are on demand; a daily schedule is one switch away.
- **Least privilege, in code.** All AWS resources are in Terraform: the pipeline role can add raw files but not delete them, query one Athena workgroup with a 1 GiB scan limit, and publish to one alert topic. A smoke test checks both what the role can and cannot do (16 / 16), and CI runs fmt, validate, checkov and shellcheck.

## Tech stack

| | |
|---|---|
| Pipeline | Python, DuckDB, Pydantic, lxml / BeautifulSoup, pandas |
| LLM | Claude by default; any provider through adapters |
| Lake | S3 (Parquet, bronze / silver / gold), Glue Data Catalog, Athena |
| Infrastructure | Terraform (remote state in S3), IAM, SNS, AWS Budgets |
| Orchestration | CLI, Airflow DAG (paused until switched on), Docker Compose |
| App | Streamlit, Altair |
| Quality | pytest (257 tests), GitHub Actions in three time zones, checkov, shellcheck |

## Quick start

```bash
git clone https://github.com/rsm-sanekar/AI-Assisted-SEC-Financial-Reconciliation.git
cd AI-Assisted-SEC-Financial-Reconciliation
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # SEC_USER_AGENT, LLM provider and key; optional LAKE_URI and alert topic

python -m src.cli all       # ingest -> extract -> releases -> reconcile -> investigate -> quality -> evaluate -> monitor
python -m src.cli recheck   # today's rules on everything already extracted, without reading any filing again
python -m src.cli scorecard # development set vs other companies, saved under reports/
streamlit run src/review/streamlit_app.py
python -m src.cli ask "Which company had the highest operating margin in its latest 10-K?"
```

What you need: Python 3.11, a name and email for SEC's user agent (free), and an API key for the model (Anthropic or OpenAI, or any OpenAI-compatible endpoint through `LLM_BASE_URL`, including a model running on your own machine). AWS is optional: without `LAKE_URI` everything runs on the local DuckDB file. The example settings read 2 companies (Tesla and Microsoft, about 60 cents); set `LLM_TICKERS=ALL` for all 70 (about $20). The tests need no keys and no network: `python -m pytest -q`. AWS setup is in [`infra/README.md`](infra/README.md).

## Repository

```
src/
  ingestion/       SEC feeds, filings, XBRL selection, inline XBRL, restatement history
  extraction/      filing parsing and structured LLM extraction
  normalization/   scale, sign and period rules
  reconciliation/  XBRL comparison at printed precision, tagged-line grounding, identities and tie-outs
  validation/      period roll-ups, sign, year-over-year and restated-comparative checks
  ontology/        reference tables, learned company mappings, semantic facts
  agent/           investigation agent and its read-only tools
  quality/         SQL quality checks
  evaluation/      labeled accuracy, operational metrics, labeler agreement
  lake/            Parquet publishing, Glue catalog, Athena checks
  monitoring/      run metrics, alert rules, email and Slack delivery
  ask/             question answering, SQL sandbox, graded test set
  llm/             provider-neutral interface and adapters
  review/          Streamlit app
reference_data/    versioned companies, definitions, ontology and rules
reports/           saved scorecards, one per measurement
sql/               schema, quality checks, lake datasets
infra/             Terraform (state bootstrap, lake) and the IAM smoke test
dags/              Airflow DAG
docs/              design and operation, data model, evaluation
```

## Roadmap

- **Planted-error test:** inject scale, sign, wrong-column, neighbouring-line and small-typo errors into real extractions and measure how many each check catches, and how often clean rows are flagged.
- **Labels reviewed by a person**, and labeled cases beyond the development set.
- **Model comparison** on the same cases, for accuracy and cost.

More detail: [design and operation](docs/design.md), [data model](docs/data-model.md), [evaluation](docs/evaluation.md).
