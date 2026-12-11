"""Airflow DAG: ingest -> extract -> releases -> reconcile -> investigate -> quality -> evaluate -> publish -> lake_quality,
then monitor.

On demand by default: the DAG starts paused, so nothing runs until someone acts. Trigger it once from the Airflow
UI (or `airflow dags trigger financial_reconciliation`), or unpause it (`airflow dags unpause
financial_reconciliation`) to run it every day; pause it again to stop. If you turn the daily schedule on, also
enable the stale_data rule in reference_data/alert_rules.yaml so a missed day sends an alert.

Each task shells out to the CLI so the same code runs locally, in Docker, and in Airflow. Every task gets the
same run_id from the DAG run's timestamp. Daily runs are incremental: ingest downloads only filings filed since
each company's watermark, extract skips filings already extracted with the same definitions, prompt and model,
and on a day with nothing new the later tasks record 'skipped'. A refused step exits non-zero (2) and a failed
quality gate exits 1, so Airflow marks the task failed and does not run evaluate.

publish writes the layers to S3 (LAKE_URI) and registers them in Glue; it uploads only partitions whose content
changed, so it runs every day, even when extract found nothing new (ingest alone can change the lake).
lake_quality runs the same checks on Athena and fails when they disagree with DuckDB. Both need LAKE_URI and AWS
credentials for the pipeline role in the worker's environment (for example AWS_PROFILE=fin-recon-pipeline).

The worker needs this project and its requirements installed (Airflow itself is not in requirements.txt: the DAG
runs in an existing Airflow deployment). PROJECT_DIR defaults to the repository this file sits in.

monitor refreshes the run metrics and raises alerts (email through SNS when ALERT_SNS_TOPIC_ARN is set). It runs after every
other task has finished, failed or not (trigger_rule all_done), so a failed run still alerts.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.bash import BashOperator
from airflow.utils.trigger_rule import TriggerRule

PROJECT_DIR = os.getenv("PROJECT_DIR", str(Path(__file__).resolve().parents[1]))
RUN_ID = "{{ ts_nodash }}"

default_args = {"retries": 2, "retry_delay": timedelta(minutes=5)}

with DAG(
    dag_id="financial_reconciliation",
    start_date=datetime(2026, 1, 1),
    schedule="@daily",
    catchup=False,
    is_paused_upon_creation=True,  # off until someone switches it on: unpause to run daily, pause to stop
    default_args=default_args,
    tags=["sec", "llm", "reconciliation"],
) as dag:
    def step(name: str, **kwargs) -> BashOperator:
        return BashOperator(
            task_id=name.replace("-", "_"),
            bash_command=f"cd {PROJECT_DIR} && python -m src.cli {name} --run-id {RUN_ID}",
            **kwargs,
        )

    ingest = step("ingest")
    extract = step("extract")
    releases = step("releases")
    reconcile = step("reconcile")
    investigate = step("investigate")
    quality = step("quality")
    evaluate = step("evaluate")
    publish = step("publish")
    lake_quality = step("lake-quality")
    monitor = step("monitor", trigger_rule=TriggerRule.ALL_DONE, retries=0)

    # quality runs after investigate: one of its checks reports flagged rows the agent has not looked at
    tasks = [ingest, extract, releases, reconcile, investigate, quality, evaluate, publish, lake_quality]
    for upstream, downstream in zip(tasks, tasks[1:]):
        upstream >> downstream
    tasks >> monitor  # waits for every task, so an early failure (and the skips after it) still alerts
