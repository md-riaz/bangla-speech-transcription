import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from callmonitor import stats

DHAKA = ZoneInfo("Asia/Dhaka")
NOON = datetime(2026, 3, 10, 12, 0, tzinfo=DHAKA)


def add_call(db, started=NOON, status="done", agent="রহিম", analysis=True, **fields):
    """Insert a synthetic call, with an analysis when it is done. Returns the call id."""
    ident = uuid.uuid4()
    ended = fields.pop("ended", started + timedelta(minutes=3))
    call_id = db.execute(
        "INSERT INTO calls (xml_cdr_uuid, direction, agent_name, queue_name, started_at, "
        "ended_at, duration_seconds, record_path, record_name, status) "
        "VALUES (%s, 'inbound', %s, 'সাপোর্ট', %s, %s, 180, '/rec', %s, %s) RETURNING id",
        (ident, agent, started, ended, f"{ident}.wav", status),
    ).fetchone()["id"]
    if status != "done" or not analysis:
        return call_id
    values = {
        "is_conversation": True, "call_summary": "গ্রাহক ইন্টারনেট সংযোগ নিয়ে জানতে চান।",
        "issue_category": "internet", "issue_summary": "x", "resolution": "resolved",
        "resolution_note": "x", "customer_sentiment": "neutral", "sentiment_score": 5,
        "customer_satisfaction": "satisfied", "satisfaction_reason": "x", "agent_score": 80,
        "agent_flags": [], "coaching_tip": "x", "needs_attention": False,
        "attention_reason": None, "model": "test", **fields,
    }
    if not values["is_conversation"]:
        values.update(agent_score=None, customer_satisfaction=None)
    values["agent_flags"] = Jsonb(values["agent_flags"])
    columns = ", ".join(["call_id", *values])
    marks = ", ".join(["%s"] * (len(values) + 1))
    db.execute(f"INSERT INTO analyses ({columns}) VALUES ({marks})", (call_id, *values.values()))
    return call_id


def test_day_range_follows_dst():
    start, end = stats.day_range(date(2026, 3, 8), "America/New_York")
    assert end.timestamp() - start.timestamp() == 23 * 3600
    start, end = stats.day_range(date(2026, 3, 10), "Asia/Dhaka")
    assert start.isoformat() == "2026-03-10T00:00:00+06:00"
    assert end.isoformat() == "2026-03-11T00:00:00+06:00"


def test_period_stats_excludes_non_conversations_from_averages(db):
    start, end = stats.day_range(date(2026, 3, 10), "Asia/Dhaka")
    add_call(db, started=start, agent_score=90)
    add_call(db, agent_score=60, customer_satisfaction="dissatisfied", resolution="escalated",
             needs_attention=True)
    add_call(db, is_conversation=False, needs_attention=True, resolution="unresolved")
    add_call(db, status="pending")
    add_call(db, status="processing")
    add_call(db, status="failed")
    add_call(db, started=end, agent_score=0)  # end is exclusive
    s = stats.period_stats(db, start, end)
    assert (s["total"], s["done"], s["pending"], s["failed"]) == (6, 3, 2, 1)
    assert s["conversations"] == 2 and s["avg_score"] == 75.0
    assert s["satisfaction"] == {"satisfied": 1, "neutral": 0, "dissatisfied": 1, "unclear": 0}
    assert s["resolution"] == {"resolved": 1, "unresolved": 0, "escalated": 1, "partial": 0}
    assert s["needs_attention"] == 1 == len(stats.attention_calls(db, start, end))


def test_empty_period(db):
    start, end = stats.day_range(date(2026, 3, 10), "Asia/Dhaka")
    s = stats.period_stats(db, start, end)
    assert s["total"] == 0 and s["avg_score"] is None
    assert stats.agent_stats(db, start, end) == []
    assert stats.top_issues(db, start, end) == []


def test_agent_stats(db):
    start, end = stats.day_range(date(2026, 3, 10), "Asia/Dhaka")
    add_call(db, agent_score=70, agent_flags=["a", "b", "c", "দীর্ঘ " * 40])
    add_call(db, agent_score=90, agent_flags=["c", "d", "দীর্ঘ " * 40])
    add_call(db, agent=None, agent_score=50)
    add_call(db, agent=None, is_conversation=False, agent_flags=["voicemail"])
    first, second = stats.agent_stats(db, start, end)
    assert first["agent_name"] == "রহিম" and first["calls"] == 2 and first["avg_score"] == 80.0
    assert len(first["top_flags"]) == 3 and first["top_flags"][0] == "c"
    assert all(len(f) <= stats.FLAG_MAX_CHARS for f in first["top_flags"])
    assert second["agent_name"] == "Unknown" and second["calls"] == 1
    assert second["top_flags"] == []


def test_daily_trend_top_issues_and_attention_order(db):
    start = stats.day_range(date(2026, 3, 9), "Asia/Dhaka")[0]
    end = stats.day_range(date(2026, 3, 11), "Asia/Dhaka")[1]
    old = add_call(db, started=start + timedelta(minutes=5), needs_attention=True)
    new = add_call(db, needs_attention=True, issue_category="billing")
    add_call(db, is_conversation=False, issue_category="voicemail")
    add_call(db, status="pending")
    trend = stats.daily_trend(db, start, end, "Asia/Dhaka")
    assert [(t["day"].day, t["calls"], t["avg_score"]) for t in trend] == [
        (9, 1, 80.0), (10, 3, 80.0), (11, 0, None)]
    assert stats.top_issues(db, start, end) == [
        {"issue_category": "billing", "count": 1}, {"issue_category": "internet", "count": 1}]
    rows = stats.attention_calls(db, start, end)
    assert [r["id"] for r in rows] == [new, old]
    assert rows[0]["call_id"] == new and rows[0]["call_summary"]
