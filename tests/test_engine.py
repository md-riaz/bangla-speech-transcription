"""Transcription parsing, key pool and GeminiTranscriber, with a mocked Gemini client."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from transcribe import key_pool
from transcribe.audio import AudioPreprocessor
from transcribe.gemini_engine import GeminiTranscriber, _parse_transcript
from transcribe.key_pool import AllKeysExhaustedError, GeminiKeyPool
from transcribe.response import IncompleteResponseError

LABELS = ("Agent", "Customer")


class RateLimited(Exception):
    code = 429


def reply(text="[00:00] [Agent]: hello", finish_reason="STOP"):
    return SimpleNamespace(
        text=text, candidates=[SimpleNamespace(finish_reason=finish_reason)]
    )


def pool_with(*clients, **kwargs):
    pool = GeminiKeyPool([f"k{i}" for i in range(len(clients))], **kwargs)
    pool._clients = dict(enumerate(clients))
    return pool


def speakers(text, labels=LABELS):
    return [s["speaker"] for s in _parse_transcript(text, labels)[0]]


def test_customer_speaking_first_stays_customer():
    segments, full = _parse_transcript(
        "[00:00] [Customer]: hello\n[00:03] [Agent]: yes", LABELS
    )
    assert [s["speaker"] for s in segments] == ["Customer", "Agent"]
    assert full == "[Customer]: hello\n[Agent]: yes"


@pytest.mark.parametrize(
    "names, expected",
    [
        (["customer", "AGENT"], ["Customer", "Agent"]),
        (["Speaker 1", "Speaker 2"], ["Agent", "Customer"]),
        (["Speaker 1", "Agent", "Speaker 1"], ["Customer", "Agent", "Customer"]),
        (["Speaker 1", "Customer"], ["Agent", "Customer"]),
        (["Customer", "Speaker 1"], ["Customer", "Agent"]),
        (["IVR", "Customer", "Agent"], ["IVR", "Customer", "Agent"]),
        (["Speaker 1", "Speaker 2", "Speaker 3"], ["Agent", "Customer", "Speaker 3"]),
    ],
)
def test_label_mapping(names, expected):
    assert speakers("\n".join(f"[00:0{i}] [{n}]: x" for i, n in enumerate(names))) == expected


def test_role_names_take_positional_labels_when_labels_are_generic():
    text = "[00:00] [Agent]: a\n[00:02] [Customer]: b"
    assert speakers(text, ("Speaker A", "Speaker B")) == ["Speaker A", "Speaker B"]


def test_long_call_timestamps():
    segments, _ = _parse_transcript(
        "[59:59] [Agent]: a\n[1:00:03] [Customer]: b\n[75:10] [Agent]: c", LABELS
    )
    assert [s["start"] for s in segments] == [3599.0, 3603.0, 4510.0]
    assert segments[0]["end"] == 3603.0


def test_continuation_preamble_and_colons():
    text = (
        "Here is the transcript:\n```\n[00:00] [Agent]: the time is 10:30\n"
        "and also: tomorrow\n\n[00:03] [Customer]:\nok\n```"
    )
    segments, full = _parse_transcript(text, LABELS)
    assert [s["text"] for s in segments] == ["the time is 10:30 and also: tomorrow", "ok"]
    assert [s["start"] for s in segments] == [0.0, 3.0]
    assert full.count("\n") == 1


def test_plain_text_is_kept():
    segments, full = _parse_transcript("just words", LABELS)
    assert full == "just words" and segments[0]["speaker"] == ""


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(key_pool.time, "monotonic", lambda: now[0])
    return now


def test_key_works_again_after_cooldown(clock):
    pool = pool_with("a", "b")
    pool.mark_exhausted(0)
    assert pool.get_client() == ("b", 1)
    assert pool.seconds_until_available() == 0
    clock[0] += 10
    pool.mark_exhausted(1)
    with pytest.raises(AllKeysExhaustedError):
        pool.get_client()
    assert pool.active_count == 0
    assert pool.seconds_until_available() == pytest.approx(50)
    clock[0] += 50
    assert pool.get_client() == ("a", 0)


def test_run_rotates_then_gives_up():
    request = MagicMock(side_effect=[RateLimited(), "done"])
    assert pool_with("a", "b").run(request) == "done"

    request = MagicMock(side_effect=RateLimited())
    with pytest.raises(AllKeysExhaustedError):
        pool_with("a", "b").run(request)
    assert request.call_count == 2


def test_run_does_not_loop_when_cooldown_already_passed():
    request = MagicMock(side_effect=RateLimited())
    with pytest.raises(AllKeysExhaustedError):
        pool_with("a", "b", cooldown=0).run(request)
    assert request.call_count == 2


def test_other_errors_are_not_retried():
    request = MagicMock(side_effect=RuntimeError("boom"))
    pool = pool_with("a", "b")
    with pytest.raises(RuntimeError):
        pool.run(request)
    assert request.call_count == 1 and pool.active_count == 2


def test_client_gets_timeout_and_base_url(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr("google.genai.Client", client)
    GeminiKeyPool(["k"], base_url="http://fake:8000").get_client()
    options = client.call_args.kwargs["http_options"]
    assert options.timeout == 300_000
    assert options.base_url == "http://fake:8000"


def test_pool_rejects_only_empty_keys():
    with pytest.raises(ValueError):
        GeminiKeyPool([""])


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "call.wav"
    path.write_bytes(b"RIFF")
    return path


def transcriber(*responses):
    client = MagicMock()
    client.models.generate_content.side_effect = list(responses)
    return GeminiTranscriber(key_pool=pool_with(client)), client


def test_duration_from_audio_and_direction_hint(audio, monkeypatch):
    monkeypatch.setattr(AudioPreprocessor, "duration", staticmethod(lambda p: 42.5))
    engine, client = transcriber(reply())
    result = engine.transcribe(audio, direction="outbound")
    assert result["duration_seconds"] == 42.5
    prompt = client.models.generate_content.call_args.kwargs["contents"][1].text
    assert "the agent is the caller" in prompt


@pytest.mark.parametrize("error", [None, FileNotFoundError("ffprobe")])
def test_duration_fallback(audio, monkeypatch, error):
    monkeypatch.setattr(
        AudioPreprocessor, "duration", MagicMock(return_value=0.0, side_effect=error)
    )
    engine, _ = transcriber(reply("[00:10] [Agent]: hi"))
    assert engine.transcribe(audio)["duration_seconds"] == 15.0


@pytest.mark.parametrize(
    "response", [reply(""), reply(None), reply(finish_reason="MAX_TOKENS")]
)
def test_failed_output_raises(audio, response):
    engine, _ = transcriber(response)
    with pytest.raises(IncompleteResponseError):
        engine.transcribe(audio)


def test_transcribe_rate_limited_on_every_key(audio):
    engine, _ = transcriber(RateLimited())
    with pytest.raises(AllKeysExhaustedError):
        engine.transcribe(audio)


def test_large_file_is_uploaded_and_deleted(audio, monkeypatch):
    audio.write_bytes(b"0" * 20 * 1_048_576)
    monkeypatch.setattr(AudioPreprocessor, "duration", staticmethod(lambda p: 1.0))
    engine, client = transcriber(reply())
    client.files.upload.return_value = SimpleNamespace(name="files/1", uri="https://x/1")
    engine.transcribe(audio)
    client.files.delete.assert_called_once_with(name="files/1")
