"""Build the daily report, weekly report and call alerts, and put them in the outbox."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import mailer, stats
from .settings import WEEKDAYS, Settings

LOW_SAMPLE = 10
ALERT_MAX_AGE = timedelta(hours=24)
_ATTENTION_LIMIT = 20

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates" / "email"),
    autoescape=select_autoescape(enabled_extensions=("html",), default=False,
                                 default_for_string=False),
    trim_blocks=True,
    lstrip_blocks=True,
)
_env.filters["score"] = lambda v: "n/a" if v is None else f"{v:.1f}".removesuffix(".0")


def queue_due_reports(conn, settings: Settings, now: datetime) -> None:
    """Queue any daily or weekly report that is due at `now` and not queued yet."""
    local = now.astimezone(settings.zone)
    if not settings.report_recipients or local.time() < settings.daily_report_time:
        return
    today = local.date()
    _queue_report(conn, settings, "daily", today - timedelta(days=1), 1)
    if WEEKDAYS[today.weekday()] == settings.weekly_report_day.lower():
        _queue_report(conn, settings, "weekly", today - timedelta(days=7), 7)


def _queue_report(conn, settings: Settings, kind: str, first: date, days: int) -> None:
    key = f"{kind}:{first.isoformat()}"
    with conn.transaction():
        if conn.execute("SELECT 1 FROM emails WHERE dedupe_key = %s", (key,)).fetchone():
            return
        subject, text, html = render_report(conn, settings, kind, first, days)
        mailer.enqueue(conn, kind, key, settings.report_recipients, subject, text, html)


def _change(current, previous, noun: str) -> str:
    if current is None:
        return ""
    if previous is None:
        return f"no score for the previous {noun} to compare with"
    delta = round(current - previous, 1)
    if delta == 0:
        return f"no change from the previous {noun}"
    direction = "up" if delta > 0 else "down"
    return f"{direction} {abs(delta):g} from {previous:.1f} the previous {noun}"


def render_report(conn, settings: Settings, kind: str, first: date,
                  days: int) -> tuple[str, str, str]:
    """(subject, text, html) for the `days` local days starting at `first`."""
    last = first + timedelta(days=days - 1)
    start = stats.day_range(first, settings.tz)[0]
    end = stats.day_range(last, settings.tz)[1]
    previous_start = stats.day_range(first - timedelta(days=days), settings.tz)[0]
    totals = stats.period_stats(conn, start, end)
    previous = stats.period_stats(conn, previous_start, start)
    period = first.isoformat() if days == 1 else f"{first.isoformat()} to {last.isoformat()}"
    title = f"{kind.title()} call report"
    attention = stats.attention_calls(conn, start, end, limit=_ATTENTION_LIMIT)
    context = {
        "title": title,
        "period": period,
        "tz": settings.tz,
        "s": totals,
        "change": _change(totals["avg_score"], previous["avg_score"],
                          "day" if days == 1 else "week"),
        "agents": stats.agent_stats(conn, start, end),
        "issues": stats.top_issues(conn, start, end),
        "attention": [_call_view(settings, c) for c in attention],
        "low_sample": LOW_SAMPLE,
        "dashboard_url": settings.public_url.rstrip("/") + "/",
    }
    count = totals["total"]
    subject = f"{title}, {period}: {count} call{'' if count == 1 else 's'}"
    if totals["needs_attention"]:
        subject += f", {totals['needs_attention']} need attention"
    return subject, _render("report.txt", context), _render("report.html", context)


def _render(name: str, context: dict) -> str:
    return _env.get_template(name).render(context)


def _call_view(settings: Settings, call: dict) -> dict:
    return {
        **call,
        "when": call["started_at"].astimezone(settings.zone).strftime("%Y-%m-%d %H:%M"),
        "agent": call["agent_name"] or "Unknown",
        "url": f"{settings.public_url.rstrip('/')}/calls/{call['id']}",
    }


def _alert_reasons(settings: Settings, call: dict) -> list[str]:
    score = call["agent_score"]
    rules = (
        (call["needs_attention"], "Marked as needing attention"),
        (call["customer_satisfaction"] == "dissatisfied", "Customer dissatisfied"),
        (call["customer_sentiment"] == "angry", "Customer angry"),
        (call["resolution"] == "escalated", "Call escalated"),
        (score is not None and score < settings.alert_score_below,
         f"Score below {settings.alert_score_below}"),
    )
    return [reason for matched, reason in rules if matched]


def queue_alert(conn, settings: Settings, call_id: int, now: datetime) -> bool:
    """Queue the alert for a freshly analysed call, inside the caller's transaction."""
    if not settings.alert_recipients:
        return False
    call = conn.execute(
        "SELECT a.*, c.* FROM calls c JOIN analyses a ON a.call_id = c.id WHERE c.id = %s",
        (call_id,),
    ).fetchone()
    if not call or not call["is_conversation"] or now - call["ended_at"] > ALERT_MAX_AGE:
        return False
    reasons = _alert_reasons(settings, call)
    if not reasons:
        return False
    view = _call_view(settings, call)
    context = {"call": view, "reasons": reasons, "tz": settings.tz}
    score = "" if call["agent_score"] is None else f", score {call['agent_score']}"
    subject = f"Call alert: {view['agent']}{score} ({view['when']})"
    return mailer.enqueue(conn, "alert", f"alert:{call_id}", settings.alert_recipients, subject,
                          _render("alert.txt", context), _render("alert.html", context))
