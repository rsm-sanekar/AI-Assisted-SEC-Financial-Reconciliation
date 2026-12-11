"""Alerts: turn what the run log and data say into messages a person sees once.

Rules and thresholds live in reference_data/alert_rules.yaml. Each alert has a stable id built from the rule
and what it is about (a run and step, a check, a data issue), so running `monitor` again never repeats an
alert. Delivery: one email per monitor run through an AWS SNS topic (ALERT_SNS_TOPIC_ARN), and/or one Slack
message (SLACK_WEBHOOK_URL); with neither, alerts are only recorded in the alerts table and printed. If any
channel fails, the alerts stay unsent and are retried next time.
"""
from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone

from src.db import upsert
from src.reference_data import AlertRules, alert_rules

SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}


def _utc_naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _error_text(detail: str | None) -> str:
    try:
        d = json.loads(detail or "{}")
    except ValueError:
        return (detail or "")[:300]
    if isinstance(d, dict):
        if d.get("error"):
            return str(d["error"])[:300]
        if d.get("blocking_failures") or d.get("engines_disagree"):
            return json.dumps({k: d.get(k) for k in ("blocking_failures", "engines_disagree")}, default=str)[:300]
    return ""


def candidate_alerts(con, rules: AlertRules | None = None, now: datetime | None = None) -> list[dict]:
    """Every alert the rules raise right now, new or already sent. Needs run_metrics to be fresh."""
    rules = rules or alert_rules()
    now = _utc_naive(now or datetime.now(timezone.utc))
    cutoff = now - timedelta(days=rules.lookback_days)
    on = set(rules.enabled)
    out: list[dict] = []

    def add(rule, severity, key, title, detail="", run_id=None):
        if rule in on:
            out.append({"alert_id": f"{rule}:{key}", "rule": rule, "severity": severity, "title": title,
                        "detail": detail, "run_id": run_id})

    for rid, step, detail in con.execute("""SELECT run_id, step, detail FROM pipeline_runs
                                            WHERE status = 'failed' AND coalesce(finished_at, started_at) >= ?""",
                                         [cutoff]).fetchall():
        run = rid.split(":", 1)[0]
        add("step_failed", "error", rid, f"{step} failed in run {run}", _error_text(detail), run)

    for run, engine, check, n in con.execute("""SELECT run_id, engine, check_name, failing_rows FROM quality_results
                                                WHERE NOT passed AND severity = 'error' AND checked_at >= ?""",
                                             [cutoff]).fetchall():
        add("quality_failed", "error", f"{run}:{engine}:{check}",
            f"quality check {check} failed on {engine} in run {run}", f"{n} failing rows", run)

    for issue_id, kind, ticker, detail in con.execute("""SELECT issue_id, issue_type, ticker, detail FROM data_issues
                                                         WHERE status = 'open' AND detected_at >= ?""",
                                                      [cutoff]).fetchall():
        add("data_issue", "warn", issue_id, f"{kind.replace('_', ' ')}: {ticker or 'unknown company'}",
            (detail or "")[:300])

    if con.execute("SELECT count(*) FROM pipeline_runs").fetchone()[0]:
        last = con.execute("""SELECT max(finished_at) FROM pipeline_runs
                              WHERE step = 'ingest' AND status = 'success'""").fetchone()[0]
        if last is None or now - last > timedelta(hours=rules.stale_ingest_hours):
            since = "never" if last is None else f"{(now - last).total_seconds() / 3600:.0f} hours ago"
            add("stale_data", "warn", now.date().isoformat(), "no fresh SEC data",
                f"last successful ingest: {since} (limit {rules.stale_ingest_hours:g} h)")

    runs = con.execute("""SELECT run_id, started_at, cost_usd, llm_calls, llm_failures FROM run_metrics
                          ORDER BY started_at""").fetchall()
    for i, (run, started, cost, calls, failures) in enumerate(runs):
        if started is None or started < cutoff:
            continue
        earlier = [r[2] for r in runs[:i] if r[2]]
        if cost and earlier:
            limit = max(rules.cost_spike.min_usd, rules.cost_spike.multiple_of_median * statistics.median(earlier))
            if cost > limit:
                add("cost_spike", "warn", run, f"model cost ${cost:.2f} in run {run}",
                    f"above ${limit:.2f} ({rules.cost_spike.multiple_of_median:g}x the median of earlier runs)", run)
        if calls and failures / calls > rules.max_llm_failure_rate:
            add("llm_failures", "warn", run, f"{failures} of {calls} model calls failed in run {run}", "", run)

    for run, n in con.execute("""SELECT r.run_id, count(*) FROM reconciliation_results r
                                 WHERE r.needs_review AND r.review_status = 'pending' AND r.created_at >= ?
                                 GROUP BY 1""", [cutoff]).fetchall():
        add("review_queue", "info", run, f"{n} rows waiting for review in run {run}", "", run)

    return sorted(out, key=lambda a: (SEVERITY_ORDER[a["severity"]], a["alert_id"]))


def format_message(alerts: list[dict]) -> str:
    lines = [f"AI-Assisted SEC Financial Reconciliation: {len(alerts)} new alert{'s' if len(alerts) != 1 else ''}"]
    for a in alerts:
        lines.append(f"[{a['severity']}] {a['title']}" + (f": {a['detail']}" if a["detail"] else ""))
    return "\n".join(lines)


def subject_line(alerts: list[dict]) -> str:
    """Email subject: plain one-line text, under SNS's 100-character limit."""
    worst = min((a["severity"] for a in alerts), key=SEVERITY_ORDER.get)
    s = f"AI-Assisted SEC Financial Reconciliation: {len(alerts)} new alert{'s' if len(alerts) != 1 else ''} ({worst})"
    if len(alerts) == 1:
        s = f"AI-Assisted SEC Financial Reconciliation [{worst}]: {alerts[0]['title']}"
    return s.encode("ascii", "ignore").decode()[:99]


EMAIL_FOOTER = ("\n\nSent by `python -m src.cli monitor`. Rules and thresholds: reference_data/alert_rules.yaml. "
                "Details: the app's Pipeline health page.")


def send_sns(client, topic_arn: str, subject: str, text: str) -> None:
    client.publish(TopicArn=topic_arn, Subject=subject, Message=text + EMAIL_FOOTER)


def send_slack(webhook_url: str, text: str, post=None) -> None:
    if post is None:
        import requests
        post = requests.post
    resp = post(webhook_url, json={"text": text}, timeout=10)
    resp.raise_for_status()


def deliver(alerts: list[dict], webhook_url: str | None = None, post=None, sns_client=None,
            topic_arn: str | None = None) -> list[str]:
    """Send one message per configured channel. Returns the channels used; raises if one refuses."""
    channels = []
    if topic_arn and sns_client is not None:
        send_sns(sns_client, topic_arn, subject_line(alerts), format_message(alerts))
        channels.append("email")
    if webhook_url:
        send_slack(webhook_url, format_message(alerts), post)
        channels.append("slack")
    return channels or ["log"]


def run_alerts(con, webhook_url: str | None = None, rules: AlertRules | None = None, now: datetime | None = None,
               post=None, sns_client=None, topic_arn: str | None = None) -> dict:
    """Record new alerts and deliver the ones not yet sent. Returns a summary; raises if a channel refuses."""
    now_utc = now or datetime.now(timezone.utc)
    candidates = candidate_alerts(con, rules, now_utc)
    known = dict(con.execute("SELECT alert_id, sent_at IS NOT NULL FROM alerts").fetchall())
    new = [a for a in candidates if a["alert_id"] not in known]
    upsert(con, "alerts", [{**a, "first_seen_at": now_utc, "sent_at": None, "channel": None} for a in new], ["alert_id"])
    unsent = [a for a in candidates if not known.get(a["alert_id"], False)]
    channel = "+".join(c for c in (("email" if topic_arn and sns_client is not None else ""),
                                   ("slack" if webhook_url else "")) if c) or "log"
    if unsent:
        deliver(unsent, webhook_url, post, sns_client, topic_arn)
        con.execute(f"""UPDATE alerts SET sent_at = ?, channel = ?
                        WHERE alert_id IN ({", ".join("?" for _ in unsent)})""",
                    [now_utc, channel] + [a["alert_id"] for a in unsent])
    return {"active": len(candidates), "new": len(new), "delivered": len(unsent), "channel": channel,
            "by_severity": {s: sum(a["severity"] == s for a in unsent) for s in SEVERITY_ORDER},
            "alerts": [f"[{a['severity']}] {a['title']}" for a in unsent]}
