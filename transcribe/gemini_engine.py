"""
Google Gemini transcription backend.

Default model: gemini-3.1-flash-lite
  - 500 RPD free, 15 RPM
  - Excellent Bengali accuracy on 8 kHz phone audio
  - Handles stereo speaker separation natively via prompt

Also available: gemini-2.5-flash (20 RPD free, slightly higher quality)

Multiple API keys multiply free-tier quota automatically — see config.example.env.
Get free keys at: https://aistudio.google.com
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Optional

from .audio import AudioPreprocessor
from .key_pool import GeminiKeyPool
from .response import response_text

log = logging.getLogger(__name__)

# Prompt that asks Gemini to return structured speaker-labelled Bengali text.
# We also ask for approximate timestamps so we can build SRT output.
_PROMPT = """\
Transcribe this audio call recording accurately.

Rules:
- Transcribe EXACTLY what is said — do not summarise or paraphrase.
- Use the native script of the language spoken (e.g. Bengali script for Bengali).
- Label each speaker turn as [Speaker 1]: or [Speaker 2]: (or Agent/Customer if those roles are clear from context).
- Include approximate timestamps in [MM:SS] format at the start of each turn.
- If you cannot hear a section clearly, write [inaudible].
- If there is no speech at all, output only: [00:00] [Speaker 1]: [inaudible]

Format example:
[00:00] [Agent]: আসসালামু আলাইকুম।
[00:03] [Customer]: হ্যালো, আমি জানতে চাই...

Output ONLY the transcript. No explanation, no preamble.
"""

_DIRECTION_HINTS = {
    "inbound": "This is an inbound call: the customer is the caller and the agent answers.",
    "outbound": "This is an outbound call: the agent is the caller and the customer answers.",
}

# "[MM:SS] [Speaker]: text"; MMM:SS and H:MM:SS are accepted for long calls.
_LINE_RE = re.compile(
    r"^\[?((?:\d{1,2}:)?\d{1,3}:\d{2})\]?\s*\[?([^\]:\n]+)\]?:\s*(.*)$"
)
_GENERIC_RE = re.compile(r"speaker(\d+|[a-z])")


def _speaker_key(name: str) -> str:
    return re.sub(r"[\s*_]+", "", name).lower()


def _map_speakers(names: list[str], speaker_labels: tuple) -> dict[str, str]:
    """Map the model's speaker names to the caller's labels.

    A name that matches a label keeps it. Generic names (and Agent/Customer when the
    labels are something else) take the unused labels in order of appearance.
    """
    known = {_speaker_key(label): label for label in speaker_labels}
    first_seen: dict[str, str] = {}
    for name in names:
        first_seen.setdefault(_speaker_key(name), name)
    free = [label for key, label in known.items() if key not in first_seen]
    mapping = {}
    for key, name in first_seen.items():
        if key in known:
            mapping[key] = known[key]
        elif free and (_GENERIC_RE.fullmatch(key) or key in ("agent", "customer")):
            mapping[key] = free.pop(0)
        else:
            mapping[key] = name
    return mapping


def _parse_transcript(text: str, speaker_labels: tuple) -> tuple[list, str]:
    """Parse Gemini's free-text response into our standard segment list."""
    turns: list[list] = []  # [start seconds, model speaker name, text]
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("```"):
            continue
        m = _LINE_RE.match(line)
        if m:
            start = 0
            for part in m.group(1).split(":"):
                start = start * 60 + int(part)
            turns.append([float(start), m.group(2).strip(), m.group(3).strip()])
        elif turns:  # continuation; anything before the first turn is preamble
            turns[-1][2] = f"{turns[-1][2]} {line}".strip()

    turns = [t for t in turns if t[2]]
    mapping = _map_speakers([t[1] for t in turns], speaker_labels)
    segments = [
        _segment(start, mapping[_speaker_key(name)], content)
        for start, name, content in turns
    ]

    # Fill in end times
    for i, seg in enumerate(segments[:-1]):
        seg["end"] = segments[i + 1]["start"]
    if segments:
        segments[-1]["end"] = segments[-1]["start"] + 5.0
    full_text = "\n".join(f"[{s['speaker']}]: {s['text']}" for s in segments)

    # If parsing produced nothing (Gemini returned plain text), wrap it all
    # in a single segment so output files are still written.
    if not segments and text.strip():
        segments = [_segment(0.0, "", text.strip())]
        full_text = text.strip()

    return segments, full_text


def _segment(start: float, speaker: str, text: str) -> dict:
    return {
        "start": start,
        "end": start,
        "speaker": speaker,
        "text": text,
        "avg_logprob": 0.0,
        "no_speech_prob": 0.0,
        "compression_ratio": 1.0,
    }


def _probe_duration(path: Path) -> float:
    try:
        return AudioPreprocessor.duration(path)
    except OSError:  # ffprobe not installed
        return 0.0


class GeminiTranscriber:
    """Wraps Google Gemini for audio transcription with key-pool rotation."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_id: str = "gemini-3.1-flash-lite",
        key_pool: Optional[GeminiKeyPool] = None,
    ):
        self.model_id = model_id
        try:
            from google import genai  # noqa: F401 — validate install early
        except ImportError:
            raise SystemExit(
                "google-genai package not installed. Run: pip install '.[gemini]'"
            )
        self._pool = key_pool or GeminiKeyPool.from_env(explicit_key=api_key)
        log.info(
            "Gemini transcription backend ready (model=%s, keys=%d)",
            self.model_id, self._pool.total_count,
        )

    def transcribe(
        self,
        audio_path,
        language: Optional[str] = None,
        speaker_labels: tuple = ("Agent", "Customer"),
        direction: Optional[str] = None,  # "inbound" or "outbound"
        diarize: bool = True,  # accepted for interface parity; diarization is always on via prompt
    ) -> dict:
        """Upload audio to Gemini and transcribe.

        Gemini handles stereo natively — no manual channel splitting needed.
        Files over ~19 MB are sent via the File API. On 429 RESOURCE_EXHAUSTED
        the next key in the pool is tried automatically. Raises if the response
        is empty or truncated.
        """
        path = Path(audio_path)
        if not path.exists():
            raise FileNotFoundError(f"Audio file not found: {audio_path}")

        size_mb = path.stat().st_size / 1_048_576
        log.info("Transcribing via Gemini %s: %s (%.1f MB)", self.model_id, path.name, size_mb)
        t = time.time()

        from google.genai import types

        mime = _mime_type(path.suffix)
        lang_hint = f"\nThe language spoken is primarily {language} (ISO code). " if language else ""
        prompt = _PROMPT + lang_hint
        if direction in _DIRECTION_HINTS:
            prompt += f"\n{_DIRECTION_HINTS[direction]}\n"

        def request(client):
            uploaded = None
            try:
                if size_mb > 19:
                    log.info("  File > 19 MB — uploading via Gemini File API...")
                    uploaded = client.files.upload(file=str(path), config={"mime_type": mime})
                    audio = types.Part.from_uri(file_uri=uploaded.uri, mime_type=mime)
                else:
                    audio = types.Part.from_bytes(data=path.read_bytes(), mime_type=mime)
                return client.models.generate_content(
                    model=self.model_id,
                    contents=[audio, types.Part.from_text(text=prompt)],
                )
            finally:
                if uploaded:
                    try:
                        client.files.delete(name=uploaded.name)
                    except Exception:
                        pass

        raw_text = response_text(self._pool.run(request))
        segments, full_text = _parse_transcript(raw_text, speaker_labels)
        duration = _probe_duration(path) or (segments[-1]["end"] if segments else 0.0)
        elapsed = time.time() - t

        log.info("  Done: %d segments, took %.1fs", len(segments), elapsed)
        return {
            "segments": segments,
            "full_text": full_text,
            "language_detected": language or "auto",
            "language_confidence": 1.0,
            "duration_seconds": duration,
            "processing_time_seconds": round(elapsed, 2),
            "speakers_separated": True,
        }


def _mime_type(suffix: str) -> str:
    return {
        ".mp3": "audio/mp3",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".opus": "audio/opus",
        ".flac": "audio/flac",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".amr": "audio/amr",
    }.get(suffix.lower(), "audio/wav")
