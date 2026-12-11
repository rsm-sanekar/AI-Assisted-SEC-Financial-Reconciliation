# Data model

Tables and views in the DuckDB database (`sql/schema.sql`). Silver and gold copies are published to the lake as Parquet (`sql/lake_datasets.sql`).

| Table | Purpose |
|---|---|
| `companies` | ticker, name, CIK and SEC industry (SIC code and description) |
| `filings`, `raw_documents`, `filing_chunks` | filing metadata, downloaded HTML, parsed text chunks |
| `statements_documents` | where each filing's financial statements are: the primary document, or an exhibit such as Exhibit 13 (type, URL, hash), checked once per primary document |
| `xbrl_facts` | one XBRL value per filing and metric (tag, period, fiscal period) |
| `extracted_facts` | model output after normalization, with source quote, whether the quote is in the filing and in the chunk the model named, and the document hash, definitions version, prompt version, provider and model that produced it |
| `inline_facts`, `inline_parse_log` | every numeric fact tagged in each filing's inline XBRL, with its printed row; parse status and source hash per filing |
| `reconciliation_results` | differences, the absolute tolerance used (printed precision) and the filing's materiality, status, severity, reason, review flags, grounding (where the value is tagged), and the XBRL concept compared with and where it sits (the quoted statement row, elsewhere on the statement, only in the notes) |
| `identity_checks` | accounting identity and cross-statement tie-out results per run, filing and rule, with the ontology version and category |
| `validation_results` | value checks per run, filing and metric: sign, quarterly additivity, implied fourth quarter, year to date, year over year, restated comparatives, agreement with the earnings release |
| `earnings_releases` | per 10-K/10-Q: the company's earnings release (8-K, Item 2.02): release accession and date, exhibit, document URL, status (found, none, failed) and why |
| `release_facts` | the metrics as the earnings release shows them: value, period, quote, whether the quote is in the release and in its cited chunk, lineage |
| `ref_metrics`, `ref_relationships` | metric definitions and statement relationships from the versioned ontology |
| `company_concept_mappings` | per company and metric: concept, printed label, supporting filings, status (accepted, candidate, rejected) and who decided |
| `semantic_facts` | one row per company, metric and period: value as of today, value as filed, restated flag, concept and mapping |
| `xbrl_fact_history`, `restatements` (view) | every version of each tracked XBRL value, with business and system time |
| `ingest_state` | per-company watermark and last ingest mode |
| `current_extracted_facts`, `current_reconciliation_results` (views) | latest result per filing and metric across runs |
| `investigations` | cause, explanation, citations, method (`rules`: proven by the data, no model; `agent`), whether every citation checked out and the check per citation, suggested value, the evidence fingerprint it was made for, tool calls, tokens |
| `human_reviews` | reviewer decisions and corrected values |
| `llm_calls` | every model call: purpose, provider, model, tokens, latency, success |
| `pipeline_runs` | step-level run log |
| `data_issues` | exceptions that need a person, such as a possible successor entity |
| `quality_results` | each quality check's failing rows per run and engine (DuckDB, Athena) |
| `lake_publish_state` | what `publish` last wrote: fingerprint, rows and object key per dataset partition and bronze file |
| `run_metrics` | one row per pipeline run: steps, duration, rows extracted and flagged, model calls, tokens, cost, quality results, lake writes |
| `peer_metrics` (view, on `semantic_facts`), `ref_peer_groups` | latest 10-K per company from XBRL, restatements applied: margins, growth, free cash flow, cash conversion, peer group by SEC industry code |
| `alerts` | every alert raised, when it was first seen and when it was sent |
| `ask_log`, `ask_eval_results` | every Ask question with its answer, citations, SQL and tool calls; scored test questions per eval run |
