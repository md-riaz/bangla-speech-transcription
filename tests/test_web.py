import json
import re
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("psycopg_pool")

from fastapi.testclient import TestClient

import callmonitor
from callmonitor import auth, web

PASSWORD = "correct horse battery"
NOW = datetime.now(timezone.utc)


def add_call(db, **over):
    analysis = over.pop("analysis", {})
    segments = over.pop("segments", None)
    call = {
        "xml_cdr_uuid": uuid.uuid4(), "direction": "inbound", "agent_name": "রহিম",
        "queue_name": "Support", "caller_number": "01700000000", "destination_number": "100",
        "started_at": NOW, "duration_seconds": 90, "status": "done", "audio_file": None,
        **over,
    }
    call["ended_at"] = call["started_at"] + timedelta(seconds=90)
    call["record_path"], call["record_name"] = "/r", f"{call['xml_cdr_uuid']}.wav"
    call_id = db.execute(
        f"INSERT INTO calls ({', '.join(call)}) VALUES ({', '.join(['%s'] * len(call))}) "
        "RETURNING id", list(call.values()),
    ).fetchone()["id"]
    if segments is not None:
        db.execute(
            "INSERT INTO transcripts (call_id, full_text, segments, model) VALUES (%s,%s,%s,'m')",
            (call_id, " ".join(s["text"] for s in segments), json.dumps(segments)),
        )
    if analysis is not None:
        row = {
            "call_id": call_id, "is_conversation": True, "call_summary": "বিল নিয়ে কথা হয়েছে।",
            "issue_category": "billing", "issue_summary": "বিল", "resolution": "resolved",
            "resolution_note": "ঠিক করা হয়েছে", "customer_sentiment": "neutral",
            "sentiment_score": 3, "customer_satisfaction": "satisfied",
            "satisfaction_reason": "ধন্যবাদ দিয়েছেন", "agent_score": 80,
            "criteria": json.dumps({k: 16 for k in web.LABELS["criteria"]}),
            "coaching_tip": "নাম বলুন", "needs_attention": False, "model": "m", **analysis,
        }
        db.execute(
            f"INSERT INTO analyses ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
            list(row.values()),
        )
    return call_id


@pytest.fixture
def client(app_settings, db):
    auth.create_user(db, "admin@example.test", PASSWORD, "admin")
    auth.create_user(db, "viewer@example.test", PASSWORD, "viewer")
    with TestClient(web.create_app(app_settings), follow_redirects=False) as c:
        yield c


@pytest.fixture
def jobs(monkeypatch):
    calls = []
    fake = types.ModuleType("callmonitor.jobs")
    fake.retry = lambda conn, call_id: calls.append(("retry", call_id)) or True
    fake.reanalyze = lambda conn, call_id: calls.append(("reanalyze", call_id)) or True
    monkeypatch.setitem(sys.modules, "callmonitor.jobs", fake)
    monkeypatch.setattr(callmonitor, "jobs", fake, raising=False)
    return calls


def token(client, path="/login"):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text).group(1)


def login(client, email="admin@example.test", password=PASSWORD, next="/"):
    return client.post("/login", data={
        "email": email, "password": password, "next": next, "csrf_token": token(client)})


def test_everything_needs_login(client, db):
    call_id = add_call(db)
    for path in ("/", "/calls", f"/calls/{call_id}", "/agents", "/emails", "/calls?q=x"):
        response = client.get(path)
        assert response.status_code == 303, path
        assert response.headers["location"].startswith("/login?next=")
    assert client.get(f"/calls/{call_id}/audio").status_code == 401
    assert client.post(f"/calls/{call_id}/retry").status_code == 303
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    assert client.get("/healthz").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_login_session_and_headers(client, db, app_settings):
    response = login(client, next="/calls?q=a")
    assert response.status_code == 303 and response.headers["location"] == "/calls?q=a"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=43200" in cookie
    assert "secure" not in cookie
    page = client.get("/calls")
    assert page.status_code == 200
    assert page.headers["content-security-policy"].startswith("default-src 'self'")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"]


def test_secure_cookie_on_https(app_settings, db):
    import dataclasses

    settings = dataclasses.replace(app_settings, public_url="https://calls.example.test",
                                   admin_email="first@example.test", admin_password=PASSWORD)
    with TestClient(web.create_app(settings), base_url="https://testserver",
                    follow_redirects=False) as c:
        response = login(c, "first@example.test")  # bootstrapped at startup
        assert response.status_code == 303
        assert "secure" in response.headers["set-cookie"].lower()


@pytest.mark.parametrize("target", [
    "//evil.example", "/\\evil.example", "https://evil.example", "evil", "/\t/evil.example",
    "/\r\nSet-Cookie: a=b",
])
def test_next_must_be_local(client, target):
    assert login(client, next=target).headers["location"] == "/"


def test_session_cleared_at_login_and_expires(client, monkeypatch):
    before = token(client)
    assert client.post("/login", data={"email": "admin@example.test", "password": PASSWORD,
                                       "csrf_token": before}).status_code == 303
    assert token(client, "/") != before
    later = web.time.time() + web.SESSION_SECONDS + 1
    monkeypatch.setattr(web.time, "time", lambda: later)
    assert client.get("/").status_code == 303


def test_user_changes_apply_at_once(client, db):
    login(client)
    assert client.get("/emails").status_code == 200
    db.execute("UPDATE users SET role = 'viewer' WHERE email = 'admin@example.test'")
    assert client.get("/emails").status_code == 403
    db.execute("UPDATE users SET active = false WHERE email = 'admin@example.test'")
    assert client.get("/").status_code == 303


def test_csrf_required_on_every_post(client, db, jobs):
    credentials = {"email": "admin@example.test", "password": PASSWORD}
    token(client)
    assert client.post("/login", data=credentials).status_code == 403
    assert client.post("/login", data={**credentials, "csrf_token": "নকল"}).status_code == 403
    login(client)
    call_id = add_call(db, status="failed", analysis=None)
    for path in ("/logout", f"/calls/{call_id}/retry", f"/calls/{call_id}/reanalyze"):
        assert client.post(path).status_code == 403, path
        assert client.post(path, data={"csrf_token": "wrong"}).status_code == 403, path
    assert jobs == []
    assert client.post("/logout", data={"csrf_token": token(client, "/")}).status_code == 303
    assert client.get("/").status_code == 303


def test_viewer_cannot_use_admin_actions(client, db, jobs):
    call_id = add_call(db, status="failed", analysis=None)
    login(client, "viewer@example.test")
    page = client.get(f"/calls/{call_id}")
    assert "Retry processing" not in page.text
    data = {"csrf_token": token(client, "/")}
    assert client.post(f"/calls/{call_id}/retry", data=data).status_code == 403
    assert client.post(f"/calls/{call_id}/reanalyze", data=data).status_code == 403
    assert client.get("/emails").status_code == 403
    assert jobs == []


def test_admin_actions(client, db, jobs):
    call_id = add_call(db, status="failed", analysis=None)
    login(client)
    data = {"csrf_token": token(client, f"/calls/{call_id}")}
    response = client.post(f"/calls/{call_id}/retry", data=data)
    assert response.headers["location"] == f"/calls/{call_id}?notice=retried"
    client.post(f"/calls/{call_id}/reanalyze", data=data)
    assert jobs == [("retry", call_id), ("reanalyze", call_id)]
    assert client.post("/calls/999999/retry", data=data).status_code == 404


def test_failed_logins_are_throttled(client):
    for _ in range(5):
        assert login(client, password="wrong").status_code == 401
    assert login(client).status_code == 429
    assert login(client, "viewer@example.test").status_code == 303


def test_unknown_user_gets_dummy_verification(client, monkeypatch):
    seen = []
    real = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda p, h: seen.append(h) or real(p, h))
    assert login(client, "nobody@example.test").status_code == 401
    assert len(seen) == 1 and seen[0].startswith("scrypt$")


def test_throttle_is_bounded():
    throttle = auth.Throttle(limit=2, max_keys=3)
    for i in range(10):
        throttle.take(str(i))
    assert len(throttle._hits) == 3


def test_passwords_and_bootstrap(db, app_settings):
    import dataclasses

    hashed = auth.hash_password("পাসওয়ার্ড")
    assert auth.verify_password("পাসওয়ার্ড", hashed)
    assert not auth.verify_password("other", hashed)
    assert not auth.verify_password("x", "garbage")
    assert hashed != auth.hash_password("পাসওয়ার্ড")
    settings = dataclasses.replace(app_settings, admin_email="a@example.test", admin_password="one")
    auth.bootstrap_admin(db, settings)
    auth.bootstrap_admin(db, dataclasses.replace(settings, admin_email="b@example.test"))
    assert [r["email"] for r in db.execute("SELECT email FROM users")] == ["a@example.test"]
    auth.create_user(db, "A@example.test", "two", "viewer")
    row = db.execute("SELECT role, password_hash FROM users").fetchone()
    assert row["role"] == "viewer" and auth.verify_password("two", row["password_hash"])


def test_untrusted_text_is_escaped(client, db):
    attack = "<script>alert(1)</script>"
    call_id = add_call(
        db, agent_name=attack, segments=[{"start": 0, "end": 1, "speaker": attack, "text": attack}],
        analysis={"call_summary": attack, "needs_attention": True, "attention_reason": attack,
                  "coaching_tip": attack, "agent_flags": json.dumps([attack])},
    )
    login(client)
    for path in ("/", "/calls", f"/calls/{call_id}", "/agents"):
        text = client.get(path).text
        assert attack not in text and "&lt;script&gt;" in text, path


def test_filters_and_search(client, db):
    a = add_call(db, segments=[{"start": 0, "end": 4, "speaker": "Customer", "text": "রিফান্ড চাই"}])
    b = add_call(
        db, agent_name=None, direction="outbound", queue_name="Sales", caller_number="01999_1%",
        analysis={"call_summary": "নতুন প্যাকেজ", "agent_score": 30, "needs_attention": True,
                  "customer_satisfaction": "dissatisfied"},
    )
    old = add_call(db, started_at=datetime(2025, 3, 1, 18, 30, tzinfo=timezone.utc))
    login(client)

    def found(query):
        response = client.get("/calls", params=query)
        assert response.status_code == 200, query
        return {int(i) for i in re.findall(r'href="/calls/(\d+)"', response.text)}

    assert found({"q": "রিফান্ড"}) == {a}
    assert found({"q": "প্যাকেজ"}) == {b}
    assert found({"q": "%"}) == {b}
    assert found({"q": "_"}) == {b}
    assert found({"agent": "Unknown"}) == {b}
    assert found({"queue": "Sales"}) == {b}
    assert found({"direction": "outbound"}) == {b}
    assert found({"satisfaction": "dissatisfied"}) == {b}
    assert found({"attention": "yes"}) == {b}
    assert found({"max_score": "50"}) == {b}
    assert found({"min_score": "50"}) == {a, old}
    assert found({"status": "done"}) == {a, b, old}
    # 18:30 UTC on 1 March is 00:30 on 2 March in Dhaka.
    assert found({"from": "2025-03-02", "to": "2025-03-02"}) == {old}
    assert found({"from": "2025-03-01", "to": "2025-03-01"}) == set()
    junk = {"from": "x", "to": "9999-12-31", "min_score": "abc", "max_score": "1" * 40,
            "status": "'; drop table calls", "page": "-3", "q": "\x00", "agent": "\x00"}
    assert found(junk) == {a, b, old}
    for path in ("/?from=junk&to=0001-01-01", "/agents?from=2030-01-01&to=2000-01-01",
                 "/emails?page=9999999999999999"):
        assert client.get(path).status_code == 200, path
    assert client.get("/calls/99999999999999999999").status_code == 404


def test_pagination_keeps_filters(client, db):
    for i in range(web.PAGE_SIZE + 3):
        add_call(db, started_at=NOW - timedelta(minutes=i), analysis=None, status="pending")
    login(client)
    first = client.get("/calls?status=pending").text
    assert "Page 1 of 2" in first and "status=pending&amp;page=2" in first
    second = client.get("/calls?status=pending&page=2").text
    assert len(re.findall(r'href="/calls/\d+"', second)) == 3


def test_overview_matches_stats_and_marks_low_sample(client, db):
    add_call(db)
    add_call(db, analysis={"is_conversation": False, "agent_score": None, "criteria": None,
                           "customer_satisfaction": None})
    login(client)
    text = client.get("/").text
    assert "<strong>80</strong>" in text and "from 1 call<" in text and "low sample" in text
    assert "রহিম" in client.get("/agents").text


def test_stale_poll_and_backlog_warnings(client, db):
    def state(key, value):
        db.execute("INSERT INTO state (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                   "DO UPDATE SET value = excluded.value", (key, value))

    login(client)
    assert "No successful check" in client.get("/").text
    state("last_successful_poll", (NOW - timedelta(minutes=40)).isoformat())
    state("last_poll_error", "SSH refused")
    text = client.get("/").text
    assert "last checked 40 minutes ago" in text and "SSH refused" in text
    state("last_successful_poll", datetime.now(timezone.utc).isoformat())
    assert "Warning:" not in client.get("/").text
    add_call(db, status="failed", analysis=None)
    add_call(db, status="pending", analysis=None)
    db.execute("UPDATE calls SET created_at = now() - interval '2 hours'")
    text = client.get("/").text
    assert "in the last 7 days: 1" in text and "more than 1 hour: 1" in text
    db.execute("UPDATE calls SET created_at = now() - interval '8 days' WHERE status = 'failed'")
    assert "failed processing" not in client.get("/").text

    state("last_successful_poll", (NOW - timedelta(hours=3)).isoformat())
    client.post("/logout", data={"csrf_token": token(client, "/")})
    login(client, "viewer@example.test")
    text = client.get("/").text
    assert "New calls may be missing" in text and "SSH refused" not in text


def test_audio_ranges_and_path_checks(client, db, app_settings, tmp_path):
    (tmp_path / "audio").mkdir()
    (tmp_path / "audio" / "1.wav").write_bytes(b"0123456789")
    (tmp_path / "secret.wav").write_bytes(b"secret")
    (tmp_path / "audio" / "link.wav").symlink_to(tmp_path / "secret.wav")
    segments = [{"start": 65.2, "end": 70, "speaker": "Agent", "text": "জি বলুন"}]
    good = add_call(db, audio_file="1.wav", segments=segments)
    gone = add_call(db, audio_file="2.wav")
    escaped = add_call(db, audio_file="../secret.wav")
    linked = add_call(db, audio_file="link.wav")
    login(client)

    response = client.get(f"/calls/{good}/audio", headers={"Range": "bytes=2-5"})
    assert response.status_code == 206 and response.content == b"2345"
    assert response.headers["content-type"] == "audio/wav"
    page = client.get(f"/calls/{good}").text
    assert 'data-seek="65.2">1:05<' in page and 'lang="bn"' in page and "জি বলুন" in page
    for call_id in (gone, escaped, linked):
        assert client.get(f"/calls/{call_id}/audio").status_code == 404
        assert "audio was removed" in client.get(f"/calls/{call_id}").text


def test_recovers_after_database_restart(client, db):
    login(client)
    assert client.get("/calls").status_code == 200
    db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
               "WHERE datname = current_database() AND pid <> pg_backend_pid()")
    assert client.get("/calls").status_code == 200
    assert client.get("/healthz").status_code == 200


def test_admin_actions_against_real_jobs(client, db):
    pytest.importorskip("callmonitor.jobs")
    failed = add_call(db, status="failed", analysis=None)
    done = add_call(db)
    login(client)
    data = {"csrf_token": token(client, "/")}
    assert client.post(f"/calls/{failed}/retry", data=data).headers["location"].endswith("retried")
    response = client.post(f"/calls/{done}/reanalyze", data=data)
    assert response.headers["location"].endswith("reanalyzed")
    rows = {r["id"]: r["status"] for r in db.execute("SELECT id, status FROM calls")}
    assert rows == {failed: "pending", done: "pending"}
    assert client.post(f"/calls/{done}/retry", data=data).headers["location"].endswith("unchanged")


def test_dashboard_uses_report_periods(client, app_settings, monkeypatch):
    from callmonitor import stats

    seen = []
    real = stats.period_stats
    monkeypatch.setattr(stats, "period_stats", lambda c, s, e: seen.append((s, e)) or real(c, s, e))
    login(client)
    assert client.get("/?from=2025-03-02&to=2025-03-02").status_code == 200
    day = datetime(2025, 3, 2).date()
    assert seen == [stats.day_range(day, app_settings.tz)]
