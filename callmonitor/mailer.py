"""Email outbox: queue messages, send them over SMTP and retry failures."""

from __future__ import annotations

import base64
import hashlib
import logging
import smtplib
import ssl
import uuid
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import format_datetime, parseaddr

from .settings import Settings

log = logging.getLogger(__name__)

TIMEOUT = 30
MAX_BACKOFF = 3600
# 1, 2, 4 ... 32 minutes, then hourly: 53 attempts span about 48 hours.
MAX_ATTEMPTS = 53
_BATCH = 50
# The server answered and rejected this one message, so the others are still worth trying.
_MESSAGE_ERRORS = (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError)


def one_line(value: str) -> str:
    """Make a value safe for an email header."""
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split())


def enqueue(conn, kind: str, dedupe_key: str, recipients, subject: str,
            body_text: str, body_html: str) -> bool:
    """Add a message to the outbox. Does not commit. False if the key was already queued."""
    row = conn.execute(
        "INSERT INTO emails (kind, dedupe_key, recipients, subject, body_text, body_html) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (dedupe_key) DO NOTHING RETURNING id",
        (kind, dedupe_key, [one_line(r) for r in recipients], one_line(subject),
         body_text, body_html),
    ).fetchone()
    return row is not None


def queue_test(conn, settings: Settings) -> None:
    recipients = tuple(dict.fromkeys(settings.report_recipients + settings.alert_recipients))
    if not recipients:
        return
    text = "This is a test message from the call monitoring service."
    with conn.transaction():
        enqueue(conn, "test", f"test:{uuid.uuid4().hex}", recipients,
                "Call monitor test email", text, f"<p>{text}</p>")


@contextmanager
def _session(settings: Settings):
    """A connected, encrypted (unless SMTP_SECURITY=none) and authenticated SMTP client."""
    host, port = settings.smtp_host, settings.smtp_port
    if settings.smtp_security == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(host, port, timeout=TIMEOUT)
    try:
        if settings.smtp_security == "starttls":
            # Raises if the server does not offer STARTTLS; there is no plain-text fallback.
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        yield smtp
    finally:
        try:
            smtp.quit()
        except OSError:  # includes SMTPException; the outcome is already decided
            smtp.close()


def check_login(settings: Settings) -> None:
    """Raise if the SMTP server cannot be reached or refuses the login."""
    if not settings.smtp_host:
        raise ValueError("SMTP_HOST is not set")
    with _session(settings) as smtp:
        code, _ = smtp.noop()
        if code != 250:
            raise smtplib.SMTPResponseException(code, "NOOP failed")


def build_message(settings: Settings, email: dict) -> EmailMessage:
    sender = one_line(settings.smtp_from)
    domain = parseaddr(sender)[1].rpartition("@")[2] or "callmonitor.invalid"
    digest = hashlib.sha256(email["dedupe_key"].encode()).hexdigest()[:32]
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(one_line(r) for r in email["recipients"])
    msg["Subject"] = one_line(email["subject"])
    msg["Date"] = format_datetime(email["created_at"].astimezone(settings.zone))
    msg["Message-ID"] = f"<{digest}@{domain}>"
    msg.set_content(email["body_text"], charset="utf-8", cte="base64")
    msg.add_alternative(email["body_html"], subtype="html", charset="utf-8", cte="base64")
    return msg


def _describe(exc: Exception, settings: Settings) -> str:
    text = f"{type(exc).__name__}: {exc}"
    for secret in (settings.smtp_password, settings.smtp_user):
        if secret:
            for form in (secret, base64.b64encode(secret.encode()).decode()):
                text = text.replace(form, "***")
    return one_line(text)[:500]


def _claim(conn) -> dict | None:
    # The attempt and the next retry time are committed before talking to the server, so a
    # crash or a second sender cannot send the same message again straight away.
    row = conn.execute(
        "UPDATE emails SET attempts = attempts + 1, next_attempt_at = now() + "
        "make_interval(secs => LEAST(60 * power(2, LEAST(attempts, 10)), %s)) "
        "WHERE id = (SELECT id FROM emails WHERE status = 'pending' AND next_attempt_at <= now() "
        "ORDER BY next_attempt_at, id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *",
        (MAX_BACKOFF,),
    ).fetchone()
    conn.commit()
    return row


def _deliver(settings: Settings, email: dict) -> dict:
    msg = build_message(settings, email)
    with _session(settings) as smtp:
        return smtp.send_message(
            msg, from_addr=parseaddr(msg["From"])[1], to_addrs=list(email["recipients"])
        )


def send_pending(conn, settings: Settings) -> int:
    """Send due messages one at a time. Returns the number sent."""
    if not settings.smtp_host:
        return 0
    sent = 0
    for _ in range(_BATCH):
        email = _claim(conn)
        if email is None:
            break
        try:
            refused = _deliver(settings, email)
        except Exception as exc:  # any failure must be recorded and must not stop the scheduler
            error = _describe(exc, settings)
            status = "failed" if email["attempts"] >= MAX_ATTEMPTS else "pending"
            conn.execute("UPDATE emails SET status = %s, last_error = %s WHERE id = %s",
                         (status, error, email["id"]))
            conn.commit()
            log.warning("Email %s (%s) not sent, attempt %s: %s", email["id"], email["kind"],
                        email["attempts"], type(exc).__name__)
            if isinstance(exc, OSError) and not isinstance(exc, _MESSAGE_ERRORS):
                break  # the server is unreachable or misconfigured; try again next round
            continue
        # Resending would duplicate the mail for everyone who did get it.
        error = None
        if refused:
            detail = "; ".join(f"{addr} ({code})" for addr, (code, _) in refused.items())
            error = f"Refused for: {detail}"[:500]
        conn.execute(
            "UPDATE emails SET status = 'sent', sent_at = now(), last_error = %s WHERE id = %s",
            (error, email["id"]),
        )
        conn.commit()
        sent += 1
    return sent
