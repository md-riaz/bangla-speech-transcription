"""The mailer against a small real SMTP server on localhost."""

import email
import shutil
import socketserver
import ssl
import subprocess
import threading
from dataclasses import replace
from email import policy

import pytest

from callmonitor import mailer
from callmonitor.db import connect


class SmtpHandler(socketserver.StreamRequestHandler):
    def reply(self, text):
        self.wfile.write(f"{text}\r\n".encode())

    def handle(self):
        server = self.server
        self.reply("220 test")
        recipients = []
        while line := self.rfile.readline().decode().rstrip("\r\n"):
            verb = line[:4].upper()
            server.commands.append(verb)
            if verb == "EHLO":
                if server.auth_error:
                    self.reply("250-test\r\n250 AUTH PLAIN")
                elif server.offer_starttls:
                    self.reply("250-test\r\n250 STARTTLS")
                else:
                    self.reply("250 test")
            elif verb == "STAR":
                self.reply("454 TLS not available")
            elif verb == "AUTH":
                self.reply(f"535 {server.auth_error}")
            elif verb == "MAIL":
                recipients = []
                self.reply("250 ok")
            elif verb == "RCPT":
                address = line.split("<")[1].split(">")[0]
                if address in server.refuse:
                    self.reply("550 no such user")
                else:
                    recipients.append(address)
                    self.reply("250 ok")
            elif verb == "DATA":
                self.reply("354 go")
                data = b""
                while (chunk := self.rfile.readline()) != b".\r\n":
                    data += chunk
                server.messages.append((recipients, data))
                self.reply("250 ok")
            elif verb == "QUIT":
                self.reply("221 bye")
                return
            else:
                self.reply("250 ok")


class SmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port=0):
        super().__init__(("127.0.0.1", port), SmtpHandler)
        self.messages, self.commands, self.refuse = [], [], set()
        self.offer_starttls, self.auth_error = False, ""
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]

    def stop(self):
        self.shutdown()
        self.server_close()


@pytest.fixture
def server():
    smtp = SmtpServer()
    yield smtp
    smtp.stop()


@pytest.fixture
def settings(app_settings, server):
    return replace(app_settings, smtp_port=server.port, smtp_security="none")


def queue(db, key="alert:1", recipients=("a@example.test",), subject="বিষয়"):
    return mailer.enqueue(db, "alert", key, recipients, subject, "বাংলা লেখা", "<p>বাংলা</p>")


def rows(db):
    return db.execute("SELECT * FROM emails ORDER BY id").fetchall()


def make_due(db):
    db.execute("UPDATE emails SET next_attempt_at = now() WHERE status = 'pending'")


def test_sends_utf8_multipart_once(db, settings, server):
    assert queue(db, subject="রিপোর্ট\r\nBcc: evil@example.test")
    assert not queue(db)  # same dedupe key
    assert mailer.send_pending(db, settings) == 1
    assert mailer.send_pending(db, settings) == 0
    ((recipients, data),) = server.messages
    msg = email.message_from_bytes(data, policy=policy.default)
    assert recipients == ["a@example.test"] and msg["Bcc"] is None
    assert msg["Subject"] == "রিপোর্ট Bcc: evil@example.test"
    assert msg.get_body(("plain",)).get_content().strip() == "বাংলা লেখা"
    assert "বাংলা" in msg.get_body(("html",)).get_content()
    assert msg["Date"] and msg["Message-ID"].endswith("@example.test>")
    assert msg["Message-ID"] == mailer.build_message(settings, rows(db)[0])["Message-ID"]
    (row,) = rows(db)
    assert row["status"] == "sent" and row["sent_at"] and row["attempts"] == 1


def test_outage_then_recovery(db, settings, server):
    port = server.port
    server.stop()
    queue(db, "alert:1")
    queue(db, "alert:2")
    with connect(settings) as conn:  # not autocommit: progress must still be committed
        assert mailer.send_pending(conn, settings) == 0
    first, second = rows(db)
    assert first["status"] == "pending" and first["attempts"] == 1 and first["last_error"]
    assert second["attempts"] == 0  # one failed connection ends the round
    assert first["next_attempt_at"] > first["created_at"]
    mailer.send_pending(db, settings)
    make_due(db)
    back = SmtpServer(port)
    try:
        assert mailer.send_pending(db, settings) == 2
    finally:
        back.stop()
    assert [r["status"] for r in rows(db)] == ["sent", "sent"]
    assert len(back.messages) == 2


def test_backoff_is_capped_and_gives_up_after_about_48_hours(db, settings, server):
    server.stop()
    queue(db)
    waits = []
    for attempt in range(1, mailer.MAX_ATTEMPTS + 1):
        make_due(db)
        mailer.send_pending(db, settings)
        row = db.execute(
            "SELECT *, extract(epoch FROM next_attempt_at - now()) AS wait FROM emails"
        ).fetchone()
        waits.append(float(row["wait"]))
        assert row["status"] == ("failed" if attempt == mailer.MAX_ATTEMPTS else "pending")
    assert 55 < waits[0] <= 60 and max(waits) <= 3600
    assert 47 * 3600 < sum(waits) < 50 * 3600


def test_starttls_is_never_downgraded(db, settings, server):
    queue(db)
    secure = replace(settings, smtp_security="starttls")
    for offered in (False, True):  # not advertised, then advertised but refused
        server.offer_starttls = offered
        make_due(db)
        assert mailer.send_pending(db, secure) == 0
        with pytest.raises(OSError):
            mailer.check_login(secure)
    assert server.messages == [] and "MAIL" not in server.commands
    assert rows(db)[0]["status"] == "pending"


def test_errors_are_stored_without_credentials(db, settings, server):
    server.auth_error = "bad login for mailuser with hunter2-password"
    secure = replace(settings, smtp_user="mailuser", smtp_password="hunter2-password")
    queue(db)
    mailer.send_pending(db, secure)
    error = rows(db)[0]["last_error"]
    assert "535" in error and "hunter2" not in error and "mailuser" not in error


def test_partial_refusal_is_recorded_and_not_resent(db, settings, server):
    server.refuse = {"gone@example.test"}
    queue(db, recipients=("a@example.test", "gone@example.test"))
    assert mailer.send_pending(db, settings) == 1
    make_due(db)
    assert mailer.send_pending(db, settings) == 0
    row = rows(db)[0]
    assert row["status"] == "sent" and "gone@example.test (550)" in row["last_error"]
    assert len(server.messages) == 1


def test_a_refused_message_does_not_block_the_others(db, settings, server):
    server.refuse = {"gone@example.test"}
    queue(db, "alert:1", recipients=("gone@example.test",))
    queue(db, "alert:2")
    assert mailer.send_pending(db, settings) == 1
    assert [r["status"] for r in rows(db)] == ["pending", "sent"]


def test_queue_test_and_check_login(db, settings, server):
    mailer.check_login(settings)
    mailer.queue_test(db, settings)
    assert mailer.send_pending(db, settings) == 1
    assert server.messages[0][0] == ["boss@example.test", "qa@example.test"]


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is needed")
def test_ssl_verifies_the_certificate(db, settings, tmp_path, monkeypatch):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
         "-keyout", key, "-out", cert], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    class TlsServer(SmtpServer):
        def get_request(self):
            sock, addr = super().get_request()
            return context.wrap_socket(sock, server_side=True,
                                       do_handshake_on_connect=False), addr

        def handle_error(self, request, client_address):
            pass  # the rejected handshake is the point of the test

    smtp = TlsServer()
    try:
        secure = replace(settings, smtp_port=smtp.port, smtp_security="ssl")
        queue(db)
        assert mailer.send_pending(db, secure) == 0
        assert "CERTIFICATE_VERIFY_FAILED" in rows(db)[0]["last_error"]
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))  # now the certificate is trusted
        make_due(db)
        assert mailer.send_pending(db, secure) == 1
    finally:
        smtp.stop()
