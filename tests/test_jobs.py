import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("paramiko")

import callmonitor
from callmonitor import jobs, pbx
from callmonitor.db import connect
from transcribe.key_pool import AllKeysExhaustedError


def cdr_row(**overrides):
    now = datetime.now(timezone.utc)
    return {
        "xml_cdr_uuid": uuid.uuid4(), "domain_uuid": uuid.uuid4(), "direction": "inbound",
        "caller_name": "Caller", "caller_number": "01000000000", "destination_number": "100",
        "agent_name": None, "extension": None, "queue_name": None,
        "started_at": now - timedelta(minutes=2), "ended_at": now - timedelta(minutes=1),
        "duration_seconds": 60, "record_path": "/rec", "record_name": f"{uuid.uuid4()}.WAV",
        **overrides,
    }


class FakePbx:
    def __init__(self):
        self.fetched = 0
        self.error = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def fetch_recording(self, record_path, record_name, dest):
        if self.error:
            raise self.error
        self.fetched += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"audio")


class FakeTranscriber:
    model_id = "fake-model"

    def __init__(self):
        self.calls = 0
        self.error = None
        self.hook = lambda: None

    def transcribe(self, path, language=None, speaker_labels=(), direction=None):
        assert path.is_file()
        self.calls += 1
        self.hook()
        if self.error:
            raise self.error
        return {"full_text": "[Agent]: hello", "duration_seconds": 1.0, "segments": [
            {"start": 0.0, "end": 1.0, "speaker": "Agent", "text": "hello", "avg_logprob": 0}]}


class FakeAnalyzer:
    def __init__(self):
        self.calls = 0
        self.error = None
        self.hook = lambda: None
        self.context = None
        self._pool = SimpleNamespace(seconds_until_available=lambda: 120.0)

    def analyze_text(self, transcript, call_id="", direction=None, agent_name=None,
                     queue_name=None):
        self.calls += 1
        self.context = (direction, agent_name, queue_name)
        self.hook()
        if self.error:
            raise self.error
        return SimpleNamespace(
            is_conversation=True, call_summary="s", brand=None, issue_category="other",
            issue_summary="s", resolution="resolved", resolution_note="n",
            customer_sentiment="neutral", sentiment_score=3, customer_satisfaction="neutral",
            satisfaction_reason="r", criteria={"greeting": 10}, agent_score=10,
            agent_flags=[], strengths=["a"], coaching_tip="t", needs_attention=False,
            attention_reason=None, model_used="fake-model")


@pytest.fixture
def alerts(monkeypatch):
    calls = []
    fake = SimpleNamespace(
        queue_alert=lambda conn, settings, call_id, now: calls.append(call_id),
        queue_due_reports=lambda *a: None)
    monkeypatch.setitem(sys.modules, "callmonitor.reports", fake)
    monkeypatch.setattr(callmonitor, "reports", fake, raising=False)
    return calls


@pytest.fixture
def env(app_settings, db, alerts):
    return SimpleNamespace(settings=app_settings, db=db, pbx=FakePbx(),
                           transcriber=FakeTranscriber(), analyzer=FakeAnalyzer(), alerts=alerts)


def run(env, call=None, stop=None):
    call = call or jobs.claim(env.db)
    return jobs.process(env.db, env.settings, call, env.pbx, env.transcriber, env.analyzer, stop)


def row(env, **where):
    return env.db.execute("SELECT * FROM calls ORDER BY id LIMIT 1").fetchone()


def make_due(env):
    env.db.execute("UPDATE calls SET next_attempt_at = now()")


def test_ingest_is_idempotent(db):
    rows = [cdr_row(), cdr_row()]
    assert jobs.ingest(db, rows) == 2
    assert jobs.ingest(db, rows) == 0


@pytest.mark.parametrize("batches", [1, 2])
def test_second_leg_fills_missing_fields_only(db, batches):
    first = cdr_row(queue_name="Support", extension="")
    second = cdr_row(record_path=first["record_path"], record_name=first["record_name"],
                     agent_name="Rahim", extension="101", queue_name="Other", direction="local")
    groups = [[first, second]] if batches == 1 else [[first], [second]]
    assert sum(jobs.ingest(db, g) for g in groups) == 1
    call = db.execute("SELECT * FROM calls").fetchone()
    assert (call["agent_name"], call["extension"], call["queue_name"], call["direction"]) == (
        "Rahim", "101", "Support", "inbound")


def test_agent_filled_in_after_done(env):
    first = cdr_row()
    jobs.ingest(env.db, [first])
    assert run(env) == "done"
    jobs.ingest(env.db, [cdr_row(record_path=first["record_path"],
                                 record_name=first["record_name"], agent_name="Rahim")])
    assert (row(env)["agent_name"], row(env)["status"]) == ("Rahim", "done")
    assert jobs.claim(env.db) is None


def test_success(env):
    jobs.ingest(env.db, [cdr_row(agent_name="Rahim", queue_name="Sales")])
    assert run(env) == "done"
    call = row(env)
    assert (call["status"], call["attempts"], call["claim_token"]) == ("done", 1, None)
    assert call["audio_file"] == f"{call['id']}.wav"
    assert (jobs.audio_dir(env.settings) / call["audio_file"]).read_bytes() == b"audio"
    assert env.analyzer.context == ("inbound", "Rahim", "Sales")
    segments = env.db.execute("SELECT segments FROM transcripts").fetchone()["segments"]
    assert segments == [{"start": 0.0, "end": 1.0, "speaker": "Agent", "text": "hello"}]
    assert env.db.execute("SELECT agent_score FROM analyses").fetchone()["agent_score"] == 10
    assert env.alerts == [call["id"]]


def test_failed_analysis_reuses_transcript_and_hides_message(env):
    class AnalysisError(ValueError):
        pass

    jobs.ingest(env.db, [cdr_row()])
    env.analyzer.error = AnalysisError("model said: secret words")
    assert run(env) == "retry"
    call = row(env)
    assert call["status"] == "pending" and "secret" not in call["last_error"]
    assert call["next_attempt_at"] > datetime.now(timezone.utc) + timedelta(seconds=50)
    assert jobs.claim(env.db) is None
    make_due(env)
    env.analyzer.error = None
    assert run(env) == "done"
    assert (env.transcriber.calls, env.pbx.fetched, env.analyzer.calls) == (1, 1, 2)


def test_downloaded_audio_is_not_fetched_again(env):
    jobs.ingest(env.db, [cdr_row()])
    env.transcriber.error = RuntimeError("boom")
    assert run(env) == "retry"
    make_due(env)
    env.transcriber.error = None
    assert run(env) == "done"
    assert env.pbx.fetched == 1


def test_fails_after_five_attempts_then_admin_retry(env):
    jobs.ingest(env.db, [cdr_row()])
    env.pbx.error = pbx.RecordingNotFound("Recording not found")
    outcomes = []
    for _ in range(5):
        make_due(env)
        outcomes.append(run(env))
    assert outcomes == ["retry"] * 4 + ["failed"]
    call = row(env)
    assert call["last_error"] == "RecordingNotFound: Recording not found"
    assert jobs.retry(env.db, call["id"]) and not jobs.retry(env.db, call["id"])
    assert (row(env)["status"], row(env)["attempts"], row(env)["last_error"]) == (
        "pending", 0, None)


def test_backoff():
    assert [jobs.backoff_seconds(n) for n in (1, 2, 3, 10)] == [60, 120, 240, 3600]


def test_rate_limit_does_not_use_an_attempt(env):
    jobs.ingest(env.db, [cdr_row()])
    env.transcriber.error = AllKeysExhaustedError("limit")
    for _ in range(7):
        make_due(env)
        assert run(env) == "rate_limited"
    call = row(env)
    assert (call["status"], call["attempts"]) == ("pending", 0)
    assert call["next_attempt_at"] > datetime.now(timezone.utc) + timedelta(seconds=100)


def test_shutdown_releases_between_stages(env):
    jobs.ingest(env.db, [cdr_row()])
    stop = threading.Event()
    env.transcriber.hook = stop.set
    assert run(env, stop=stop) == "released"
    assert (row(env)["status"], row(env)["attempts"]) == ("pending", 0)
    assert env.analyzer.calls == 0
    assert run(env) == "done"
    assert env.transcriber.calls == 1


def test_reanalyze_keeps_transcript(env):
    jobs.ingest(env.db, [cdr_row()])
    run(env)
    call_id = row(env)["id"]
    assert jobs.reanalyze(env.db, call_id) and not jobs.reanalyze(env.db, call_id)
    assert env.db.execute("SELECT count(*) AS n FROM analyses").fetchone()["n"] == 0
    assert run(env) == "done"
    assert (env.transcriber.calls, env.analyzer.calls) == (1, 2)


def test_stale_claim_is_recovered_and_old_worker_discarded(env):
    jobs.ingest(env.db, [cdr_row()])
    old = jobs.claim(env.db)
    assert jobs.reclaim_stale(env.db) == 0
    env.db.execute("UPDATE calls SET locked_at = now() - interval '31 minutes'")
    assert jobs.reclaim_stale(env.db) == 1
    new = jobs.claim(env.db)
    assert new["attempts"] == 2
    assert run(env, old) == "lost"
    assert row(env)["status"] == "processing"
    assert env.db.execute("SELECT count(*) AS n FROM transcripts").fetchone()["n"] == 0
    assert run(env, new) == "done"


@pytest.mark.parametrize("stage", ["transcriber", "analyzer"])
def test_claim_lost_during_a_request_saves_nothing(env, stage):
    jobs.ingest(env.db, [cdr_row()])
    getattr(env, stage).hook = lambda: env.db.execute(
        "UPDATE calls SET claim_token = gen_random_uuid()")
    assert run(env) == "lost"
    assert env.db.execute("SELECT count(*) AS n FROM analyses").fetchone()["n"] == 0
    assert env.alerts == []


def test_call_that_keeps_killing_workers_ends_failed(env):
    jobs.ingest(env.db, [cdr_row()])
    for _ in range(5):
        assert jobs.claim(env.db)
        env.db.execute("UPDATE calls SET locked_at = now() - interval '1 hour'")
        jobs.reclaim_stale(env.db)
    assert row(env)["status"] == "failed"
    assert jobs.claim(env.db) is None


def test_alert_failure_rolls_back_the_analysis(env, monkeypatch):
    def broken(*args):
        raise RuntimeError("x")

    monkeypatch.setattr(callmonitor.reports, "queue_alert", broken)
    jobs.ingest(env.db, [cdr_row()])
    assert run(env) == "retry"
    assert env.db.execute("SELECT count(*) AS n FROM analyses").fetchone()["n"] == 0


def test_claim_skips_locked_rows(app_settings, db):
    jobs.ingest(db, [cdr_row(), cdr_row()])
    with connect(app_settings) as holder:
        first = holder.execute(
            "SELECT id FROM calls ORDER BY id LIMIT 1 FOR UPDATE").fetchone()["id"]
        assert jobs.claim(db)["id"] != first
        assert jobs.claim(db) is None


def test_concurrent_claimers_never_share_a_call(app_settings, db):
    jobs.ingest(db, [cdr_row() for _ in range(40)])
    taken, errors = [], []
    barrier = threading.Barrier(2)

    def work():
        try:
            with connect(app_settings, autocommit=True) as conn:
                barrier.wait()
                while call := jobs.claim(conn):
                    taken.append(call["id"])
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert len(taken) == len(set(taken)) == 40


def test_worker_processes_new_call_and_survives_db_outage(env, monkeypatch):
    jobs.ingest(env.db, [cdr_row()])
    stop = threading.Event()
    real_connect, attempts = jobs.connect, []

    def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("database down")
        return real_connect(*args, **kwargs)

    env.analyzer.hook = stop.set
    monkeypatch.setattr(jobs, "connect", flaky)
    monkeypatch.setattr(jobs, "IDLE_SECONDS", 0.05)
    monkeypatch.setattr(jobs, "PbxClient", lambda settings: env.pbx)
    monkeypatch.setattr(jobs, "_build_engines", lambda s: (env.transcriber, env.analyzer))
    thread = threading.Thread(target=jobs.run_worker, args=(env.settings, stop))
    thread.start()
    thread.join(timeout=20)
    stop.set()
    assert not thread.is_alive()
    assert row(env)["status"] == "done"
