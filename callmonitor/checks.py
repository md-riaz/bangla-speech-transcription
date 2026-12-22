"""`check`: test each dependency on its own and say what is wrong with it."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .db import MIGRATIONS_DIR, connect
from .pbx import PbxClient
from .settings import Settings, SettingsError, load_settings

_RECORDING_LOOKBACK = (timedelta(days=1), timedelta(days=30))


class _Skip(Exception):
    pass


def run_checks(settings: Settings, send_test_email: bool = False,
               env: Optional[Mapping[str, str]] = None) -> int:
    """Print one PASS/FAIL/SKIP line per dependency. Returns 1 if anything failed."""
    env = os.environ if env is None else env
    results: dict[str, str] = {}

    def run(name, check, *needs):
        blocked = [n for n in needs if results.get(n, "PASS") != "PASS"]
        try:
            if blocked:
                raise _Skip(f"needs {blocked[0]}")
            status, detail = "PASS", check()
        except _Skip as e:
            status, detail = "SKIP", str(e)
        except Exception as e:  # noqa: BLE001 - every failure is reported
            status, detail = "FAIL", _redact(settings, _describe(e))
        results[name] = status
        print(f"{status} {name}: {detail}", flush=True)

    run("settings", lambda: _check_settings(env))
    run("app database", lambda: _check_app_db(settings))
    with PbxClient(settings) as pbx:
        run("SSH login", lambda: _check_ssh(settings, pbx))
        db_needs = ("SSH login",) if settings.pbx_db_via_ssh else ()
        run("PBX database", lambda: _check_pbx_db(pbx), *db_needs)
        source_needs = ("SSH login",) if settings.recording_source == "sftp" else ()
        run("recording", lambda: _check_recording(pbx), "PBX database", *source_needs)
    run("Gemini", lambda: _check_gemini(settings))
    run("SMTP login", lambda: _check_smtp(settings))
    if send_test_email:
        run("test email", lambda: _send_test(settings), "app database", "SMTP login")
    return 1 if "FAIL" in results.values() else 0


def _describe(exc: Exception) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text[:400]


def _redact(settings: Settings, text: str) -> str:
    for secret in (settings.db_password, settings.pbx_db_password, settings.google_api_key,
                   settings.smtp_password, settings.secret_key, settings.admin_password):
        if len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


def _check_settings(env) -> str:
    problems = []
    for command in ("web", "worker", "scheduler"):
        try:
            load_settings(command, env)
        except SettingsError as e:
            problems.append(str(e))
    if problems:
        raise SettingsError("; ".join(dict.fromkeys(problems)))
    return "all required settings are present"


def _check_app_db(settings) -> str:
    wanted = {p.name for p in MIGRATIONS_DIR.glob("*.sql")}
    with connect(settings, autocommit=True) as conn:
        exists = conn.execute("SELECT to_regclass('schema_migrations') AS t").fetchone()["t"]
        applied = set()
        if exists:
            applied = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
    if wanted - applied:
        raise RuntimeError("connected, but migrations are pending: run `migrate`")
    return "connected, schema is up to date"


def _check_ssh(settings, pbx) -> str:
    if not settings.uses_ssh:
        raise _Skip("SSH is not used")
    if not settings.pbx_ssh_host:
        raise RuntimeError("PBX_SSH_HOST is not set")
    pbx.connect_ssh()
    return "host key verified and logged in"


def _check_pbx_db(pbx) -> str:
    missing = pbx.missing_columns()
    if missing:
        raise RuntimeError(f"missing columns: {', '.join(missing)}")
    return "connected, all required columns found"


def _check_recording(pbx) -> str:
    for window in _RECORDING_LOOKBACK:
        rows = pbx.fetch_calls(datetime.now(timezone.utc) - window)
        if rows:
            break
    else:
        raise RuntimeError("no recorded call in the last 30 days matches the filters")
    newest = max(rows, key=lambda r: r["ended_at"])
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "recording"
        pbx.fetch_recording(newest["record_path"], newest["record_name"], dest)
        return f"read {dest.stat().st_size} bytes from the newest recording"


def _check_gemini(settings) -> str:
    if not settings.google_api_key:
        raise RuntimeError("GOOGLE_API_KEY is not set")
    from transcribe.key_pool import GeminiKeyPool

    pool = GeminiKeyPool([settings.google_api_key], timeout=30.0,
                         base_url=settings.gemini_base_url or None)
    client, _ = pool.get_client()
    client.models.generate_content(model=settings.gemini_model, contents="Reply with OK")
    return f"model {settings.gemini_model} answered"


def _check_smtp(settings) -> str:
    if not settings.smtp_host:
        if settings.report_recipients or settings.alert_recipients:
            raise RuntimeError("SMTP_HOST is not set but recipients are configured")
        raise _Skip("email is not configured")
    from . import mailer

    mailer.check_login(settings)
    return "connected and logged in"


def _send_test(settings) -> str:
    from . import mailer

    if not (settings.report_recipients or settings.alert_recipients):
        raise RuntimeError("REPORT_RECIPIENTS and ALERT_RECIPIENTS are empty")
    with connect(settings, autocommit=True) as conn:
        mailer.queue_test(conn, settings)
        mailer.send_pending(conn, settings)
        row = conn.execute(
            "SELECT status, last_error FROM emails WHERE kind = 'test' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row or row["status"] != "sent":
        raise RuntimeError(f"not sent: {(row or {}).get('last_error') or 'still queued'}")
    return "sent"
