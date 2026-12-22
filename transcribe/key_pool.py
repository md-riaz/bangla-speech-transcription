"""
Gemini API key pool with automatic rotation on 429 RESOURCE_EXHAUSTED.

A rate-limited key is skipped for a cooldown period, then used again.

Supports multiple keys from .env / config.env so you can pool free-tier
quotas across several Google AI Studio projects:

    # Option A — comma-separated list (easiest to paste)
    GOOGLE_API_KEYS=AIza...key1,AIza...key2,AIza...key3

    # Option B — numbered keys (easy to comment one out)
    GOOGLE_API_KEY_1=AIza...key1
    GOOGLE_API_KEY_2=AIza...key2

    # Option C — original single-key format (still works)
    GOOGLE_API_KEY=AIza...key

3 free-tier keys × 20 RPD = 60 transcriptions/day at no cost.

Thread-safety: not thread-safe. The pipeline is single-threaded.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


class AllKeysExhaustedError(Exception):
    """Raised when every key in the pool is cooling down after a rate limit."""


def _is_rate_limit_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code == 429
    msg = str(exc).upper()
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg or "QUOTA_EXCEEDED" in msg


class GeminiKeyPool:
    """Round-robin key pool that rotates to the next key on 429."""

    def __init__(
        self,
        keys: list[str],
        cooldown: float = 60.0,
        timeout: float = 300.0,
        base_url: Optional[str] = None,
    ):
        # Deduplicate while preserving order
        self._keys: list[str] = list(dict.fromkeys(k for k in keys or [] if k))
        if not self._keys:
            raise ValueError(
                "No Google API keys provided. Set GOOGLE_API_KEY (or "
                "GOOGLE_API_KEYS / GOOGLE_API_KEY_1..N for multiple keys) "
                "in your .env or config.env file. "
                "Free keys: https://aistudio.google.com"
            )
        self.cooldown = cooldown
        self.timeout = timeout
        self.base_url = base_url or None
        self._current: int = 0
        self._cooling: dict[int, float] = {}  # key index -> time.monotonic() when ready
        self._clients: dict[int, Any] = {}

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    def from_env(cls, explicit_key: Optional[str] = None) -> "GeminiKeyPool":
        """Build a pool from: CLI flag > config.env > os.environ."""
        from .config import load_config
        cfg = load_config()
        base_url = cfg.get("GEMINI_BASE_URL") or os.environ.get("GEMINI_BASE_URL")

        if explicit_key:
            return cls([explicit_key], base_url=base_url)

        # Option A: GOOGLE_API_KEYS=key1,key2,...
        raw = cfg.get("GOOGLE_API_KEYS") or os.environ.get("GOOGLE_API_KEYS", "")
        if raw:
            keys = [k.strip() for k in raw.split(",") if k.strip()]
            if keys:
                log.info("Loaded %d API key(s) from GOOGLE_API_KEYS", len(keys))
                return cls(keys, base_url=base_url)

        # Option B: GOOGLE_API_KEY_1, GOOGLE_API_KEY_2, ...
        keys = []
        i = 1
        while True:
            k = cfg.get(f"GOOGLE_API_KEY_{i}") or os.environ.get(f"GOOGLE_API_KEY_{i}", "")
            if not k:
                break
            keys.append(k)
            i += 1
        if keys:
            log.info("Loaded %d API key(s) from GOOGLE_API_KEY_1..%d", len(keys), i - 1)
            return cls(keys, base_url=base_url)

        # Option C: single GOOGLE_API_KEY
        key = cfg.get("GOOGLE_API_KEY") or os.environ.get("GOOGLE_API_KEY", "")
        if key:
            return cls([key], base_url=base_url)

        raise ValueError(
            "No Google API key found. Set GOOGLE_API_KEY in your environment "
            "or config.env file. Get a free key at https://aistudio.google.com"
        )

    # ------------------------------------------------------------------
    # Runtime
    # ------------------------------------------------------------------

    def get_client(self) -> tuple[Any, int]:
        """Return (genai.Client, key_index) for the next ready key.

        Raises AllKeysExhaustedError if every key is cooling down.
        """
        for offset in range(len(self._keys)):
            idx = (self._current + offset) % len(self._keys)
            if self._ready(idx):
                break
        else:
            raise self._exhausted_error()

        self._current = idx
        if idx not in self._clients:
            from google import genai
            from google.genai import types

            self._clients[idx] = genai.Client(
                api_key=self._keys[idx],
                http_options=types.HttpOptions(
                    timeout=int(self.timeout * 1000),  # the SDK expects milliseconds
                    base_url=self.base_url,
                ),
            )
            log.debug("Gemini client created for key #%d", idx + 1)

        return self._clients[idx], idx

    def run(self, request: Callable[[Any], Any]) -> Any:
        """Call request(client), moving to another key on 429.

        Each key is tried at most once, so this never waits and never loops.
        """
        tried: set[int] = set()
        while True:
            client, idx = self.get_client()
            if idx in tried:
                raise self._exhausted_error()
            tried.add(idx)
            try:
                return request(client)
            except Exception as e:
                if not _is_rate_limit_error(e):
                    raise
                self.mark_exhausted(idx)

    def mark_exhausted(self, key_index: int) -> None:
        """Record that key_index returned 429; advance to the next key."""
        self._cooling[key_index] = time.monotonic() + self.cooldown
        log.warning(
            "Key #%d hit RESOURCE_EXHAUSTED — cooling down for %.0fs (%d ready).",
            key_index + 1, self.cooldown, self.active_count,
        )
        self._current = (key_index + 1) % len(self._keys)

    def seconds_until_available(self) -> float:
        """0 when a key is ready, otherwise the wait until the next one is."""
        now = time.monotonic()
        return min(max(0.0, self._cooling.get(i, now) - now) for i in range(len(self._keys)))

    def reset(self) -> None:
        """Clear all cooldowns."""
        self._cooling.clear()
        self._current = 0

    @property
    def active_count(self) -> int:
        return sum(self._ready(i) for i in range(len(self._keys)))

    @property
    def total_count(self) -> int:
        return len(self._keys)

    def _ready(self, idx: int) -> bool:
        return self._cooling.get(idx, 0.0) <= time.monotonic()

    def _exhausted_error(self) -> AllKeysExhaustedError:
        return AllKeysExhaustedError(
            f"All {len(self._keys)} API key(s) are rate limited (RESOURCE_EXHAUSTED). "
            f"Next retry possible in {self.seconds_until_available():.0f}s. If the daily "
            "quota is used up, wait until tomorrow or add more keys — see "
            "GOOGLE_API_KEYS in config.example.env."
        )
