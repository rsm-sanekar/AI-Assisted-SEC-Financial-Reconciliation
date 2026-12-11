-- Data quality checks. Each query returns the number of failing rows (0 = pass).
--
-- Header lines for each check:
--   -- name: <check name>
--   -- severity: error | warn      (optional, default error)
-- Checks that use $run_id look only at that pipeline run. Checks without it cover the
-- shared ingested tables (filings, xbrl_facts), which do not belong to one run.
-- An error-severity failure fails the quality step (non-zero exit); a warn is reported only.
-- Only things the code and schema don't already guarantee are checked here: NOT NULL columns, primary keys,
-- the form types ingest accepts and the confidence range the extraction schema enforces need no query.
-- The same SQL runs on DuckDB and, after `publish`, on Athena (`lake-quality`), so keep to SQL both accept:
-- no IS [NOT] TRUE, an alias on every subquery.

-- name: valid_reporting_period
SELECT count(*) FROM filings WHERE period_end IS NULL OR period_end > filing_date;

-- name: valid_currency_and_scale
-- the statements are in US dollars (what the XBRL comparison uses) and the printed scale is a known one
SELECT count(*) FROM extracted_facts
WHERE run_id = $run_id AND NOT not_found
  AND (upper(coalesce(currency, '')) <> 'USD' OR unit_scale IS NULL
       OR unit_scale NOT IN ('ones', 'thousands', 'millions', 'billions', 'trillions'));

-- name: numeric_value_present
SELECT count(*) FROM extracted_facts WHERE run_id = $run_id AND NOT not_found AND value IS NULL;

-- name: source_quote_present
SELECT count(*) FROM extracted_facts
WHERE run_id = $run_id AND NOT not_found AND (source_text IS NULL OR trim(source_text) = '');

-- name: source_quote_found_in_filing
SELECT count(*) FROM extracted_facts WHERE run_id = $run_id AND NOT not_found AND NOT coalesce(citation_found, false);

-- name: quote_in_cited_chunk
-- severity: warn
-- the quote sits in the chunk the model named, not only somewhere in the filing
SELECT count(*) FROM extracted_facts
WHERE run_id = $run_id AND NOT not_found AND citation_found AND citation_in_chunk = false;

-- name: release_quotes_found
-- severity: warn
-- every value read from an earnings release quotes a line that is in the release
SELECT count(*) FROM release_facts r
WHERE NOT r.not_found AND NOT coalesce(r.citation_found, false)
  AND r.filing_accession IN (SELECT accession FROM extracted_facts WHERE run_id = $run_id);

-- name: source_url_present
SELECT count(*) FROM extracted_facts WHERE run_id = $run_id AND source_url IS NULL;

-- name: lineage_present
SELECT count(*) FROM extracted_facts
WHERE run_id = $run_id
  AND (definitions_version IS NULL OR prompt_version IS NULL OR provider IS NULL OR model IS NULL);

-- name: xbrl_tag_present_when_available
SELECT count(*) FROM extracted_facts e
JOIN xbrl_facts x ON x.accession = e.accession AND x.metric = e.metric
WHERE e.run_id = $run_id AND e.xbrl_tag IS NULL;

-- name: every_extracted_fact_reconciled
SELECT count(*) FROM extracted_facts e
WHERE e.run_id = $run_id
  AND NOT EXISTS (SELECT 1 FROM reconciliation_results r
                  WHERE r.run_id = e.run_id AND r.accession = e.accession AND r.metric = e.metric);

-- name: flagged_rows_investigated
-- severity: warn
-- Not an error: `investigate --limit` can leave part of the review queue for a later run.
SELECT count(*) FROM reconciliation_results r
WHERE r.run_id = $run_id AND r.needs_review
  AND NOT EXISTS (SELECT 1 FROM investigations i WHERE i.reconciliation_id = r.reconciliation_id);

-- name: filings_have_inline_xbrl
-- severity: warn
-- Without parsed inline XBRL, reconciliation has no row-level tag evidence for the filing
-- (run `python -m src.cli inline-facts`). Older or non-inline filings legitimately have none.
SELECT count(DISTINCT e.accession) FROM extracted_facts e
WHERE e.run_id = $run_id
  AND NOT EXISTS (SELECT 1 FROM inline_parse_log l WHERE l.accession = e.accession AND l.status = 'parsed');

-- name: identity_checks_ran
-- Every filing in the run has a result for every identity rule (reconcile writes them).
SELECT count(*) FROM (SELECT DISTINCT accession FROM extracted_facts WHERE run_id = $run_id) e
WHERE NOT EXISTS (SELECT 1 FROM identity_checks i WHERE i.run_id = $run_id AND i.accession = e.accession);

-- name: identity_checks_failed
-- severity: warn
-- Failed error-severity identities. Their metrics are already in the review queue; reported here for the run log.
SELECT count(*) FROM identity_checks WHERE run_id = $run_id AND status = 'fail' AND severity = 'error';

-- name: value_checks_failed
-- severity: warn
-- Extracted values that failed an error-severity check beyond XBRL (sign, quarters adding up, implied fourth
-- quarter). They are already in the review queue; reported here for the run log.
SELECT count(*) FROM validation_results WHERE run_id = $run_id AND status = 'fail' AND severity = 'error';

-- name: values_restated_later
-- severity: warn
-- Reconciled against the value as filed, which a later filing has since changed. Not an extraction error;
-- reported so a consumer doesn't read an as-filed number as the current one.
SELECT count(*) FROM reconciliation_results WHERE run_id = $run_id AND restated_later;
