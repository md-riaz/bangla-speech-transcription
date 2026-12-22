import os
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("paramiko")

from test_jobs import cdr_row

import callmonitor
from callmonitor import jobs, pbx, scheduler
from callmonitor.db import connect


class FakePbx:
    def __init__(self, rows=(), error=None):
        self.rows, self.error, self.since = list(rows), error, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def fetch_calls(self, since):
        self.since.append(since)
        if self.error:
            raise self.error
        return self.rows


NOW = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def count(db):
    return db.execute("SELECT count(*) AS n FROM calls").fetchone()["n"]


def test_cursor_and_recovery_after_outage(app_settings, db):
    source = FakePbx([cdr_row()])
    assert scheduler.poll(db, app_settings, source, NOW) == 1
    assert source.since == [NOW - timedelta(hours=24)]
    assert scheduler.get_state(db, "poll_cursor") == NOW.isoformat()

    source.error = pbx.PbxError("SSH connection failed")
    for hours in (1, 30):
        with pytest.raises(pbx.PbxError):
            scheduler.poll(db, app_settings, source, NOW + timedelta(hours=hours))
    assert scheduler.get_state(db, "poll_cursor") == NOW.isoformat()
    assert "SSH connection failed" in scheduler.get_state(db, "last_poll_error")
    assert scheduler.get_state(db, "last_poll_error_at")

    source.error = None
    assert scheduler.poll(db, app_settings, source, NOW + timedelta(hours=31)) == 0
    assert source.since[-1] == NOW - timedelta(hours=6)
    assert scheduler.get_state(db, "last_poll_error") == ""
    assert count(db) == 1


def test_cursor_does_not_move_if_ingest_fails(app_settings, db):
    source = FakePbx([cdr_row(), cdr_row(direction=None)])
    with pytest.raises(Exception, match="direction"):
        scheduler.poll(db, app_settings, source, NOW)
    assert scheduler.get_state(db, "poll_cursor") is None
    assert count(db) == 0


def test_one_failing_task_does_not_stop_the_others(app_settings, db, monkeypatch):
    done = []

    def broken(*args):
        raise RuntimeError("reports broke")

    for name, fake in (
        ("reports", SimpleNamespace(queue_due_reports=broken)),
        ("mailer", SimpleNamespace(send_pending=lambda conn, s: done.append("sent"))),
    ):
        monkeypatch.setitem(sys.modules, f"callmonitor.{name}", fake)
        monkeypatch.setattr(callmonitor, name, fake, raising=False)
    runner = scheduler.Scheduler(app_settings, FakePbx(error=pbx.PbxError("down")))
    runner.run_once(db)
    runner.run_once(db)
    assert done == ["sent", "sent"]
    assert len(runner.pbx.since) == 1  # not polled again before the interval


def test_second_scheduler_cannot_take_the_lock(app_settings, db):
    with connect(app_settings, autocommit=True) as other:
        assert scheduler.acquire_lock(db)
        assert not scheduler.acquire_lock(other)


def test_run_scheduler_stops_and_waits_for_lock(app_settings, db, monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "TICK_SECONDS", 0.05)
    monkeypatch.setattr(scheduler, "PbxClient", lambda s: FakePbx())
    monkeypatch.setattr(scheduler.Scheduler, "run_once", lambda self, conn: ran.append(1))
    stop = threading.Event()
    assert scheduler.acquire_lock(db)
    thread = threading.Thread(target=scheduler.run_scheduler, args=(app_settings, stop))
    thread.start()
    time.sleep(0.5)
    assert not ran
    db.execute("SELECT pg_advisory_unlock_all()")
    time.sleep(0.5)
    stop.set()
    thread.join(timeout=10)
    assert ran and not thread.is_alive()


def test_retention(app_settings, db):
    directory = jobs.audio_dir(app_settings)
    directory.mkdir(parents=True)
    old = datetime.now(timezone.utc) - timedelta(days=31)
    statuses = {"done": old, "failed": old, "pending": old, "processing": old}
    recent = datetime.now(timezone.utc)
    jobs.ingest(db, [cdr_row(ended_at=when, record_name=s) for s, when in statuses.items()])
    jobs.ingest(db, [cdr_row(ended_at=recent, record_name="recent")])
    for call in db.execute("SELECT id, record_name FROM calls").fetchall():
        status = "done" if call["record_name"] == "recent" else call["record_name"]
        (directory / f"{call['id']}.wav").write_bytes(b"a")
        db.execute("UPDATE calls SET status = %s, audio_file = %s WHERE id = %s",
                   (status, f"{call['id']}.wav", call["id"]))
    stale, fresh = directory / ".tmp-old", directory / ".tmp-new"
    stale.touch()
    fresh.touch()
    os.utime(stale, (time.time() - 7200,) * 2)

    forever = replace(app_settings, audio_retention_days=0)
    assert scheduler.apply_retention(db, forever) == 0
    assert not stale.exists() and fresh.exists()
    assert len(list(directory.glob("*.wav"))) == 5

    assert scheduler.apply_retention(db, app_settings) == 2
    kept = db.execute("SELECT record_name, audio_file FROM calls WHERE audio_file IS NOT NULL")
    assert sorted(r["record_name"] for r in kept) == ["pending", "processing", "recent"]
    assert len(list(directory.glob("*.wav"))) == 3
