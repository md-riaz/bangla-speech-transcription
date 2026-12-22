"""Numbers shared by the dashboard and the email reports, so that they always agree.

Every period is half-open [start, end) on calls.started_at. Averages, splits, agent figures,
top issues and needs-attention counts include only analysed calls that were conversations.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

SATISFACTION = ("satisfied", "neutral", "dissatisfied", "unclear")
RESOLUTION = ("resolved", "unresolved", "escalated", "partial")
FLAG_MAX_CHARS = 80

_IN_PERIOD = "c.started_at >= %(start)s AND c.started_at < %(end)s"
_CONVERSATIONS = (
    "FROM calls c JOIN analyses a ON a.call_id = c.id "
    f"WHERE c.status = 'done' AND a.is_conversation AND {_IN_PERIOD}"
)
_AGENT = "COALESCE(NULLIF(btrim(c.agent_name), ''), 'Unknown')"


def day_range(day: date, tz: str) -> tuple[datetime, datetime]:
    """The local calendar day as aware datetimes. Not always 24 hours long (DST)."""
    zone = ZoneInfo(tz)
    return (
        datetime.combine(day, time(), zone),
        datetime.combine(day + timedelta(days=1), time(), zone),
    )


def _float(value) -> Optional[float]:
    return None if value is None else float(value)


def period_stats(conn, start: datetime, end: datetime) -> dict:
    period = {"start": start, "end": end}
    counts = conn.execute(
        "SELECT count(*) AS total, "
        "count(*) FILTER (WHERE c.status = 'done') AS done, "
        "count(*) FILTER (WHERE c.status IN ('pending', 'processing')) AS pending, "
        "count(*) FILTER (WHERE c.status = 'failed') AS failed "
        f"FROM calls c WHERE {_IN_PERIOD}",
        period,
    ).fetchone()
    columns = ["count(*) AS conversations", "avg(a.agent_score) AS avg_score",
               "count(*) FILTER (WHERE a.needs_attention) AS needs_attention"]
    columns += [f"count(*) FILTER (WHERE a.customer_satisfaction = '{v}') AS {v}"
                for v in SATISFACTION]
    columns += [f"count(*) FILTER (WHERE a.resolution = '{v}') AS {v}" for v in RESOLUTION]
    row = conn.execute(f"SELECT {', '.join(columns)} {_CONVERSATIONS}", period).fetchone()
    return {
        **counts,
        "conversations": row["conversations"],
        "avg_score": _float(row["avg_score"]),
        "satisfaction": {v: row[v] for v in SATISFACTION},
        "resolution": {v: row[v] for v in RESOLUTION},
        "needs_attention": row["needs_attention"],
    }


def agent_stats(conn, start: datetime, end: datetime) -> list[dict]:
    """One row per agent, busiest first. `calls` is the number of conversations."""
    period = {"start": start, "end": end}
    agents = conn.execute(
        f"SELECT {_AGENT} AS agent_name, count(*) AS calls, avg(a.agent_score) AS avg_score, "
        "count(*) FILTER (WHERE a.customer_satisfaction = 'satisfied') AS satisfied, "
        "count(*) FILTER (WHERE a.customer_satisfaction = 'dissatisfied') AS dissatisfied, "
        "count(*) FILTER (WHERE a.needs_attention) AS needs_attention "
        f"{_CONVERSATIONS} GROUP BY 1 ORDER BY calls DESC, 1",
        period,
    ).fetchall()
    flags: dict[str, list[str]] = {}
    for row in conn.execute(
        f"SELECT {_AGENT} AS agent_name, btrim(f.flag) AS flag, count(*) AS n "
        "FROM calls c JOIN analyses a ON a.call_id = c.id "
        "CROSS JOIN LATERAL jsonb_array_elements_text(a.agent_flags) AS f(flag) "
        f"WHERE c.status = 'done' AND a.is_conversation AND {_IN_PERIOD} "
        "AND btrim(f.flag) <> '' GROUP BY 1, 2 ORDER BY n DESC, 2",
        period,
    ):
        top = flags.setdefault(row["agent_name"], [])
        if len(top) < 3:
            top.append(_shorten(row["flag"]))
    return [
        {**a, "avg_score": _float(a["avg_score"]), "top_flags": flags.get(a["agent_name"], [])}
        for a in agents
    ]


def _shorten(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= FLAG_MAX_CHARS else text[: FLAG_MAX_CHARS - 1].rstrip() + "…"


def daily_trend(conn, start: datetime, end: datetime, tz: str) -> list[dict]:
    """One row per local day. `calls` counts all calls; `avg_score` only conversations."""
    rows = conn.execute(
        "SELECT (c.started_at AT TIME ZONE %(tz)s)::date AS day, count(*) AS calls, "
        "avg(a.agent_score) FILTER (WHERE c.status = 'done' AND a.is_conversation) AS avg_score "
        "FROM calls c LEFT JOIN analyses a ON a.call_id = c.id "
        f"WHERE {_IN_PERIOD} GROUP BY 1",
        {"start": start, "end": end, "tz": tz},
    ).fetchall()
    by_day = {r["day"]: r for r in rows}
    trend = []
    day = start.astimezone(ZoneInfo(tz)).date()
    while day_range(day, tz)[0] < end:
        row = by_day.get(day)
        trend.append({
            "day": day,
            "calls": row["calls"] if row else 0,
            "avg_score": _float(row["avg_score"]) if row else None,
        })
        day += timedelta(days=1)
    return trend


def top_issues(conn, start: datetime, end: datetime, limit: int = 5) -> list[dict]:
    return conn.execute(
        f"SELECT a.issue_category, count(*) AS count {_CONVERSATIONS} "
        "GROUP BY 1 ORDER BY count DESC, 1 LIMIT %(limit)s",
        {"start": start, "end": end, "limit": limit},
    ).fetchall()


def attention_calls(conn, start: datetime, end: datetime, limit: int = 20) -> list[dict]:
    """Calls flagged needs_attention, newest first. `id` is the call id."""
    # calls.* comes last so that its created_at wins over the analysis one.
    return conn.execute(
        "SELECT a.*, c.* FROM calls c JOIN analyses a ON a.call_id = c.id "
        f"WHERE c.status = 'done' AND a.is_conversation AND a.needs_attention AND {_IN_PERIOD} "
        "ORDER BY c.started_at DESC, c.id DESC LIMIT %(limit)s",
        {"start": start, "end": end, "limit": limit},
    ).fetchall()
