"""Server-rendered dashboard."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import auth
from .settings import Settings

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
PUBLIC_PATHS = frozenset({"/login", "/healthz"})  # static files are a mount, outside the guard
SESSION_SECONDS = 12 * 3600
PAGE_SIZE = 50
LOW_SAMPLE = 10
STALE_POLL = timedelta(minutes=15)
BACKLOG_AGE = timedelta(hours=1)
FAILED_WINDOW = timedelta(days=7)
MAX_PERIOD_DAYS = 366

LABELS = {
    "direction": {"inbound": "Inbound", "outbound": "Outbound", "local": "Internal"},
    "status": {"pending": "Waiting", "processing": "Processing", "done": "Analysed",
               "failed": "Failed"},
    "satisfaction": {"satisfied": "Satisfied", "neutral": "Neutral",
                     "dissatisfied": "Dissatisfied", "unclear": "Unclear"},
    "resolution": {"resolved": "Resolved", "partial": "Partly resolved",
                   "unresolved": "Unresolved", "escalated": "Escalated"},
    "sentiment": {"satisfied": "Satisfied", "neutral": "Neutral", "frustrated": "Frustrated",
                  "angry": "Angry"},
    "category": {"billing": "Billing", "technical": "Technical", "sales": "Sales",
                 "complaint": "Complaint", "inquiry": "Inquiry", "other": "Other"},
    "criteria": {"greeting": "Greeting", "listening": "Listening", "knowledge": "Knowledge",
                 "politeness": "Politeness", "resolution": "Resolution"},
    "email_kind": {"daily": "Daily report", "weekly": "Weekly report", "alert": "Call alert",
                   "test": "Test message"},
    "email_status": {"pending": "Waiting to send", "sent": "Sent", "failed": "Failed"},
}
NOTICES = {
    "retried": "The call is back in the queue.",
    "reanalyzed": "The call will be analysed again.",
    "unchanged": "Nothing changed: the call is no longer in a state that allows this.",
}
MEDIA_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg",
               ".oga": "audio/ogg", ".opus": "audio/ogg", ".m4a": "audio/mp4",
               ".flac": "audio/flac", ".webm": "audio/webm"}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


class LoginRequired(Exception):
    pass


class BadCsrfToken(Exception):
    pass


class SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        static = scope["path"].startswith("/static/")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                if not static:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _local_time(value, zone, fmt="%d %b %Y, %H:%M"):
    return value.astimezone(zone).strftime(fmt) if value else "–"


def _duration(seconds) -> str:
    if seconds is None:
        return "–"
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def _score(value) -> str:
    if value is None:
        return "–"
    return f"{value:.1f}".removesuffix(".0") if isinstance(value, float) else str(value)


def _language_code(name: str) -> str:
    return {"bangla": "bn", "bengali": "bn", "bn": "bn", "english": "en", "en": "en"}.get(
        name.strip().lower(), "bn"
    )


def _make_templates(settings: Settings) -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    env = templates.env
    env.filters["local"] = lambda v, fmt="%d %b %Y, %H:%M": _local_time(v, settings.zone, fmt)
    env.filters["duration"] = _duration
    env.filters["score"] = _score
    env.filters["label"] = lambda v, group: LABELS[group].get(v, v) if v else "–"
    env.globals.update(
        LABELS=LABELS, LOW_SAMPLE=LOW_SAMPLE, timezone_name=settings.tz,
        analysis_lang=_language_code(settings.analysis_language),
        call_lang=_language_code(settings.call_language),
    )
    return templates


def _int(value: str, low: int, high: int):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _date(value: str):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return day if 2000 <= day.year <= 2100 else None


def _text(value: str) -> str:
    return (value or "").replace("\x00", "").strip()[:200]


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _period(request: Request, settings: Settings) -> dict:
    """The date range for the overview and agents pages; the last 7 days by default."""
    from . import stats

    today = datetime.now(settings.zone).date()
    first = _date(request.query_params.get("from", ""))
    last = _date(request.query_params.get("to", ""))
    last = last or today
    first = first or last - timedelta(days=6)
    if first > last:
        first, last = last, first
    first = max(first, last - timedelta(days=MAX_PERIOD_DAYS - 1))
    presets = [("Today", today, today),
               ("Yesterday", today - timedelta(1), today - timedelta(1)),
               ("Last 7 days", today - timedelta(6), today),
               ("Previous 7 days", today - timedelta(7), today - timedelta(1)),
               ("Last 30 days", today - timedelta(29), today)]
    return {
        "from": first, "to": last,
        "start": stats.day_range(first, settings.tz)[0],
        "end": stats.day_range(last, settings.tz)[1],
        "presets": [{"name": n, "query": urlencode({"from": a, "to": b}),
                     "current": (a, b) == (first, last)} for n, a, b in presets],
    }


def _bars(days: list[dict], key: str, top: float) -> list[dict]:
    """Bar geometry in a 1000 x 100 box."""
    slot = 1000 / max(len(days), 1)
    bars = []
    for i, row in enumerate(days):
        value = row[key]
        if value is None:
            continue
        height = 100 * value / top if top else 0
        bars.append({"x": round(i * slot + slot * 0.1, 2), "width": round(slot * 0.8, 2),
                     "y": round(100 - height, 2), "height": round(height, 2),
                     "day": row["day"], "value": value, "calls": row["calls"]})
    return bars


def _warnings(conn, is_admin: bool) -> list[str]:
    now = datetime.now(timezone.utc)
    state = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM state")}
    found = []
    try:
        last = datetime.fromisoformat(state.get("last_successful_poll", ""))
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    except ValueError:
        last = None
    if last is None or now - last > STALE_POLL:
        if last is None:
            message = "No successful check of the phone system yet. New calls may be missing."
        else:
            minutes = int((now - last).total_seconds() // 60)
            ago = f"{minutes} minutes" if minutes < 120 else f"{minutes // 60} hours"
            message = f"The phone system was last checked {ago} ago. New calls may be missing."
        if is_admin and state.get("last_poll_error"):
            message += f" Last error: {state['last_poll_error']}"
        found.append(message)
    counts = conn.execute(
        "SELECT count(*) FILTER (WHERE status = 'failed' AND created_at >= %s) AS failed, "
        "count(*) FILTER (WHERE status IN ('pending', 'processing') AND created_at < %s) "
        "AS backlog FROM calls",
        (now - FAILED_WINDOW, now - BACKLOG_AGE),
    ).fetchone()
    if counts["failed"]:
        found.append(f"Calls that failed processing in the last 7 days: {counts['failed']}.")
    if counts["backlog"]:
        found.append(f"Calls waiting for more than 1 hour: {counts['backlog']}.")
    return found


# The same rules as callmonitor.stats, so that a figure and the list behind it agree.
_AGENT = "COALESCE(NULLIF(btrim(c.agent_name), ''), 'Unknown')"
_COUNTED = "c.status = 'done' AND a.is_conversation"


def _call_filters(params, settings: Settings):
    """Turn query parameters into SQL conditions. Invalid values are ignored."""
    from . import stats

    where, args, chosen = [], [], {}

    def add(name, value, condition, *values):
        chosen[name] = value
        where.append(condition)
        args.extend(values)

    if day := _date(params.get("from", "")):
        add("from", day.isoformat(), "c.started_at >= %s", stats.day_range(day, settings.tz)[0])
    if day := _date(params.get("to", "")):
        add("to", day.isoformat(), "c.started_at < %s", stats.day_range(day, settings.tz)[1])
    if agent := _text(params.get("agent", "")):
        add("agent", agent, f"{_AGENT} = %s", agent)
    if queue := _text(params.get("queue", "")):
        add("queue", queue, "c.queue_name = %s", queue)
    for name, column, group in (
        ("direction", "c.direction", "direction"),
        ("satisfaction", "a.customer_satisfaction", "satisfaction"),
        ("status", "c.status", "status"),
    ):
        value = params.get(name, "")
        if value in LABELS[group]:
            add(name, value, f"{column} = %s", value)
            if name == "satisfaction":
                where.append(_COUNTED)
    for name, op in (("min_score", ">="), ("max_score", "<=")):
        number = _int(params.get(name, ""), 0, 100)
        if number is not None:
            add(name, number, f"a.agent_score {op} %s", number)
    attention = params.get("attention", "")
    if attention in ("yes", "no"):
        add("attention", attention, "a.needs_attention = %s", attention == "yes")
        where.append(_COUNTED)
    if q := _text(params.get("q", "")):
        pattern = _like(q)
        add("q", q,
            "(t.full_text ILIKE %s OR a.call_summary ILIKE %s OR c.caller_number ILIKE %s "
            "OR c.destination_number ILIKE %s)", *[pattern] * 4)
    return (" WHERE " + " AND ".join(where) if where else ""), args, chosen


_CALLS_FROM = (" FROM calls c LEFT JOIN analyses a ON a.call_id = c.id "
               "LEFT JOIN transcripts t ON t.call_id = c.id")


def _audio_path(settings: Settings, name):
    if not name:
        return None
    root = (Path(settings.data_dir) / "audio").resolve()
    try:
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
    except (OSError, ValueError):
        return None
    return path


def create_app(settings: Settings) -> FastAPI:
    templates = _make_templates(settings)
    by_account = auth.Throttle(limit=5)
    by_ip = auth.Throttle(limit=30)  # higher: a proxy can put many people behind one address
    pool = ConnectionPool(
        kwargs={"host": settings.db_host, "port": settings.db_port, "dbname": settings.db_name,
                "user": settings.db_user, "password": settings.db_password,
                "connect_timeout": 5, "autocommit": True, "row_factory": dict_row},
        min_size=1, max_size=10, timeout=10,
        check=ConnectionPool.check_connection,  # replaces connections broken by a DB restart
        open=False,
    )

    @asynccontextmanager
    async def lifespan(app):
        pool.open()
        try:
            with pool.connection() as conn:
                auth.bootstrap_admin(conn, settings)
            yield
        finally:
            pool.close()

    def load_user(uid, mark):
        with pool.connection() as conn:
            user = conn.execute(
                "SELECT id, email, role, password_hash FROM users WHERE id = %s AND active", (uid,)
            ).fetchone()
        if user is None or auth.fingerprint(user.pop("password_hash")) != mark:
            return None
        return user

    async def guard(request: Request):
        """Applies to every route: login unless the path is public, CSRF token on every write."""
        path = request.url.path
        session = request.session
        user = None
        if path != "/healthz" and "uid" in session:
            if time.time() - session.get("at", 0) < SESSION_SECONDS:
                user = await run_in_threadpool(load_user, session["uid"], session.get("ph"))
            if user is None:
                session.clear()
        request.state.user = user
        if user is None and path not in PUBLIC_PATHS:
            raise LoginRequired
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            form = await request.form()
            if not auth.csrf_valid(session, form.get("csrf_token")):
                raise BadCsrfToken

    def require_admin(request: Request):
        if request.state.user["role"] != "admin":
            raise HTTPException(403)

    def render(request: Request, name: str, status_code: int = 200, **context):
        user = getattr(request.state, "user", None)
        context.update(user=user, csrf=auth.csrf_token(request.session))
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None,
        lifespan=lifespan, dependencies=[Depends(guard)],
    )
    app.state.pool = pool
    app.add_middleware(
        SessionMiddleware, secret_key=settings.secret_key, session_cookie="cm_session",
        max_age=SESSION_SECONDS, same_site="lax", https_only=settings.secure_cookies,
    )
    app.add_middleware(SecurityHeaders)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.exception_handler(LoginRequired)
    def login_required(request: Request, exc):
        if request.url.path.endswith("/audio"):
            return PlainTextResponse("Login required", status_code=401)
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        if request.method != "GET":
            target = "/"
        return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)

    @app.exception_handler(BadCsrfToken)
    def bad_csrf(request: Request, exc):
        message = "This form has expired. Reload the page and try again."
        if request.url.path == "/login":
            return render(request, "login.html", 403, error=message, next="/", email="")
        return render(request, "error.html", 403, title="Request refused", message=message)

    @app.exception_handler(StarletteHTTPException)
    def http_error(request: Request, exc):
        titles = {403: ("Not allowed", "Only administrators can do this."),
                  404: ("Not found", "This page or call does not exist.")}
        title, message = titles.get(exc.status_code, ("Error", str(exc.detail)))
        return render(request, "error.html", exc.status_code, title=title, message=message)

    @app.exception_handler(psycopg.OperationalError)
    @app.exception_handler(PoolTimeout)
    def database_down(request: Request, exc):
        log.error("Database unavailable: %s", type(exc).__name__)
        return PlainTextResponse("The database is not available. Try again shortly.", 503)

    @app.get("/healthz")
    def healthz():
        try:
            with pool.connection(timeout=3) as conn:
                conn.execute("SELECT 1")
        except (psycopg.Error, PoolTimeout):
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/login")
    def login_form(request: Request, next: str = "/"):
        if request.state.user:
            return RedirectResponse(auth.safe_next(next), status_code=303)
        return render(request, "login.html", error=None, next=auth.safe_next(next), email="")

    @app.post("/login")
    def login(request: Request, email: str = Form(""), password: str = Form(""),
              next: str = Form("/")):
        account = email.strip().lower()[:200]
        ip = request.client.host if request.client else "unknown"
        target = auth.safe_next(next)

        def refuse(status, error):
            return render(request, "login.html", status, error=error, next=target, email=email)

        if not (by_ip.take(ip) and by_account.take(account)):
            return refuse(429, "Too many failed attempts. Wait 15 minutes and try again.")
        with pool.connection() as conn:
            user = auth.authenticate(conn, email, password)
        if user is None:
            return refuse(401, "Wrong email or password.")
        by_account.reset(account)
        by_ip.refund(ip)
        request.session.clear()
        request.session.update(
            uid=user["id"], at=int(time.time()), ph=auth.fingerprint(user["password_hash"])
        )
        auth.csrf_token(request.session)
        return RedirectResponse(target, status_code=303)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/")
    def overview(request: Request):
        from . import stats

        period = _period(request, settings)
        start, end = period["start"], period["end"]
        with pool.connection() as conn:
            warnings = _warnings(conn, request.state.user["role"] == "admin")
            totals = stats.period_stats(conn, start, end)
            trend = stats.daily_trend(conn, start, end, settings.tz)
            issues = stats.top_issues(conn, start, end)
            attention = stats.attention_calls(conn, start, end)
        most_calls = max((d["calls"] for d in trend), default=0)
        charts = {"calls": _bars(trend, "calls", most_calls),
                  "score": _bars(trend, "avg_score", 100)}
        return render(request, "overview.html", period=period, warnings=warnings, s=totals,
                      trend=trend, charts=charts, most_calls=most_calls, issues=issues,
                      attention=attention)

    @app.get("/calls")
    def calls(request: Request):
        params = request.query_params
        where, args, chosen = _call_filters(params, settings)
        page = _int(params.get("page", ""), 1, 10**9) or 1
        with pool.connection() as conn:
            total = conn.execute("SELECT count(*) AS n" + _CALLS_FROM + where, args).fetchone()["n"]
            pages = max(1, -(-total // PAGE_SIZE))
            page = min(page, pages)
            rows = conn.execute(
                "SELECT c.id, c.started_at, c.direction, c.agent_name, c.queue_name, "
                "c.caller_number, c.destination_number, c.duration_seconds, c.status, "
                "a.agent_score, a.customer_satisfaction, a.needs_attention, a.is_conversation, "
                "a.call_summary" + _CALLS_FROM + where
                + " ORDER BY c.started_at DESC, c.id DESC LIMIT %s OFFSET %s",
                [*args, PAGE_SIZE, (page - 1) * PAGE_SIZE],
            ).fetchall()
            agents = [r["name"] for r in conn.execute(
                f"SELECT DISTINCT {_AGENT} AS name FROM calls c ORDER BY 1")]
            queues = [r["queue_name"] for r in conn.execute(
                "SELECT DISTINCT queue_name FROM calls WHERE queue_name <> '' ORDER BY 1")]

        def page_url(number):
            return "/calls?" + urlencode({**chosen, "page": number})

        return render(request, "calls.html", calls=rows, total=total, page=page, pages=pages,
                      page_url=page_url, f=chosen, agents=agents, queues=queues)

    def find_call(conn, call_id: int):
        call = None
        if 0 < call_id < 2**63:
            call = conn.execute("SELECT * FROM calls WHERE id = %s", (call_id,)).fetchone()
        if call is None:
            raise HTTPException(404)
        return call

    @app.get("/calls/{call_id:int}")
    def call_detail(request: Request, call_id: int):
        with pool.connection() as conn:
            call = find_call(conn, call_id)
            transcript = conn.execute(
                "SELECT * FROM transcripts WHERE call_id = %s", (call_id,)).fetchone()
            analysis = conn.execute(
                "SELECT * FROM analyses WHERE call_id = %s", (call_id,)).fetchone()
        return render(
            request, "call.html", call=call, transcript=transcript, a=analysis,
            has_audio=_audio_path(settings, call["audio_file"]) is not None,
            notice=NOTICES.get(request.query_params.get("notice", "")),
        )

    @app.get("/calls/{call_id:int}/audio")
    def call_audio(call_id: int):
        with pool.connection() as conn:
            call = find_call(conn, call_id)
        path = _audio_path(settings, call["audio_file"])
        if path is None:
            raise HTTPException(404)
        media_type = MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
        return FileResponse(path, media_type=media_type)

    def admin_action(call_id: int, action: str, done: str):
        from . import jobs

        with pool.connection() as conn:
            find_call(conn, call_id)
            changed = getattr(jobs, action)(conn, call_id)
        notice = done if changed else "unchanged"
        return RedirectResponse(f"/calls/{call_id}?notice={notice}", status_code=303)

    @app.post("/calls/{call_id:int}/retry", dependencies=[Depends(require_admin)])
    def retry(call_id: int):
        return admin_action(call_id, "retry", "retried")

    @app.post("/calls/{call_id:int}/reanalyze", dependencies=[Depends(require_admin)])
    def reanalyze(call_id: int):
        return admin_action(call_id, "reanalyze", "reanalyzed")

    @app.get("/agents")
    def agents(request: Request):
        from . import stats

        period = _period(request, settings)
        with pool.connection() as conn:
            rows = stats.agent_stats(conn, period["start"], period["end"])
        return render(request, "agents.html", period=period, agents=rows)

    @app.get("/emails", dependencies=[Depends(require_admin)])
    def emails(request: Request):
        page = _int(request.query_params.get("page", ""), 1, 10**9) or 1
        with pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, kind, recipients, subject, status, attempts, next_attempt_at, "
                "last_error, created_at, sent_at FROM emails ORDER BY id DESC LIMIT %s OFFSET %s",
                (PAGE_SIZE + 1, (page - 1) * PAGE_SIZE),
            ).fetchall()
        return render(request, "emails.html", emails=rows[:PAGE_SIZE], page=page,
                      more=len(rows) > PAGE_SIZE)

    return app
