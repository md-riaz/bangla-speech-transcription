"""Passwords, users, login throttling and the small request-safety helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from .settings import Settings

ROLES = ("admin", "viewer")
MAX_PASSWORD_LENGTH = 1024
_N, _R, _P = 2**14, 8, 1


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8", "surrogatepass"), salt=salt, n=n, r=r, p=p,
        maxmem=64 * 1024 * 1024, dklen=32,
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _N, _R, _P)
    parts = [base64.b64encode(b).decode("ascii") for b in (salt, digest)]
    return f"scrypt${_N}${_R}${_P}${parts[0]}${parts[1]}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt" or len(password) > MAX_PASSWORD_LENGTH:
            return False
        actual = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
        return hmac.compare_digest(actual, base64.b64decode(digest))
    except (ValueError, MemoryError):
        return False


def create_user(conn, email: str, password: str, role: str = "viewer") -> None:
    """Create a user, or reset the password and role of an existing one."""
    email = email.strip()
    if not email or not password or len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError("An email and a password are required")
    if role not in ROLES:
        raise ValueError("Role must be admin or viewer")
    conn.execute(
        "INSERT INTO users (email, password_hash, role) VALUES (%s, %s, %s) "
        "ON CONFLICT (lower(email)) DO UPDATE SET password_hash = excluded.password_hash, "
        "role = excluded.role, active = true",
        (email, hash_password(password), role),
    )


def bootstrap_admin(conn, settings: Settings) -> None:
    if not settings.admin_email or not settings.admin_password:
        return
    if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
        create_user(conn, settings.admin_email, settings.admin_password, "admin")


_dummy_hash = ""


def authenticate(conn, email: str, password: str):
    """Return the active user for these credentials, or None."""
    global _dummy_hash
    user = None
    if "\x00" not in email:
        user = conn.execute(
            "SELECT * FROM users WHERE lower(email) = lower(%s) AND active", (email.strip(),)
        ).fetchone()
    if user is None:
        # Same work as a real check, so response time does not reveal which accounts exist.
        _dummy_hash = _dummy_hash or hash_password(secrets.token_hex(16))
        verify_password(password, _dummy_hash)
        return None
    return user if verify_password(password, user["password_hash"]) else None


def fingerprint(password_hash: str) -> str:
    """Stored in the session so that a password reset signs the user out."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


class Throttle:
    """In-memory limit on failed attempts per key, bounded to `max_keys` entries."""

    def __init__(self, limit: int, window: float = 900.0, max_keys: int = 10_000):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self._hits: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def take(self, key: str) -> bool:
        """Count an attempt before it is checked, so parallel guesses cannot slip through."""
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.pop(key, []) if now - t < self.window]
            allowed = len(hits) < self.limit
            if allowed:
                hits.append(now)
            self._hits[key] = hits
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
            return allowed

    def refund(self, key: str) -> None:
        with self._lock:
            if self._hits.get(key):
                self._hits[key].pop()

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


def safe_next(target: str) -> str:
    """Only allow redirects to a path on this site."""
    if (
        not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or any(ord(c) < 32 or ord(c) == 127 for c in target)
    ):
        return "/"
    parts = urlsplit(target)
    return "/" if parts.scheme or parts.netloc else target


def csrf_token(session) -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def csrf_valid(session, submitted) -> bool:
    expected = session.get("csrf")
    if not expected or not isinstance(submitted, str):
        return False
    return hmac.compare_digest(expected.encode(), submitted.encode("utf-8", "surrogatepass"))
