from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from test_stats import DHAKA, NOON, add_call

from callmonitor import reports, stats
from callmonitor.db import connect


def at(day, hour, minute=0):
    return datetime(2026, 3, day, hour, minute, tzinfo=DHAKA)


def emails(db):
    return db.execute("SELECT * FROM emails ORDER BY id").fetchall()


def keys(db):
    return [e["dedupe_key"] for e in emails(db)]


def test_daily_report_once_for_the_previous_local_day(db, app_settings):
    add_call(db, started=at(9, 0, 30), agent_score=40)   # 8 March in UTC
    add_call(db, started=at(8, 23, 0), agent_score=90)
    add_call(db, started=at(10, 1, 0), agent_score=10)
    reports.queue_due_reports(db, app_settings, at(10, 8, 59))
    assert keys(db) == []
    reports.queue_due_reports(db, app_settings, at(10, 9, 0))
    # A restart later the same day queues nothing new.
    reports.queue_due_reports(db, app_settings, at(10, 23, 0))
    (mail,) = emails(db)
    assert mail["dedupe_key"] == "daily:2026-03-09"
    assert mail["recipients"] == ["boss@example.test"]
    assert "Total calls: 1\n" in mail["body_text"]
    assert "Average score: 40 (from 1 call, low sample; down 50 from 90.0" in mail["body_text"]
    assert "(low sample)" in mail["body_text"]


def test_existing_report_is_not_rebuilt(db, app_settings, monkeypatch):
    reports.queue_due_reports(db, app_settings, at(10, 9, 0))
    monkeypatch.setattr(reports, "render_report", lambda *a: pytest.fail("rebuilt"))
    reports.queue_due_reports(db, app_settings, at(10, 9, 5))


def test_weekly_report_only_on_its_day(db, app_settings):
    reports.queue_due_reports(db, app_settings, at(14, 10))  # Saturday
    assert keys(db) == ["daily:2026-03-13"]
    add_call(db, started=at(8, 0, 0))
    add_call(db, started=at(14, 23, 59))
    add_call(db, started=at(15, 0, 0))
    reports.queue_due_reports(db, app_settings, at(15, 8))  # Sunday, too early
    reports.queue_due_reports(db, app_settings, at(15, 9))
    assert keys(db)[1:] == ["daily:2026-03-14", "weekly:2026-03-08"]
    assert "Total calls: 2\n" in emails(db)[2]["body_text"]


def test_zero_calls_and_no_previous_average(db, app_settings):
    reports.queue_due_reports(db, app_settings, at(10, 9))
    assert "NO CALLS were recorded" in emails(db)[0]["body_text"]
    assert "No calls were recorded" in emails(db)[0]["body_html"]
    assert reports._change(None, 50.0, "day") == ""
    assert "no score for the previous day" in reports._change(50.0, None, "day")


def test_report_matches_stats_and_escapes_model_output(db, app_settings):
    call_id = add_call(db, needs_attention=True, call_summary="<script>x</script> বিল বেশি",
                       attention_reason="রাগান্বিত", agent="<b>\r\nBcc: x@example.test")
    add_call(db, status="failed")
    add_call(db, status="pending")
    subject, text, html = reports.render_report(db, app_settings, "daily", date(2026, 3, 10), 1)
    s = stats.period_stats(db, *stats.day_range(date(2026, 3, 10), "Asia/Dhaka"))
    assert subject.endswith(f": {s['total']} calls, {s['needs_attention']} need attention")
    assert f"Pending: {s['pending']}\n" in text and f"Failed: {s['failed']}\n" in text
    assert "<script>" not in html and "&lt;script&gt;" in html and "বিল বেশি" in html
    assert "<script>x</script> বিল বেশি" in text
    assert f"http://localhost:8080/calls/{call_id}" in text


def test_no_recipients_queues_nothing(db, app_settings):
    nobody = replace(app_settings, report_recipients=(), alert_recipients=())
    reports.queue_due_reports(db, nobody, at(15, 12))
    assert not reports.queue_alert(db, nobody, add_call(db, needs_attention=True), NOON)
    assert keys(db) == []


@pytest.mark.parametrize("fields", [
    {"needs_attention": True}, {"customer_satisfaction": "dissatisfied"},
    {"customer_sentiment": "angry"}, {"resolution": "escalated"}, {"agent_score": 49},
])
def test_each_alert_rule_sends_exactly_one_alert(db, app_settings, fields):
    call_id = add_call(db, **fields)
    assert reports.queue_alert(db, app_settings, call_id, NOON + timedelta(hours=1))
    assert not reports.queue_alert(db, app_settings, call_id, NOON + timedelta(hours=2))
    (mail,) = emails(db)
    assert mail["dedupe_key"] == f"alert:{call_id}" and mail["recipients"] == ["qa@example.test"]
    assert f"/calls/{call_id}" in mail["body_html"]


def test_calls_that_need_no_alert(db, app_settings):
    now = NOON + timedelta(hours=1)
    fine = add_call(db, agent_score=50)
    voicemail = add_call(db, is_conversation=False, needs_attention=True)
    old = add_call(db, started=NOON - timedelta(hours=30), needs_attention=True)
    for call_id in (fine, voicemail, old, 999_999):
        assert not reports.queue_alert(db, app_settings, call_id, now)
    assert keys(db) == []


def test_alert_stays_in_the_callers_transaction(db, app_settings):
    call_id = add_call(db, needs_attention=True)
    with connect(app_settings) as conn:
        assert reports.queue_alert(conn, app_settings, call_id, NOON)
        assert keys(db) == []
        conn.rollback()
    assert keys(db) == []
