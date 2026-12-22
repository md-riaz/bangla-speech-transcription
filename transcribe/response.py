"""Checks shared by every Gemini response."""

from __future__ import annotations


class IncompleteResponseError(ValueError):
    """Gemini returned no text, or stopped before finishing."""


def response_text(response) -> str:
    """Return the response text, or raise if it cannot be trusted as complete."""
    for candidate in getattr(response, "candidates", None) or []:
        reason = getattr(candidate, "finish_reason", None)
        reason = getattr(reason, "name", reason)
        if reason not in (None, "STOP", "FINISH_REASON_UNSPECIFIED"):
            raise IncompleteResponseError(f"Gemini stopped early (finish_reason={reason})")
        break
    text = (response.text or "").strip()
    if not text:
        raise IncompleteResponseError("Gemini returned an empty response")
    return text
