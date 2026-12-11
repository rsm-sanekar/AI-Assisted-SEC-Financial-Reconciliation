# AI-Assisted SEC Financial Reconciliation

**An LLM reads SEC filings. Deterministic code decides whether it read them right.**

[![tests](https://github.com/rsm-sanekar/AI-Assisted-SEC-Financial-Reconciliation/actions/workflows/tests.yml/badge.svg)](https://github.com/rsm-sanekar/AI-Assisted-SEC-Financial-Reconciliation/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.11-blue)
![duckdb](https://img.shields.io/badge/DuckDB-pipeline-yellow)
![aws](https://img.shields.io/badge/AWS-S3%20%C2%B7%20Glue%20%C2%B7%20Athena%20%C2%B7%20SNS-orange)
![terraform](https://img.shields.io/badge/IaC-Terraform-7B42BC)

The pipeline pulls 10-K and 10-Q filings for 70 companies from SEC EDGAR and has an LLM extract 10 core financial metrics, plus 2 support metrics used for the accounting checks, each with a verbatim quote from the filing. Then it checks every value without the model:

- against the company's own XBRL, on the face of the statement, at the precision the company printed it
- against the exact line the company tagged in the filing
- against the company's earnings release, a separate document filed before the 10-K or 10-Q or within seven days after it
- against the checks a financial data team runs before publishing: accounting identities, cross-statement tie-outs, quarter roll-ups, year-over-year review and restated comparatives

When the data already proves why a value is wrong (scale, sign, another period, a missed line), code writes the finding. Only the rest go to a tool-using investigation agent, whose citations are then checked against the database. A person decides in the review queue. Results are published to an S3 data lake served through Athena, with monitoring, email or Slack alerts, and a question box that answers only from the data and shows its evidence.

![Overview page of the app](docs/images/overview.png)

```mermaid
flowchart LR
    SEC[SEC EDGAR<br/>filings, XBRL,<br/>earnings releases] --> ING[Ingest<br/>incremental, SCD2 history]
    ING --> EXT[LLM extract<br/>value + quote, from the<br/>filing and its release]
    EXT --> CHK[Check<br/>statement line, precision,<br/>tie-outs, periods, analytics,<br/>second source]
    CHK -->|flagged| RULES[Rules<br/>cause proven by the data]
    RULES -->|unexplained| AGT[Investigation agent<br/>read-only tools]
    RULES --> REV[Review queue<br/>a person decides]
    AGT -->|citations verified| REV
    CHK --> ONT[Ontology<br/>mappings, semantic facts]
    ONT --> QG[Quality gate<br/>16 SQL checks]
    QG --> LAKE[(S3 lake<br/>bronze / silver / gold)]
    LAKE --> ATH[Glue + Athena]
    ATH --> APP[App pages<br/>served from the lake]
    QG --> MON[Monitor<br/>email or Slack alerts]
    ONT -.-> ASK[Ask<br/>sandboxed SQL + evidence]
```

Solid arrows run in every pipeline run; the dotted one runs on demand, when someone asks a question. The review queue and Ask are pages of the same app.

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

`scorecard` splits the results in two and saves each measurement under `reports/`. The metric definitions and prompt were refined on 5 companies, the development set. The other 65 are a validation set: no definition or prompt rule was written from their filings, but some checks and XBRL concept lists were adjusted after reviewing their results, so they are not a held-out test (a held-out test is on the roadmap).

| | Development set (5) | Validation set (65) |
|---|---|---|
| Agree with XBRL | 110 / 110 | 1,344 / 1,350 (99.6%) |
| Tagged by the company, missed by the model | 0 | 8 |
| Consensus label agreement (value, period, reported or not) | 100 / 100, human review pending | not labeled |

**Where it disagreed.** The 6 differences from XBRL are lines an industry presents its own way, which is what review is for: an insurer's premiums and reinsurance receivables read as accounts receivable, an oil company's total revenues including other income, an airline's flight equipment purchases next to the capex line the company tagged, and a utility's customer accounts line. Each went to review with both figures and the reason. The 2 failed roll-ups (quarters that don't add up to the year-to-date revenue at American Express and ConocoPhillips) are flagged the same way, and the 14 flagged tie-outs are gaps the filing doesn't explain with its own tagged items, mostly between balance-sheet cash and the cash flow statement. Of the 8 tagged values the model did not report, 5 come from one utility's combined 10-K, which carries several registrants' statements.

XBRL is the company's own machine-readable tagging of the same filing, so agreement shows the model read the filing correctly, not that the company's numbers are right. It works as a calibration harness: it measures the model where an answer key exists, so the same checks can be trusted on documents that have none (private company financials, fund reports, untagged KPIs). The 100 labeled cases come from two independent LLM labelers that agreed on all of them: that is consensus between labelers, not ground truth, until a person has reviewed them.

## How it works

**1. Ingest.** SEC submissions, Company Facts (XBRL) and filing HTML for any SEC filer, 70 companies by default (`reference_data/companies.yaml`). Each company keeps a watermark, so a run downloads only what was filed since. Every version of every tracked XBRL value is kept as a slowly changing dimension (type 2) with business and system time, so restatements are visible: about 71,000 versions, about 4,600 of them revisions. Inline XBRL tags are parsed from each filing, so the pipeline knows which number sits on which printed line, and when a filing's statements are in an exhibit (IBM files them as Exhibit 13), that exhibit is found and read instead.

**2. Extract.** The model gets the relevant statement tables and answers through a forced tool call validated with Pydantic: value as printed, scale, period, a verbatim quote and a confidence. Prompts are built from versioned metric definitions, every row records the document, prompt, provider and model that produced it, and a filing already read the same way is skipped. Every quote is checked in code against the filing and the chunk it claims to come from. The same metrics are read from the company's earnings release (8-K Item 2.02, exhibit 99.1), about one more model call per filing.

**3. Check, without the model.** Each value is compared with the figure on the face of its statement, found from the filing's own tags, at the precision the company printed it (the XBRL `decimals`, rounding at most 2 units, as in the XBRL US DQC rules); a percentage would let a $2 billion error pass on $400 billion of revenue. Differences beyond rounding are graded by materiality and diagnosed as wrong period, sign flip or 10³/10⁶/10⁹ scale error. Then the tagged line, accounting identities and tie-outs (a gap passes only if it equals items the company itself tagged), quarter roll-ups, year-over-year review, restated comparatives and the earnings release. Each check is described in [design and operation](docs/design.md#the-checks-one-by-one).

**4. Investigate, rules first.** When the numbers prove the cause (the value is the XBRL value times 10³/10⁶/10⁹, the opposite sign, another period's figure, or a tagged line the model missed in the excerpts it read), code writes the finding with citations and a suggested value, with no model call. Only unexplained rows go to an agent with 10 read-only tools. Every citation, from either path, is checked against the database, and nothing here changes a value: a reviewer decides.

**5. Ontology and semantic layer.** `reference_data/ontology.yaml` defines each metric's statement, period type, sign and usual yearly change, and every relationship between the statements. From evidence, the pipeline learns which concept and printed label each company uses per metric (688 mappings accepted across 70 companies), and `semantic_facts` gives one row per company, metric and period with restatements applied.

**6. Quality gate.** 16 SQL checks with severities, only for what code and schema don't already guarantee; an error stops the run before evaluation and publishing.

**7. Lake.** `publish` writes raw filings to an add-only bronze layer and 30 tables to silver and gold as ZSTD Parquet. A partition is rewritten only when its content changes, Glue tables are defined from the Parquet schema, and the same quality checks run on Athena and must match DuckDB.

**8. Monitor.** Per-run metrics feed a pipeline-health page and seven alert rules kept as versioned data; new alerts go out once each, by email through AWS SNS or to Slack.

![Pipeline health: runs, cost, freshness and open issues](docs/images/pipeline-health.png)

**9. Ask.** Questions in plain English, answered only from the data through the agent's tools and SQL in a locked in-memory sandbox. Every answer shows its SQL and evidence, and a 22-question test set is graded automatically.

<p align="center">
  <img src="docs/images/ask.png" width="49%" alt="Ask answers from the data and shows its SQL" />
  <img src="docs/images/ontology.png" width="49%" alt="Company mappings learned from evidence" />
</p>

**The app** (`streamlit run src/review/streamlit_app.py`) opens on an overview of every company. **Explore:** a company drill-down (every figure with its source line and checks, values over time, restatements), peer comparison by SEC industry, Ask, and a data explorer. **Quality:** the review queue, every check with what it tests, and the ontology. **Operations:** pipeline health.

**Where the data lives.** The pipeline works in a local DuckDB file, `data/finrecon.duckdb`, because it needs row updates, transactions and thousands of millisecond queries per run. `publish` copies the results to S3, and the app's read pages load them through Athena, so the app never holds the pipeline's file open. The review queue and Ask use the local file directly: a decision must save at once, and the agent needs millisecond queries. Without an `s3://` lake, the whole app reads the local file.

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
| Quality | pytest (258 tests), CI matrix across 3 time zones (date and period logic), checkov, shellcheck |

## Quick start

```bash
git clone https://github.com/rsm-sanekar/AI-Assisted-SEC-Financial-Reconciliation.git
cd AI-Assisted-SEC-Financial-Reconciliation
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # SEC_USER_AGENT, LLM provider and key; optional LAKE_URI and alert topic

python -m src.cli all       # ingest -> extract -> releases -> reconcile -> investigate -> quality -> evaluate
                            #   -> publish -> lake-quality (when LAKE_URI is set) -> monitor
python -m src.cli recheck   # today's rules on everything already extracted, without reading any filing again
python -m src.cli scorecard # development set vs validation set, saved under reports/
streamlit run src/review/streamlit_app.py
python -m src.cli ask "Which company had the highest operating margin in its latest 10-K?"
```

What you need: Python 3.11, a name and email for SEC's user agent (free), and an API key for the model (Anthropic or OpenAI, or any OpenAI-compatible endpoint through `LLM_BASE_URL`, including a model running on your own machine). AWS is optional: without `LAKE_URI` everything runs on the local DuckDB file, and with it `all` also publishes to the lake and checks it on Athena. The example settings read 2 companies (Tesla and Microsoft, about 60 cents); set `LLM_TICKERS=ALL` for all 70 (about $20). The tests need no keys and no network: `python -m pytest -q`. AWS setup is in [`infra/README.md`](infra/README.md).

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
reports/           the latest scorecard
sql/               schema, quality checks, lake datasets
infra/             Terraform (state bootstrap, lake) and the IAM smoke test
dags/              Airflow DAG
docs/              design and operation, data model, evaluation, screenshots
```

## Roadmap

- **Held-out test:** freeze definitions, checks and concept lists, then run companies never run before and report them once.
- **Planted-error test:** inject scale, sign, wrong-column, neighbouring-line and small-typo errors into real extractions and measure how many each check catches, and how often clean rows are flagged.
- **Labels reviewed by a person**, and labeled cases beyond the development set.
- **Model comparison** on the same cases, for accuracy and cost.

More detail: [design and operation](docs/design.md), [data model](docs/data-model.md), [evaluation](docs/evaluation.md).
