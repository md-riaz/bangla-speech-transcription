"""Environment-based settings. Every variable is documented in .env.example."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_EXAMPLE_SECRETS = {"changeme", "change-me", "secret", "example"}

# Settings each command cannot run without.
REQUIRED = {
    "migrate": ("db_password",),
    "create-user": ("db_password",),
    "web": ("db_password", "secret_key"),
    "worker": ("db_password", "google_api_key"),
    "scheduler": ("db_password", "pbx_db_password"),
    "check": (),
}


class SettingsError(Exception):
    """Configuration is missing or invalid. The message never contains secret values."""


def _secret(default: str = ""):
    return field(default=default, repr=False)


@dataclass(frozen=True)
class Settings:
    # App
    secret_key: str = _secret()
    admin_email: str = ""
    admin_password: str = _secret()
    public_url: str = "http://localhost:8080"
    tz: str = "Asia/Dhaka"
    data_dir: str = "/data"
    # App database
    db_host: str = "db"
    db_port: int = 5432
    db_name: str = "callmonitor"
    db_user: str = "callmonitor"
    db_password: str = _secret()
    # PBX
    pbx_ssh_host: str = ""
    pbx_ssh_port: int = 22
    pbx_ssh_user: str = "callmonitor"
    pbx_ssh_key_file: str = "/ssh/id_ed25519"
    pbx_ssh_known_hosts: str = "/ssh/known_hosts"
    pbx_db_via_ssh: bool = True
    pbx_db_host: str = "127.0.0.1"
    pbx_db_port: int = 5432
    pbx_db_name: str = "fusionpbx"
    pbx_db_user: str = "callmonitor"
    pbx_db_password: str = _secret()
    recording_source: str = "sftp"
    pbx_recordings_root: str = "/var/lib/freeswitch/recordings"
    local_recordings_root: str = "/recordings"
    # Ingestion
    call_directions: tuple[str, ...] = ("inbound", "outbound")
    min_call_seconds: int = 15
    poll_interval_seconds: int = 120
    initial_backfill_hours: int = 24
    # Gemini
    google_api_key: str = _secret()
    gemini_model: str = "gemini-3.1-flash-lite"
    gemini_base_url: str = ""
    call_language: str = "bn"
    analysis_language: str = "Bangla"
    # Email
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: str = "starttls"
    smtp_user: str = ""
    smtp_password: str = _secret()
    smtp_from: str = ""
    report_recipients: tuple[str, ...] = ()
    alert_recipients: tuple[str, ...] = ()
    daily_report_time: time = time(9, 0)
    weekly_report_day: str = "sunday"
    alert_score_below: int = 50
    # Retention
    audio_retention_days: int = 30

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    @property
    def uses_ssh(self) -> bool:
        return self.pbx_db_via_ssh or self.recording_source == "sftp"

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.lower().startswith("https://")


# Environment variable names that differ from the upper-cased field name.
_ENV_NAMES = {"db_password": "POSTGRES_PASSWORD"}


def env_name(field_name: str) -> str:
    return _ENV_NAMES.get(field_name, field_name.upper())


def _convert(name: str, raw: str, default):
    if isinstance(default, bool):
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise SettingsError(f"{env_name(name)} must be true or false")
    if isinstance(default, int):
        try:
            value = int(raw)
        except ValueError:
            raise SettingsError(f"{env_name(name)} must be a whole number") from None
        if value < 0:
            raise SettingsError(f"{env_name(name)} must not be negative")
        return value
    if isinstance(default, tuple):
        return tuple(p.strip() for p in raw.split(",") if p.strip())
    if isinstance(default, time):
        try:
            return time.fromisoformat(raw)
        except ValueError:
            raise SettingsError(f"{env_name(name)} must look like 09:00") from None
    return raw


def load_settings(command: str = "check", env: Optional[Mapping[str, str]] = None) -> Settings:
    """Read settings and fail with a clear message if `command` cannot run with them."""
    env = os.environ if env is None else env
    values = {}
    for name, spec in Settings.__dataclass_fields__.items():
        raw = env.get(env_name(name), "").strip()
        if raw:  # an empty variable means "use the default"
            values[name] = _convert(name, raw, spec.default)
    s = Settings(**values)

    required = list(REQUIRED.get(command, ()))
    if command in ("worker", "scheduler"):
        if command == "scheduler" and s.uses_ssh or s.recording_source == "sftp":
            required.append("pbx_ssh_host")
    if command == "scheduler" and (s.report_recipients or s.alert_recipients):
        required += ["smtp_host", "smtp_from"]
    missing = [env_name(n) for n in dict.fromkeys(required) if not getattr(s, n)]
    if missing:
        raise SettingsError(f"Missing required settings for '{command}': {', '.join(missing)}")

    if command == "web" and (len(s.secret_key) < 32 or s.secret_key.lower() in _EXAMPLE_SECRETS):
        raise SettingsError("SECRET_KEY must be a random value of at least 32 characters")
    if s.recording_source not in ("sftp", "local"):
        raise SettingsError("RECORDING_SOURCE must be sftp or local")
    if s.smtp_security not in ("starttls", "ssl", "none"):
        raise SettingsError("SMTP_SECURITY must be starttls, ssl or none")
    if s.weekly_report_day.lower() not in WEEKDAYS:
        raise SettingsError("WEEKLY_REPORT_DAY must be a weekday name such as sunday")
    if s.poll_interval_seconds < 10:
        raise SettingsError("POLL_INTERVAL_SECONDS must be at least 10")
    try:
        ZoneInfo(s.tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise SettingsError("TZ must be a valid time zone such as Asia/Dhaka") from None
    return s
