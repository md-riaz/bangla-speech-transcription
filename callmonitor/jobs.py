"""Call queue: ingest CDR rows, claim one call at a time, process it and retry."""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

from .db import connect
from .pbx import PbxClient, PbxError
from .settings import Settings

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
STALE_AFTER = timedelta(minutes=30)
IDLE_SECONDS = 5

_CALL_COLUMNS = (
    "xml_cdr_uuid", "domain_uuid", "direction", "caller_name", "caller_number",
    "destination_number", "agent_name", "extension", "queue_name", "started_at", "ended_at",
    "duration_seconds", "record_path", "record_name",
)
_ANALYSIS_COLUMNS = (
    "is_conversation", "call_summary", "brand", "issue_category", "issue_summary", "resolution",
    "resolution_note", "customer_sentiment", "sentiment_score", "customer_satisfaction",
    "satisfaction_reason", "criteria", "agent_score", "agent_flags", "strengths",
    "coaching_tip", "needs_attention", "attention_reason",
)
_JSON_COLUMNS = {"criteria", "agent_flags", "strengths"}

# Results may only be written while this worker still owns the call.
_OWNED = "id = %(id)s AND claim_token = %(token)s AND status = 'processing'"
_RELEASE = "locked_at = NULL, claim_token = NULL"


class _ClaimLost(Exception):
    pass


class _Stopping(Exception):
    pass


def audio_dir(settings: Settings) -> Path:
    return Path(settings.data_dir) / "audio"


# -- Ingest --------------------------------------------------------------------

def ingest(conn: psycopg.Connection, rows: list[dict]) -> int:
    """Insert new calls. A second row for the same call only fills missing agent fields."""
    names = ", ".join(_CALL_COLUMNS)
    values = ", ".join(f"%({c})s" for c in _CALL_COLUMNS)
    added = 0
    with conn.transaction():
        for raw in rows:
            row = {c: None if raw.get(c) == "" else raw.get(c) for c in _CALL_COLUMNS}
            # No conflict target: both unique keys must be ignored.
            inserted = conn.execute(
                f"INSERT INTO calls ({names}) VALUES ({values}) "
                "ON CONFLICT DO NOTHING RETURNING id", row,
            ).fetchone()
            if inserted:
                added += 1
                continue
            conn.execute(
                "UPDATE calls SET agent_name = COALESCE(agent_name, %(agent_name)s), "
                "extension = COALESCE(extension, %(extension)s), "
                "queue_name = COALESCE(queue_name, %(queue_name)s) "
                "WHERE ((record_path = %(record_path)s AND record_name = %(record_name)s) "
                "OR xml_cdr_uuid = %(xml_cdr_uuid)s) "
                # Every poll sees the last hours again, so skip rows with nothing to add.
                "AND ((agent_name IS NULL AND %(agent_name)s::text IS NOT NULL) "
                "OR (extension IS NULL AND %(extension)s::text IS NOT NULL) "
                "OR (queue_name IS NULL AND %(queue_name)s::text IS NOT NULL))", row,
            )
    return added


# -- Queue ---------------------------------------------------------------------

def claim(conn: psycopg.Connection) -> Optional[dict]:
    """Take the next due call, or None. The attempt is counted here so that a call which
    keeps killing its worker still ends up failed."""
    with conn.transaction():
        return conn.execute(
            "UPDATE calls SET status = 'processing', locked_at = now(), claim_token = %s, "
            "attempts = attempts + 1 WHERE id = ("
            "  SELECT id FROM calls WHERE status = 'pending' AND next_attempt_at <= now()"
            "  ORDER BY next_attempt_at, id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *",
            (uuid.uuid4(),),
        ).fetchone()


def reclaim_stale(conn: psycopg.Connection) -> int:
    """Return calls stuck in processing to the queue, or fail them after too many tries."""
    with conn.transaction():
        return conn.execute(
            "UPDATE calls SET status = CASE WHEN attempts >= %(max)s THEN 'failed' "
            "ELSE 'pending' END, last_error = 'Worker stopped while processing', "
            f"next_attempt_at = now(), {_RELEASE} "
            "WHERE status = 'processing' AND locked_at < now() - %(stale)s",
            {"max": MAX_ATTEMPTS, "stale": STALE_AFTER},
        ).rowcount


def retry(conn: psycopg.Connection, call_id: int) -> bool:
    with conn.transaction():
        return conn.execute(
            "UPDATE calls SET status = 'pending', attempts = 0, next_attempt_at = now(), "
            f"last_error = NULL, {_RELEASE} WHERE id = %s AND status = 'failed'",
            (call_id,),
        ).rowcount == 1


def reanalyze(conn: psycopg.Connection, call_id: int) -> bool:
    with conn.transaction():
        reset = conn.execute(
            "UPDATE calls SET status = 'pending', attempts = 0, next_attempt_at = now(), "
            f"last_error = NULL, {_RELEASE} WHERE id = %s AND status = 'done'",
            (call_id,),
        ).rowcount == 1
        if reset:
            conn.execute("DELETE FROM analyses WHERE call_id = %s", (call_id,))
    return reset


def backoff_seconds(attempts: int) -> int:
    return min(60 * 2 ** (max(attempts, 1) - 1), 3600)


def _owner(call: dict) -> dict:
    return {"id": call["id"], "token": call["claim_token"]}


def _touch(conn, call: dict) -> None:
    """Confirm the claim and keep it from being reclaimed."""
    cur = conn.execute(f"UPDATE calls SET locked_at = now() WHERE {_OWNED}", _owner(call))
    if cur.rowcount != 1:
        raise _ClaimLost


def _release(conn, call: dict, delay: float) -> None:
    """Put a call back without using up an attempt."""
    conn.execute(
        "UPDATE calls SET status = 'pending', attempts = GREATEST(attempts - 1, 0), "
        f"next_attempt_at = now() + %(delay)s, {_RELEASE} WHERE {_OWNED}",
        {**_owner(call), "delay": timedelta(seconds=delay)},
    )


def safe_error(exc: BaseException) -> str:
    """A short description with no secrets or transcript text. Other exception messages
    can quote model output or request details, so only their type is kept."""
    if isinstance(exc, PbxError):
        return f"{type(exc).__name__}: {exc}"[:300]
    name = type(exc).__name__
    if name == "AnalysisError":
        return "AnalysisError: the model returned invalid output"
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return f"{name} (HTTP {code})"
    if isinstance(exc, OSError) and exc.strerror:
        return f"{name}: {exc.strerror}"[:300]
    return name


def _record_failure(conn, call: dict, exc: Exception) -> str:
    status = "failed" if call["attempts"] >= MAX_ATTEMPTS else "pending"
    error = safe_error(exc)
    cur = conn.execute(
        "UPDATE calls SET status = %(status)s, last_error = %(error)s, "
        f"next_attempt_at = now() + %(delay)s, {_RELEASE} WHERE {_OWNED}",
        {**_owner(call), "status": status, "error": error,
         "delay": timedelta(seconds=backoff_seconds(call["attempts"]))},
    )
    if cur.rowcount != 1:
        return "lost"
    log.warning("Call %s attempt %s failed (%s): %s",
                call["id"], call["attempts"], status, error)
    return "failed" if status == "failed" else "retry"


# -- Processing ----------------------------------------------------------------

def process(conn: psycopg.Connection, settings: Settings, call: dict, pbx, transcriber,
            analyzer, stop: Optional[threading.Event] = None) -> str:
    """Run one claimed call. `conn` must be in autocommit mode.

    Returns done, retry, failed, rate_limited, released (shutting down) or lost (another
    worker owns the call now; nothing was saved)."""
    from transcribe.key_pool import AllKeysExhaustedError

    stop = stop or threading.Event()

    def checkpoint():
        if stop.is_set():
            raise _Stopping
        _touch(conn, call)

    try:
        transcript = conn.execute(
            "SELECT full_text FROM transcripts WHERE call_id = %s", (call["id"],)
        ).fetchone()
        if transcript:
            text = transcript["full_text"]
        else:
            checkpoint()
            path = _fetch_audio(conn, settings, call, pbx)
            checkpoint()
            text = _transcribe(conn, settings, call, path, transcriber)
        checkpoint()
        # Agent and queue may have been filled in by a later CDR row.
        fresh = conn.execute(
            "SELECT agent_name, queue_name FROM calls WHERE id = %s", (call["id"],)
        ).fetchone()
        analysis = analyzer.analyze_text(
            text, call_id=str(call["id"]), direction=_direction(call),
            agent_name=fresh["agent_name"], queue_name=fresh["queue_name"],
        )
        _save_analysis(conn, settings, call, analysis)
    except _ClaimLost:
        log.warning("Call %s was taken over; result discarded", call["id"])
        return "lost"
    except _Stopping:
        _release(conn, call, 0)
        return "released"
    except AllKeysExhaustedError:
        _release(conn, call, _key_wait(analyzer, transcriber))
        log.warning("Rate limited; call %s put back", call["id"])
        return "rate_limited"
    except (psycopg.OperationalError, psycopg.InterfaceError):
        raise  # app database trouble: reconnect; the call is reclaimed later
    except Exception as e:  # noqa: BLE001 - every other failure is retried
        return _record_failure(conn, call, e)
    log.info("Call %s done", call["id"])
    return "done"


def _key_wait(*engines) -> float:
    for engine in engines:
        pool = getattr(engine, "_pool", None)
        if pool is not None:
            return max(pool.seconds_until_available(), 1.0)
    return 60.0


def _direction(call: dict) -> Optional[str]:
    return call["direction"] if call["direction"] in ("inbound", "outbound") else None


def _fetch_audio(conn, settings, call, pbx) -> Path:
    directory = audio_dir(settings)
    if call["audio_file"] and (directory / call["audio_file"]).is_file():
        return directory / call["audio_file"]
    name = f"{call['id']}{Path(call['record_name']).suffix.lower()}"
    pbx.fetch_recording(call["record_path"], call["record_name"], directory / name)
    cur = conn.execute(
        f"UPDATE calls SET audio_file = %(name)s WHERE {_OWNED}", {**_owner(call), "name": name}
    )
    if cur.rowcount != 1:
        raise _ClaimLost
    return directory / name


def _transcribe(conn, settings, call, path: Path, transcriber) -> str:
    result = transcriber.transcribe(
        path, language=settings.call_language or None,
        speaker_labels=("Agent", "Customer"), direction=_direction(call),
    )
    segments = [{k: s.get(k) for k in ("start", "end", "speaker", "text")}
                for s in result["segments"]]
    with conn.transaction():
        _touch(conn, call)
        conn.execute(
            "INSERT INTO transcripts (call_id, full_text, segments, model) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (call_id) DO NOTHING",
            (call["id"], result["full_text"], Jsonb(segments),
             getattr(transcriber, "model_id", settings.gemini_model)),
        )
    return result["full_text"]


def _save_analysis(conn, settings, call, analysis) -> None:
    from . import reports

    values = {"call_id": call["id"], "model": analysis.model_used}
    for column in _ANALYSIS_COLUMNS:
        value = getattr(analysis, column)
        if column in _JSON_COLUMNS and value is not None:
            value = Jsonb(value)
        values[column] = value
    columns = ("call_id", *_ANALYSIS_COLUMNS, "model")
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in (*_ANALYSIS_COLUMNS, "model"))
    with conn.transaction():
        cur = conn.execute(
            "UPDATE calls SET status = 'done', last_error = NULL, "
            f"{_RELEASE} WHERE {_OWNED}", _owner(call),
        )
        if cur.rowcount != 1:
            raise _ClaimLost
        conn.execute(
            f"INSERT INTO analyses ({', '.join(columns)}) "
            f"VALUES ({', '.join(f'%({c})s' for c in columns)}) "
            f"ON CONFLICT (call_id) DO UPDATE SET {updates}, created_at = now()", values,
        )
        reports.queue_alert(conn, settings, call["id"], datetime.now(timezone.utc))


# -- Worker loop ---------------------------------------------------------------

def _build_engines(settings: Settings):
    from transcribe.analyze import CallAnalyzer
    from transcribe.gemini_engine import GeminiTranscriber
    from transcribe.key_pool import GeminiKeyPool

    pool = GeminiKeyPool([settings.google_api_key], base_url=settings.gemini_base_url or None)
    return (
        GeminiTranscriber(model_id=settings.gemini_model, key_pool=pool),
        CallAnalyzer(model_id=settings.gemini_model, key_pool=pool,
                     output_language=settings.analysis_language),
    )


def run_worker(settings: Settings, stop: threading.Event) -> None:
    transcriber, analyzer = _build_engines(settings)
    with PbxClient(settings) as pbx:
        while not stop.is_set():
            try:
                with connect(settings, autocommit=True) as conn:
                    _work(conn, settings, pbx, transcriber, analyzer, stop)
            except Exception as e:  # noqa: BLE001 - the worker must survive outages
                log.error("Worker error, retrying: %s", type(e).__name__)
                stop.wait(IDLE_SECONDS)
    log.info("Worker stopped")


def _work(conn, settings, pbx, transcriber, analyzer, stop) -> None:
    while not stop.is_set():
        call = claim(conn)
        if call is None:
            stop.wait(IDLE_SECONDS)
        elif process(conn, settings, call, pbx, transcriber, analyzer, stop) == "rate_limited":
            stop.wait(_key_wait(analyzer, transcriber))
