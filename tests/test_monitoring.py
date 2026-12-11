"""Phase 7: run metrics, peer comparison and alerts."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import PIPELINE_RUN
from src import cli
from src.monitoring.alerts import candidate_alerts, format_message, run_alerts
from src.monitoring.analytics import refresh_analytics, refresh_peer_groups
from src.reference_data import AlertRules, alert_rules, peer_groups


def test_run_metrics_summarize_each_run(pipeline_con):
    assert refresh_analytics(pipeline_con)["runs"] == 1
    r = pipeline_con.execute("SELECT * FROM run_metrics").df().iloc[0]
    assert r.run_id == PIPELINE_RUN
    assert r.steps == "extract:success, reconcile:success, investigate:success, quality:success"
    assert (r.filings_extracted, r.rows_extracted, r.steps_failed) == (1, 12, 0)
    assert r.rows_flagged > 0 and r.llm_calls > 1 and r.input_tokens > 0
    assert r.cost_usd != r.cost_usd  # NaN: the fake model has no price, so cost is unknown, not 0
    assert r.quality_errors == 0


def test_peer_metrics_from_xbrl(pipeline_con):
    refresh_peer_groups(pipeline_con)
    p = pipeline_con.execute("SELECT * FROM peer_metrics").df().iloc[0]
    assert p.ticker == "ACME" and p.peer_group == "Software and internet"
    assert p.revenue == 97_690_000_000
    assert p.operating_margin == pytest.approx(7_076 / 97_690)
    assert p.revenue_growth != p.revenue_growth  # NaN: only one 10-K, so no growth
    # unknown industry code: still compared, under Other
    pipeline_con.execute("UPDATE companies SET sic = '9999'")
    assert pipeline_con.execute("SELECT peer_group FROM peer_metrics").fetchone()[0] == "Other"


def test_peer_groups_and_alert_rules_are_valid_reference_data():
    names = [g.name for g in peer_groups().groups]
    assert len(names) == len(set(names))
    assert alert_rules().lookback_days >= 1
    with pytest.raises(ValueError):
        AlertRules.model_validate({**alert_rules().model_dump(), "enabled": ["no_such_rule"]})


def test_alerts_are_sent_once_and_retried_after_a_slack_failure(pipeline_con):
    con = pipeline_con
    refresh_analytics(con)
    con.execute("""INSERT INTO pipeline_runs VALUES (?, 'publish', 'failed', ?, now(), now())""",
                [f"{PIPELINE_RUN}:publish", json.dumps({"error": "AccessDenied"})])
    con.execute("""INSERT INTO data_issues (issue_id, issue_type, ticker, detail) VALUES
                   ('restatement:x', 'restatement_detected', 'ACME', 'revenue FY2024 changed')""")
    sent = []

    def broken(url, json, timeout):
        raise ConnectionError("slack down")

    with pytest.raises(ConnectionError):
        run_alerts(con, "https://hooks.example/x", post=broken)
    assert con.execute("SELECT count(*) FROM alerts WHERE sent_at IS NULL").fetchone()[0] >= 3

    class Ok:
        def raise_for_status(self):
            pass

    def ok(url, json, timeout):
        sent.append(json["text"])
        return Ok()

    out = run_alerts(con, "https://hooks.example/x", post=ok)
    rules = {a.split("] ")[0] for a in out["alerts"]}
    assert out["delivered"] >= 3 and out["channel"] == "slack" and len(sent) == 1
    assert "[error] publish failed in run" in sent[0] and "AccessDenied" in sent[0]
    assert "restatement detected: ACME" in sent[0] and "waiting for review" in sent[0]
    assert rules == {"[error", "[warn", "[info"}
    # nothing new: nothing sent
    assert run_alerts(con, "https://hooks.example/x", post=ok)["delivered"] == 0 and len(sent) == 1


def test_stale_data_lookback_and_cost_spike(pipeline_con):
    con = pipeline_con
    refresh_analytics(con)
    later = datetime.now(timezone.utc) + timedelta(days=30)
    assert "stale_data" not in alert_rules().enabled  # on demand by default: no alert for a quiet week
    daily = alert_rules().model_copy(update={"enabled": [*alert_rules().enabled, "stale_data"]})
    ids = {a["alert_id"].split(":")[0] for a in candidate_alerts(con, rules=daily, now=later)}
    assert "stale_data" in ids                      # no ingest ever succeeded in this database
    assert "review_queue" not in ids                 # older than the lookback: not replayed
    con.execute("DELETE FROM run_metrics")
    for i, cost in enumerate([0.5, 0.6, 0.55, 5.0]):
        con.execute("INSERT INTO run_metrics (run_id, started_at, cost_usd, llm_calls, llm_failures) "
                    "VALUES (?, now() - INTERVAL (4 - ?) HOUR, ?, 10, 0)", [f"r{i}", i, cost])
    spikes = [a for a in candidate_alerts(con) if a["rule"] == "cost_spike"]
    assert [a["run_id"] for a in spikes] == ["r3"]
    assert "$5.00" in format_message(spikes)


def test_cli_monitor_and_all_alerts_even_when_a_step_fails(pipeline_con, monkeypatch, capsys):
    monkeypatch.setattr("src.config.SLACK_WEBHOOK_URL", None)  # never post to a real channel from tests
    monkeypatch.setattr("src.config.ALERT_SNS_TOPIC_ARN", None)
    cli.main(["monitor", "--run-id", PIPELINE_RUN])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "success" and out["result"]["channel"] == "log"
    assert pipeline_con.execute("SELECT count(*) FROM run_metrics").fetchone()[0] == 1

    called = []

    def fake_step(con, cmd, run_id, a):
        called.append(cmd)
        return {}, ("failed" if cmd == "ingest" else "success")

    monkeypatch.setattr(cli, "_run_step", fake_step)
    monkeypatch.setattr(cli, "LAKE_URI", "")
    with pytest.raises(SystemExit):
        cli.main(["all"])
    assert called == ["ingest", "monitor"]  # the chain stopped at ingest, and monitor still ran


class FakeSNS:
    def __init__(self):
        self.sent = []

    def publish(self, TopicArn, Subject, Message):
        self.sent.append({"topic": TopicArn, "subject": Subject, "message": Message})
        return {"MessageId": "m1"}


def test_alerts_by_email_through_sns(pipeline_con):
    con, sns = pipeline_con, FakeSNS()
    refresh_analytics(con)
    con.execute("""INSERT INTO pipeline_runs VALUES (?, 'publish', 'failed', ?, now(), now())""",
                [f"{PIPELINE_RUN}:publish", json.dumps({"error": "AccessDenied " + "x" * 200})])
    out = run_alerts(con, sns_client=sns, topic_arn="arn:aws:sns:us-east-2:1:fin-recon-alerts")
    assert out["channel"] == "email" and len(sns.sent) == 1
    mail = sns.sent[0]
    assert mail["topic"].endswith("fin-recon-alerts") and len(mail["subject"]) < 100 and "\n" not in mail["subject"]
    assert mail["subject"].startswith("AI-Assisted SEC Financial Reconciliation: ") and mail["subject"].endswith("new alerts (error)")
    assert "[error] publish failed" in mail["message"] and "alert_rules.yaml" in mail["message"]
    assert run_alerts(con, sns_client=sns, topic_arn="arn:x")["delivered"] == 0 and len(sns.sent) == 1


def test_cli_test_alert_goes_through_sns(pipeline_con, monkeypatch, capsys):
    sns = FakeSNS()

    class Session:
        def client(self, name):
            assert name == "sns"
            return sns

    monkeypatch.setattr("src.config.SLACK_WEBHOOK_URL", None)
    monkeypatch.setattr("src.config.ALERT_SNS_TOPIC_ARN", "arn:aws:sns:us-east-2:1:fin-recon-alerts")
    monkeypatch.setattr("src.lake.aws.session", lambda: Session())
    cli.main(["monitor", "--test-alert", "--run-id", PIPELINE_RUN])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "success" and out["result"]["test_alert_sent_to"] == ["email"]
    assert sns.sent[0]["subject"] == "AI-Assisted SEC Financial Reconciliation [info]: test alert: delivery works"
    assert out["result"]["channel"] == "email" and len(sns.sent) == 2  # the test, then the real alerts
