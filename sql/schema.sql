-- fin-recon-ai schema (DuckDB dialect, portable to PostgreSQL with minor type changes)

CREATE TABLE IF NOT EXISTS companies (
    cik            VARCHAR PRIMARY KEY,
    ticker         VARCHAR NOT NULL,
    name           VARCHAR NOT NULL,
    sic            VARCHAR,          -- SEC industry code, e.g. 6021
    sic_description VARCHAR          -- e.g. "National Commercial Banks"
);
-- databases created before the industry columns existed
ALTER TABLE companies ADD COLUMN IF NOT EXISTS sic VARCHAR;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS sic_description VARCHAR;

CREATE TABLE IF NOT EXISTS filings (
    accession      VARCHAR PRIMARY KEY,
    cik            VARCHAR NOT NULL,
    ticker         VARCHAR NOT NULL,
    form_type      VARCHAR NOT NULL,
    filing_date    DATE,
    period_end     DATE,
    primary_doc    VARCHAR,
    source_url     VARCHAR,
    ingested_at    TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS raw_documents (
    accession      VARCHAR PRIMARY KEY,
    local_path     VARCHAR NOT NULL,
    byte_size      BIGINT,
    sha256         VARCHAR,
    downloaded_at  TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS filing_chunks (
    accession      VARCHAR NOT NULL,
    chunk_id       INTEGER NOT NULL,
    char_start     INTEGER,
    char_end       INTEGER,
    text           VARCHAR,
    PRIMARY KEY (accession, chunk_id)
);

CREATE TABLE IF NOT EXISTS xbrl_facts (
    cik            VARCHAR NOT NULL,
    accession      VARCHAR NOT NULL,
    metric         VARCHAR NOT NULL,
    xbrl_tag       VARCHAR NOT NULL,
    unit           VARCHAR,
    value          DOUBLE,
    period_start   DATE,
    period_end     DATE,
    fiscal_year    INTEGER,
    fiscal_period  VARCHAR,
    form_type      VARCHAR,
    PRIMARY KEY (accession, metric)
);

CREATE TABLE IF NOT EXISTS extracted_facts (
    run_id         VARCHAR NOT NULL,
    accession      VARCHAR NOT NULL,
    cik            VARCHAR NOT NULL,
    ticker         VARCHAR NOT NULL,
    form_type      VARCHAR,
    metric         VARCHAR NOT NULL,
    value          DOUBLE,
    raw_value      DOUBLE,
    unit_scale     VARCHAR,
    unit           VARCHAR,
    currency       VARCHAR,
    period_end     DATE,
    period_months  INTEGER,
    source_text    VARCHAR,
    source_url     VARCHAR,
    chunk_id       INTEGER,
    citation_found BOOLEAN,
    xbrl_tag       VARCHAR,
    confidence     DOUBLE,
    not_found      BOOLEAN,
    extracted_at   TIMESTAMP DEFAULT current_timestamp,
    PRIMARY KEY (run_id, accession, metric)
);

CREATE TABLE IF NOT EXISTS reconciliation_results (
    reconciliation_id    VARCHAR PRIMARY KEY,
    run_id               VARCHAR NOT NULL,
    accession            VARCHAR NOT NULL,
    ticker               VARCHAR,
    metric               VARCHAR NOT NULL,
    llm_value            DOUBLE,
    xbrl_value           DOUBLE,
    difference_absolute  DOUBLE,
    difference_percentage DOUBLE,
    unit_match           BOOLEAN,
    period_match         BOOLEAN,
    status               VARCHAR NOT NULL,   -- match | minor_difference | mismatch | missing_llm | missing_xbrl
    severity             VARCHAR NOT NULL,   -- none | low | medium | high
    reason               VARCHAR,
    needs_review         BOOLEAN,
    review_reasons       VARCHAR,
    evidence_url         VARCHAR,
    review_status        VARCHAR DEFAULT 'pending',
    created_at           TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS investigations (
    reconciliation_id VARCHAR PRIMARY KEY,
    cause            VARCHAR,
    explanation      VARCHAR,
    citations        VARCHAR,   -- JSON list
    tool_calls       INTEGER,
    input_tokens     INTEGER,
    output_tokens    INTEGER,
    latency_seconds  DOUBLE,
    created_at       TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS human_reviews (
    reconciliation_id VARCHAR NOT NULL,
    decision          VARCHAR NOT NULL,   -- approve | reject | edit
    corrected_value   DOUBLE,
    reason            VARCHAR,
    reviewer          VARCHAR,
    reviewed_at       TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS llm_calls (
    run_id          VARCHAR NOT NULL,
    accession       VARCHAR,
    purpose         VARCHAR,          -- extraction | investigation
    provider        VARCHAR,
    model           VARCHAR,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    latency_seconds DOUBLE,
    success         BOOLEAN,
    error           VARCHAR,
    called_at       TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id         VARCHAR PRIMARY KEY,
    step           VARCHAR,
    status         VARCHAR,
    detail         VARCHAR,
    started_at     TIMESTAMP,
    finished_at    TIMESTAMP
);

-- databases created before these columns existed
ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS provider VARCHAR;
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS definitions_version VARCHAR;
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS prompt_version VARCHAR;
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS provider VARCHAR;
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS model VARCHAR;
-- the quote is in the chunk the model named (citation_found only says it's somewhere in the filing)
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS citation_in_chunk BOOLEAN;

-- Exceptions found by the pipeline that need a person (e.g. a possible successor entity). Idempotent by issue_id.
CREATE TABLE IF NOT EXISTS data_issues (
    issue_id     VARCHAR PRIMARY KEY,
    issue_type   VARCHAR NOT NULL,
    ticker       VARCHAR,
    cik          VARCHAR,
    detail       VARCHAR,
    status       VARCHAR DEFAULT 'open',
    detected_at  TIMESTAMP DEFAULT current_timestamp
);

-- Numeric facts from each filing's inline XBRL, with the printed row each one sits in.
-- Lets reconciliation check which concept the company tagged on the exact row the model quoted.
-- Replaced per accession by `ingest` / `inline-facts`; parse status per filing in inline_parse_log.
CREATE TABLE IF NOT EXISTS inline_facts (
    accession      VARCHAR NOT NULL,
    fact_seq       INTEGER NOT NULL,      -- order in the document
    concept        VARCHAR NOT NULL,      -- prefix:LocalName, e.g. us-gaap:Assets or jpm:...
    context_id     VARCHAR,
    period_start   DATE,
    period_end     DATE,
    is_instant     BOOLEAN,
    dimensional    BOOLEAN,               -- context has dimension members (segment, product, ...)
    unit           VARCHAR,               -- USD, shares, USD/shares, pure
    value          DOUBLE,                -- scale and sign applied
    decimals       VARCHAR,
    row_label      VARCHAR,
    row_text       VARCHAR,
    table_index    INTEGER,
    PRIMARY KEY (accession, fact_seq)
);

-- Where a filing's financial statements are: the primary document, or an exhibit (statements filed as
-- Exhibit 13). Checked once per primary document (primary_sha256). See src/ingestion/statements_document.py.
CREATE TABLE IF NOT EXISTS statements_documents (
    accession      VARCHAR PRIMARY KEY,
    primary_sha256 VARCHAR,
    status         VARCHAR,   -- primary | exhibit | not_found
    exhibit_type   VARCHAR,
    local_path     VARCHAR,
    document_url   VARCHAR,
    sha256         VARCHAR,
    detail         VARCHAR,
    checked_at     TIMESTAMP
);

CREATE TABLE IF NOT EXISTS inline_parse_log (
    accession      VARCHAR PRIMARY KEY,
    status         VARCHAR NOT NULL,      -- parsed | not_inline_xbrl | failed
    facts          INTEGER,
    detail         VARCHAR,
    source_sha256  VARCHAR,               -- raw document hash the facts came from
    parsed_at      TIMESTAMP DEFAULT current_timestamp
);

-- Where the extracted value is tagged in the filing (see src/reconciliation/grounding.py)
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS grounding VARCHAR;
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS cited_concepts VARCHAR;
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS xbrl_row_label VARCHAR;
-- what an investigation of the row looked at; an unchanged fingerprint reuses the earlier finding
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS evidence_fingerprint VARCHAR;
-- the tagged figure the value was compared with, and where it sits: quoted_row (the statement row the model
-- quoted), statement (elsewhere on the face of the statement), notes_only, no_statement, not_tagged,
-- no_inline_xbrl, company_facts (no inline XBRL: the figure XBRL selection chose)
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS xbrl_concept VARCHAR;
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS xbrl_basis VARCHAR;
-- how a finding was made (rules: proven by the data, no model; agent), whether its citations checked out
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS method VARCHAR;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS citations_verified BOOLEAN;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS citation_checks VARCHAR;   -- JSON, one result per citation
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS recommended_value DOUBLE;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS evidence_fingerprint VARCHAR;

-- Accounting identity checks on extracted values, per run and filing (rules: the relationships in reference_data/ontology.yaml)
CREATE TABLE IF NOT EXISTS identity_checks (
    run_id          VARCHAR NOT NULL,
    accession       VARCHAR NOT NULL,
    rule            VARCHAR NOT NULL,
    rules_version   VARCHAR NOT NULL,
    kind            VARCHAR,              -- equality | less_or_equal
    severity        VARCHAR,              -- error | warn
    status          VARCHAR NOT NULL,     -- pass | pass_explained | fail | not_checkable
    lhs_value       DOUBLE,
    rhs_value       DOUBLE,
    difference      DOUBLE,               -- lhs - rhs
    difference_pct  DOUBLE,
    missing_metrics VARCHAR,
    explanation     VARCHAR,
    created_at      TIMESTAMP DEFAULT current_timestamp,
    PRIMARY KEY (run_id, accession, rule)
);

-- identity (within one statement) or tie_out (across statements); rules now come from ontology.yaml
ALTER TABLE identity_checks ADD COLUMN IF NOT EXISTS category VARCHAR;

-- Checks on each extracted value beyond the XBRL comparison (src/validation/checks.py, rules in ontology.yaml):
-- sign, period (quarters add up, implied fourth quarter, year to date grows), analytical (year over year)
-- and comparative (prior-year column against what was originally reported).
-- Second source: the company's earnings press release for each filing's period (8-K, Item 2.02, exhibit 99)
CREATE TABLE IF NOT EXISTS earnings_releases (
    filing_accession  VARCHAR PRIMARY KEY,   -- the 10-K / 10-Q
    ticker            VARCHAR,
    cik               VARCHAR,
    release_accession VARCHAR,               -- the 8-K
    release_date      DATE,
    items             VARCHAR,               -- the 8-K's items, e.g. 2.02,9.01
    exhibit_type      VARCHAR,               -- EX-99.1
    description       VARCHAR,
    document_url      VARCHAR,
    local_path        VARCHAR,
    sha256            VARCHAR,
    status            VARCHAR,               -- found | none | failed
    detail            VARCHAR,
    checked_at        TIMESTAMP
);

-- The metrics as the earnings release shows them, read with the same definitions as the filing
CREATE TABLE IF NOT EXISTS release_facts (
    filing_accession  VARCHAR NOT NULL,
    metric            VARCHAR NOT NULL,
    release_accession VARCHAR,
    ticker            VARCHAR,
    value             DOUBLE,
    raw_value         DOUBLE,
    unit_scale        VARCHAR,
    currency          VARCHAR,
    period_end        DATE,
    period_months     INTEGER,
    source_text       VARCHAR,
    chunk_id          INTEGER,
    citation_found    BOOLEAN,
    citation_in_chunk BOOLEAN,
    confidence        DOUBLE,
    not_found         BOOLEAN,
    omitted           BOOLEAN,
    document_url      VARCHAR,
    run_id            VARCHAR,
    definitions_version VARCHAR,
    prompt_version    VARCHAR,
    provider          VARCHAR,
    model             VARCHAR,
    extracted_at      TIMESTAMP DEFAULT current_timestamp,
    PRIMARY KEY (filing_accession, metric)
);

CREATE TABLE IF NOT EXISTS validation_results (
    run_id           VARCHAR NOT NULL,
    accession        VARCHAR NOT NULL,
    ticker           VARCHAR,
    metric           VARCHAR NOT NULL,
    category         VARCHAR NOT NULL,     -- sign | period | analytical | comparative | second_source
    check_name       VARCHAR NOT NULL,
    severity         VARCHAR,              -- error | warn
    status           VARCHAR NOT NULL,     -- pass | fail | flag | not_checkable
    value            DOUBLE,               -- the value checked
    expected         DOUBLE,               -- what it was compared with, when there is one
    difference       DOUBLE,
    tolerance        DOUBLE,
    explanation      VARCHAR,
    ontology_version VARCHAR,
    created_at       TIMESTAMP,
    PRIMARY KEY (run_id, accession, metric, check_name)
);

-- The financial ontology as tables (src/ontology/layer.py, rebuilt from the YAML on every refresh).
CREATE TABLE IF NOT EXISTS ref_metrics (
    metric             VARCHAR PRIMARY KEY,
    statement          VARCHAR,
    period_type        VARCHAR,
    interim_period     VARCHAR,
    definition         VARCHAR,
    excludes           VARCHAR,
    labels             VARCHAR,
    xbrl_concepts      VARCHAR,
    fallback_concepts  VARCHAR,
    role               VARCHAR,
    non_negative       BOOLEAN,
    yoy_band           DOUBLE,
    definitions_version VARCHAR,
    ontology_version   VARCHAR
);

CREATE TABLE IF NOT EXISTS ref_relationships (
    rule             VARCHAR PRIMARY KEY,
    category         VARCHAR,     -- identity | tie_out
    kind             VARCHAR,     -- equality | less_or_equal
    severity         VARCHAR,
    description      VARCHAR,
    lhs              VARCHAR,     -- metrics, and [concepts] the company tags
    rhs              VARCHAR,
    explained_by     VARCHAR,
    ontology_version VARCHAR
);

-- Which XBRL concept and printed label each company uses for each metric, learned from evidence
-- (the quoted line carried the company's tag and the value matched) or decided by a person.
CREATE TABLE IF NOT EXISTS company_concept_mappings (
    cik                VARCHAR NOT NULL,
    ticker             VARCHAR,
    metric             VARCHAR NOT NULL,
    concept            VARCHAR NOT NULL,   -- prefix:Name; company extensions keep their own prefix
    printed_label      VARCHAR,            -- the line's label as printed, most common across filings
    filings_supporting INTEGER,
    first_filed        DATE,
    last_filed         DATE,
    status             VARCHAR,            -- accepted | candidate | rejected
    decided_by         VARCHAR,            -- evidence_rule | person
    note               VARCHAR,
    evidence           VARCHAR,            -- JSON list of accessions
    ontology_version   VARCHAR,
    refreshed_at       TIMESTAMP,
    PRIMARY KEY (cik, metric, concept)
);

-- The semantic layer: one row per company, metric and period, with one definition everywhere.
CREATE TABLE IF NOT EXISTS semantic_facts (
    cik              VARCHAR,
    ticker           VARCHAR NOT NULL,
    metric           VARCHAR NOT NULL,
    statement        VARCHAR,
    period_start     DATE,
    period_end       DATE NOT NULL,
    period_months    INTEGER,          -- null for balance sheet dates
    fiscal_year      INTEGER,
    fiscal_period    VARCHAR,
    form_type        VARCHAR,
    source_accession VARCHAR,
    filed            DATE,
    concept          VARCHAR,
    value            DOUBLE,           -- as of today: a later restatement applied
    as_filed_value   DOUBLE,
    restated         BOOLEAN,
    mapping          VARCHAR,          -- company_mapping | ontology_default
    ontology_version VARCHAR
);

-- Per-company ingest watermark: the newest filing date (10-K, 10-Q or an amendment) seen in SEC's filing feed.
-- An incremental ingest only downloads what was filed after it.
CREATE TABLE IF NOT EXISTS ingest_state (
    ticker                VARCHAR PRIMARY KEY,
    cik                   VARCHAR,
    watermark_filing_date DATE,
    last_mode             VARCHAR,           -- incremental | backfill | full_refresh
    last_new_filings      INTEGER,
    last_checked_at       TIMESTAMP
);

-- a metric the model left out of its answer (recorded as not found, so gaps are visible)
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS omitted BOOLEAN;
-- hash of the document the model read (the statements exhibit when the statements are filed as one): lineage
ALTER TABLE extracted_facts ADD COLUMN IF NOT EXISTS document_sha256 VARCHAR;


-- Restatement history (SCD type 2) of the XBRL concepts in metrics.yaml, from Company Facts.
-- One row per version of a value; see src/ingestion/fact_history.py.
CREATE TABLE IF NOT EXISTS xbrl_fact_history (
    version_id             VARCHAR PRIMARY KEY,   -- hash of the business key and first_accession
    cik                    VARCHAR NOT NULL,
    concept                VARCHAR NOT NULL,
    unit                   VARCHAR NOT NULL,
    period_start           DATE,                  -- null for balance sheet (instant) values
    period_end             DATE NOT NULL,
    value                  DOUBLE,
    previous_value         DOUBLE,
    first_accession        VARCHAR NOT NULL,
    valid_from             DATE NOT NULL,         -- business time: filed date of first_accession
    valid_to               DATE,                  -- filed date of the filing that replaced the value
    last_accession         VARCHAR,
    last_reported_filed    DATE,
    is_current             BOOLEAN,
    change_type            VARCHAR,               -- original | revision
    detected_at            TIMESTAMP,             -- system time: first stored by this pipeline
    removed_from_source_at TIMESTAMP
);


-- the precision allowance used (two rounding steps of the XBRL value) and the company's overall materiality
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS tolerance_absolute DOUBLE;
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS materiality DOUBLE;

-- the as-filed XBRL value was later changed by another filing (from xbrl_fact_history)
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS restated_later BOOLEAN;
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS current_xbrl_value DOUBLE;
ALTER TABLE reconciliation_results ADD COLUMN IF NOT EXISTS restated_by VARCHAR;

-- Results of the SQL quality checks, per run and engine (duckdb locally, athena on the published lake).
CREATE TABLE IF NOT EXISTS quality_results (
    run_id         VARCHAR NOT NULL,
    engine         VARCHAR NOT NULL,      -- duckdb | athena
    check_name     VARCHAR NOT NULL,
    severity       VARCHAR,               -- error | warn
    scope          VARCHAR,               -- run | shared
    failing_rows   BIGINT,
    passed         BOOLEAN,
    checked_at     TIMESTAMP,
    PRIMARY KEY (run_id, engine, check_name)
);

-- What `publish` last wrote to each lake location: one row per dataset partition (or bronze file).
-- A partition is rewritten only when its fingerprint (schema + row content) changes.
CREATE TABLE IF NOT EXISTS lake_publish_state (
    lake_uri       VARCHAR NOT NULL,      -- s3://bucket or a local folder
    dataset        VARCHAR NOT NULL,      -- layer.table, or bronze.<kind>
    partition_key  VARCHAR NOT NULL,      -- '' when unpartitioned; the object key for bronze files
    object_key     VARCHAR NOT NULL,
    fingerprint    VARCHAR NOT NULL,      -- md5 of schema + rows; sha256 of the file for bronze
    row_count      BIGINT,
    byte_size      BIGINT,
    run_id         VARCHAR,
    published_at   TIMESTAMP,
    PRIMARY KEY (lake_uri, dataset, partition_key)
);

-- Peer groups by SIC range, loaded from reference_data/peer_groups.yaml by `monitor` and `publish`.
CREATE TABLE IF NOT EXISTS ref_peer_groups (
    peer_group     VARCHAR NOT NULL,
    sic_from       INTEGER NOT NULL,
    sic_to         INTEGER NOT NULL,
    priority       INTEGER NOT NULL,      -- first matching group wins
    version        VARCHAR NOT NULL
);

-- One row per pipeline run: what ran, how long, what it cost, what it found. Rebuilt by `monitor` and `publish`.
CREATE TABLE IF NOT EXISTS run_metrics (
    run_id                  VARCHAR PRIMARY KEY,
    started_at              TIMESTAMP,
    finished_at             TIMESTAMP,
    duration_seconds        DOUBLE,
    steps                   VARCHAR,      -- step:status, in order
    steps_failed            INTEGER,
    steps_skipped           INTEGER,
    filings_extracted       INTEGER,
    rows_extracted          INTEGER,
    rows_flagged            INTEGER,
    llm_calls               INTEGER,
    llm_failures            INTEGER,
    input_tokens            BIGINT,
    output_tokens           BIGINT,
    cost_usd                DOUBLE,       -- null when a model in the run has no price in model_prices.yaml
    quality_errors          INTEGER,      -- failed error-severity checks (DuckDB)
    quality_warnings        INTEGER,
    lake_partitions_written INTEGER,
    refreshed_at            TIMESTAMP
);

-- Alerts raised by `monitor`; each is sent once.
CREATE TABLE IF NOT EXISTS alerts (
    alert_id       VARCHAR PRIMARY KEY,   -- rule + what it is about, so the same event never alerts twice
    rule           VARCHAR NOT NULL,
    severity       VARCHAR NOT NULL,      -- error | warn | info
    title          VARCHAR NOT NULL,
    detail         VARCHAR,
    run_id         VARCHAR,
    first_seen_at  TIMESTAMP,
    sent_at        TIMESTAMP,             -- null until delivered
    channel        VARCHAR                -- slack | log
);

-- Questions asked in the Ask tab (or `ask`), with how each answer was found.
CREATE TABLE IF NOT EXISTS ask_log (
    ask_id          VARCHAR PRIMARY KEY,
    session_id      VARCHAR,
    question        VARCHAR NOT NULL,
    answerable      BOOLEAN,
    answer          VARCHAR,
    citations       VARCHAR,              -- JSON list
    tool_calls      VARCHAR,              -- JSON list of {name, input}
    sql_queries     VARCHAR,              -- JSON list
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    latency_seconds DOUBLE,
    provider        VARCHAR,
    model           VARCHAR,
    error           VARCHAR,
    created_at      TIMESTAMP
);

-- Scored test questions for the Ask tab (reference_data/ask_questions.yaml), per evaluation run.
CREATE TABLE IF NOT EXISTS ask_eval_results (
    eval_id         VARCHAR NOT NULL,
    question_id     VARCHAR NOT NULL,
    kind            VARCHAR,
    question        VARCHAR,
    expected        VARCHAR,              -- JSON, computed from the database when the eval ran
    passed          BOOLEAN,
    detail          VARCHAR,
    answer          VARCHAR,
    tool_calls      INTEGER,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    latency_seconds DOUBLE,
    model           VARCHAR,
    created_at      TIMESTAMP,
    PRIMARY KEY (eval_id, question_id)
);

-- Views last: they select *, so they must see every column added above.

-- Latest result per filing and metric across runs: what consumers (dashboards, the Ask tab, exports) read.
-- Incremental runs only extract new filings, so the current picture spans several runs.
CREATE OR REPLACE VIEW current_extracted_facts AS
SELECT * EXCLUDE (rn) FROM (
    SELECT *, row_number() OVER (PARTITION BY accession, metric ORDER BY extracted_at DESC, run_id DESC) AS rn
    FROM extracted_facts) WHERE rn = 1;

CREATE OR REPLACE VIEW current_reconciliation_results AS
SELECT * EXCLUDE (rn) FROM (
    SELECT *, row_number() OVER (PARTITION BY accession, metric ORDER BY created_at DESC, run_id DESC) AS rn
    FROM reconciliation_results) WHERE rn = 1;

CREATE OR REPLACE VIEW restatements AS
SELECT h.*, c.ticker, h.value - h.previous_value AS change,
       (h.value - h.previous_value) / nullif(abs(h.previous_value), 0) AS change_pct
FROM xbrl_fact_history h
LEFT JOIN (SELECT cik, any_value(ticker) AS ticker FROM filings GROUP BY cik) c USING (cik)
WHERE h.change_type = 'revision' AND h.removed_from_source_at IS NULL;

-- Peer comparison from the semantic layer (all ingested companies, no LLM): the latest 10-K per company against
-- the one before it, with restatements applied. Ratios are null when an input is missing (a bank reports no
-- operating income) and growth is null unless the two fiscal years are about a year apart.
CREATE OR REPLACE VIEW peer_metrics AS
WITH annual AS (
    SELECT ticker, any_value(cik) AS cik, period_end, any_value(source_accession) AS accession, max(filed) AS filing_date,
           max(value) FILTER (WHERE metric = 'revenue') AS revenue,
           max(value) FILTER (WHERE metric = 'operating_income') AS operating_income,
           max(value) FILTER (WHERE metric = 'net_income') AS net_income,
           max(value) FILTER (WHERE metric = 'operating_cash_flow') AS operating_cash_flow,
           max(value) FILTER (WHERE metric = 'capital_expenditures') AS capital_expenditures,
           max(value) FILTER (WHERE metric = 'total_assets') AS total_assets,
           max(value) FILTER (WHERE metric = 'total_liabilities') AS total_liabilities,
           max(value) FILTER (WHERE metric = 'stockholders_equity') AS stockholders_equity,
           max(value) FILTER (WHERE metric = 'cash_and_equivalents') AS cash_and_equivalents
    FROM semantic_facts
    WHERE form_type LIKE '10-K%' AND (period_months IS NULL OR period_months BETWEEN 11 AND 13)
    GROUP BY ticker, period_end),
ranked AS (SELECT *, row_number() OVER (PARTITION BY ticker ORDER BY period_end DESC) AS rk FROM annual)
SELECT cur.ticker, c.name, cur.cik, c.sic, c.sic_description,
       coalesce((SELECT pg.peer_group FROM ref_peer_groups pg
                 WHERE TRY_CAST(c.sic AS INTEGER) BETWEEN pg.sic_from AND pg.sic_to
                 ORDER BY pg.priority LIMIT 1), 'Other') AS peer_group,
       cur.accession, cur.period_end AS fiscal_year_end, cur.filing_date,
       cur.revenue, prev.revenue AS revenue_prior_year,
       CASE WHEN prev.revenue > 0 AND date_diff('day', prev.period_end, cur.period_end) BETWEEN 330 AND 400
            THEN cur.revenue / prev.revenue - 1 END AS revenue_growth,
       cur.operating_income, cur.net_income, cur.operating_cash_flow, cur.capital_expenditures,
       cur.operating_cash_flow - cur.capital_expenditures AS free_cash_flow,
       cur.operating_income / nullif(cur.revenue, 0) AS operating_margin,
       cur.net_income / nullif(cur.revenue, 0) AS net_margin,
       (cur.operating_cash_flow - cur.capital_expenditures) / nullif(cur.revenue, 0) AS fcf_margin,
       CASE WHEN cur.net_income > 0 THEN cur.operating_cash_flow / cur.net_income END AS cash_conversion,
       cur.net_income / nullif(cur.total_assets, 0) AS return_on_assets,
       cur.total_liabilities / nullif(cur.total_assets, 0) AS liabilities_to_assets,
       cur.total_assets, cur.total_liabilities, cur.stockholders_equity, cur.cash_and_equivalents
FROM ranked cur
LEFT JOIN ranked prev ON prev.ticker = cur.ticker AND prev.rk = 2
-- by ticker: a company reorganized under a new CIK keeps its name and industry for 10-Ks filed under the old one
LEFT JOIN (SELECT DISTINCT ON (ticker) * FROM companies ORDER BY ticker, sic IS NULL, cik DESC) c ON c.ticker = cur.ticker
WHERE cur.rk = 1;
