-- Tables published to the lake by `python -m src.cli publish` (see src/lake/publish.py).
--
-- Header lines for each dataset:
--   -- dataset: <name>              table name in the Glue database for its layer
--   -- layer: silver | gold         silver = cleaned source data, gold = pipeline results
--   -- partition_by: <column>       optional; one Hive-style folder per value, column kept out of the Parquet file
-- The body is one DuckDB query. ORDER BY keeps the files stable between runs.
--
-- Partitioning follows how the data is read and how it changes:
--   cik     company-scoped source data; CIK, not ticker, because tickers change (FB -> META) and CIKs don't
--   run_id  pipeline results; a new run adds a partition and leaves older runs untouched
-- Small tables stay unpartitioned: hundreds of tiny files would make Athena slower, not faster.
-- filing_chunks is left out on purpose: it is text cut from the raw filings in bronze and can be rebuilt.

-- dataset: companies
-- layer: silver
SELECT * FROM companies ORDER BY cik;

-- dataset: filings
-- layer: silver
SELECT * FROM filings ORDER BY cik, accession;

-- dataset: xbrl_facts
-- layer: silver
-- partition_by: cik
SELECT * FROM xbrl_facts ORDER BY accession, metric;

-- dataset: inline_facts
-- layer: silver
-- partition_by: cik
SELECT i.*, f.cik FROM inline_facts i JOIN filings f ON f.accession = i.accession ORDER BY i.accession, i.fact_seq;

-- dataset: inline_parse_log
-- layer: silver
SELECT * FROM inline_parse_log ORDER BY accession;

-- dataset: statements_documents
-- layer: silver
SELECT * FROM statements_documents ORDER BY accession;

-- dataset: earnings_releases
-- layer: silver
SELECT * FROM earnings_releases ORDER BY ticker, filing_accession;

-- dataset: release_facts
-- layer: silver
SELECT * FROM release_facts ORDER BY ticker, filing_accession, metric;

-- dataset: xbrl_fact_history
-- layer: silver
-- partition_by: cik
SELECT * FROM xbrl_fact_history ORDER BY concept, unit, period_end, period_start, valid_from;

-- dataset: extracted_facts
-- layer: silver
-- partition_by: run_id
SELECT * FROM extracted_facts ORDER BY accession, metric;

-- dataset: reconciliation_results
-- layer: gold
-- partition_by: run_id
SELECT * FROM reconciliation_results ORDER BY accession, metric;

-- dataset: identity_checks
-- layer: gold
-- partition_by: run_id
SELECT * FROM identity_checks ORDER BY accession, rule;

-- dataset: validation_results
-- layer: gold
-- partition_by: run_id
SELECT * FROM validation_results ORDER BY accession, metric, check_name;

-- dataset: current_extracted_facts
-- layer: gold
SELECT * FROM current_extracted_facts ORDER BY ticker, accession, metric;

-- dataset: current_reconciliation_results
-- layer: gold
SELECT * FROM current_reconciliation_results ORDER BY ticker, accession, metric;

-- dataset: investigations
-- layer: gold
SELECT * FROM investigations ORDER BY reconciliation_id;

-- dataset: human_reviews
-- layer: gold
SELECT * FROM human_reviews ORDER BY reconciliation_id, reviewed_at;

-- dataset: restatements
-- layer: gold
SELECT * FROM restatements ORDER BY cik, concept, period_end, valid_from;

-- dataset: data_issues
-- layer: gold
SELECT * FROM data_issues ORDER BY issue_id;

-- dataset: pipeline_runs
-- layer: gold
SELECT * FROM pipeline_runs ORDER BY started_at, run_id;

-- dataset: llm_calls
-- layer: gold
SELECT * FROM llm_calls ORDER BY called_at, run_id;

-- dataset: quality_results
-- layer: gold
SELECT * FROM quality_results ORDER BY run_id, engine, check_name;

-- dataset: run_metrics
-- layer: gold
SELECT * FROM run_metrics ORDER BY started_at, run_id;

-- dataset: peer_metrics
-- layer: gold
SELECT * FROM peer_metrics ORDER BY peer_group, ticker;

-- dataset: alerts
-- layer: gold
SELECT * FROM alerts ORDER BY first_seen_at, alert_id;

-- dataset: ask_eval_results
-- layer: gold
SELECT * FROM ask_eval_results ORDER BY eval_id, question_id;

-- dataset: semantic_facts
-- layer: gold
-- partition_by: cik
SELECT * FROM semantic_facts ORDER BY ticker, metric, period_end;

-- dataset: company_concept_mappings
-- layer: gold
SELECT * FROM company_concept_mappings ORDER BY ticker, metric, concept;

-- dataset: ref_metrics
-- layer: gold
SELECT * FROM ref_metrics ORDER BY metric;

-- dataset: ref_relationships
-- layer: gold
SELECT * FROM ref_relationships ORDER BY rule;
