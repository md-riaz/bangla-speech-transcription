"""The single scheduler: poll the PBX, reclaim stale calls, send email, apply retention."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import psycopg

from . import jobs
from .db import connect
from .pbx import PbxClient
from .settings import Settings

log = logging.getLogger(__name__)

POLL_OVERLAP = timedelta(hours=6)
TICK_SECONDS = 30
RETENTION_EVERY_SECONDS = 3600
TEMP_FILE_MAX_AGE_SECONDS = 3600
RECONNECT_SECONDS = 5
_SCHEDULER_LOCK = 727_002


def get_state(conn: psycopg.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM state WHERE key = %s", (key,)).fetchone()
    return row["value"] if row else None


def set_state(conn: psycopg.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO state (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (key, value),
    )


def poll(conn: psycopg.Connection, settings: Settings, pbx,
         now: Optional[datetime] = None) -> int:
    """Ingest new calls. The cursor moves only in the same transaction as the calls."""
    started = now or datetime.now(timezone.utc)  # taken before querying the PBX
    cursor = get_state(conn, "poll_cursor")
    if cursor:
        since = datetime.fromisoformat(cursor) - POLL_OVERLAP
    else:
        since = started - timedelta(hours=settings.initial_backfill_hours)
    try:
        rows = pbx.fetch_calls(since)
        with conn.transaction():
            added = jobs.ingest(conn, rows)
            set_state(conn, "poll_cursor", started.isoformat())
            set_state(conn, "last_successful_poll", started.isoformat())
            set_state(conn, "last_poll_error", "")
    except Exception as e:
        if not conn.broken:
            set_state(conn, "last_poll_error", jobs.safe_error(e))
            set_state(conn, "last_poll_error_at", datetime.now(timezone.utc).isoformat())
        raise
    if added:
        log.info("Queued %d new call(s)", added)
    return added


def apply_retention(conn: psycopg.Connection, settings: Settings,
                    now: Optional[datetime] = None) -> int:
    """Delete old audio (0 days keeps it forever) and abandoned temporary files."""
    now = now or datetime.now(timezone.utc)
    directory = jobs.audio_dir(settings)
    for tmp in directory.glob(".tmp-*"):
        try:
            if tmp.stat().st_mtime < time.time() - TEMP_FILE_MAX_AGE_SECONDS:
                tmp.unlink()
        except FileNotFoundError:
            pass
    if not settings.audio_retention_days:
        return 0
    rows = conn.execute(
        "SELECT id, audio_file FROM calls WHERE audio_file IS NOT NULL "
        "AND status IN ('done', 'failed') AND ended_at < %s",
        (now - timedelta(days=settings.audio_retention_days),),
    ).fetchall()
    removed = 0
    for row in rows:
        try:
            (directory / row["audio_file"]).unlink(missing_ok=True)
        except OSError as e:
            log.warning("Cannot delete audio of call %s: %s", row["id"], e.strerror)
            continue
        conn.execute("UPDATE calls SET audio_file = NULL WHERE id = %s", (row["id"],))
        removed += 1
    return removed


class Scheduler:
    def __init__(self, settings: Settings, pbx):
        self.settings = settings
        self.pbx = pbx
        self._last_poll: Optional[float] = None
        self._last_retention: Optional[float] = None

    def run_once(self, conn: psycopg.Connection) -> None:
        """Run every due task. One failing task does not stop the others."""
        for task in (self._poll, self._reclaim, self._reports, self._send, self._retention):
            try:
                task(conn)
            except Exception as e:  # noqa: BLE001
                log.error("Scheduler task %s failed: %s",
                          task.__name__.lstrip("_"), jobs.safe_error(e))
                if conn.broken:
                    raise

    def _poll(self, conn):
        if _due(self._last_poll, self.settings.poll_interval_seconds):
            self._last_poll = time.monotonic()
            poll(conn, self.settings, self.pbx)

    def _reclaim(self, conn):
        count = jobs.reclaim_stale(conn)
        if count:
            log.warning("Reclaimed %d stale call(s)", count)

    def _reports(self, conn):
        from . import reports

        reports.queue_due_reports(conn, self.settings, datetime.now(timezone.utc))

    def _send(self, conn):
        from . import mailer

        mailer.send_pending(conn, self.settings)

    def _retention(self, conn):
        if _due(self._last_retention, RETENTION_EVERY_SECONDS):
            self._last_retention = time.monotonic()
            apply_retention(conn, self.settings)


def _due(last: Optional[float], interval: float) -> bool:
    return last is None or time.monotonic() - last >= interval


def acquire_lock(conn: psycopg.Connection) -> bool:
    """Session lock: held until the connection closes, so only one scheduler works."""
    row = conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (_SCHEDULER_LOCK,)).fetchone()
    return row["ok"]


def run_scheduler(settings: Settings, stop: threading.Event) -> None:
    tick = min(TICK_SECONDS, settings.poll_interval_seconds)
    with PbxClient(settings) as pbx:
        scheduler = Scheduler(settings, pbx)
        while not stop.is_set():
            try:
                with connect(settings, autocommit=True) as conn:
                    if not acquire_lock(conn):
                        log.warning("Another scheduler is running; waiting")
                        stop.wait(tick)
                        continue
                    while not stop.is_set():
                        scheduler.run_once(conn)
                        stop.wait(tick)
            except Exception as e:  # noqa: BLE001 - survive database outages
                log.error("Scheduler error, retrying: %s", type(e).__name__)
                stop.wait(RECONNECT_SECONDS)
    log.info("Scheduler stopped")
