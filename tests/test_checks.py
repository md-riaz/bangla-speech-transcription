"""F2: `check` names the broken dependency."""

import io
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("paramiko")
pytest.importorskip("google.genai")

from test_pbx import add_cdr, fake_pbx, ssh_settings, sshd  # noqa: F401 - fixtures

import callmonitor
from callmonitor.__main__ import main
from callmonitor.checks import run_checks


class Gemini(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        ok = self.headers["x-goog-api-key"] == "test-key"
        body = (b'{"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}' if ok else
                b'{"error":{"code":400,"message":"API key not valid","status":"INVALID"}}')
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def setup(fake_pbx, sshd, db, monkeypatch, tmp_path):  # noqa: F811
    settings, conn = fake_pbx
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gemini)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings = ssh_settings(settings, sshd,
                            gemini_base_url=f"http://127.0.0.1:{server.server_port}",
                            smtp_password="smtp-pass")

    def check_login(s):
        if s.smtp_password != "smtp-pass":
            raise RuntimeError(f"535 authentication failed for {s.smtp_password}")

    fake = SimpleNamespace(check_login=check_login)
    monkeypatch.setitem(sys.modules, "callmonitor.mailer", fake)
    monkeypatch.setattr(callmonitor, "mailer", fake, raising=False)
    (tmp_path / "recordings" / "a.wav").write_bytes(b"audio")
    add_cdr(conn, record_path=settings.pbx_recordings_root, record_name="a.wav")
    env = {"POSTGRES_PASSWORD": "p", "SECRET_KEY": "k" * 40, "GOOGLE_API_KEY": "g",
           "PBX_DB_PASSWORD": "p", "PBX_SSH_HOST": "h", "SMTP_HOST": "h", "SMTP_FROM": "a@b.test"}
    yield settings, env
    server.shutdown()


def check(capsys, settings, env):
    code = run_checks(settings, env=env)
    out = capsys.readouterr().out
    lines = {}
    for line in out.splitlines():
        status, rest = line.split(" ", 1)
        lines[rest.split(":")[0]] = status
    return code, lines, out


def test_all_pass(capsys, setup):
    code, lines, out = check(capsys, *setup)
    assert code == 0, out
    assert set(lines.values()) == {"PASS"} and len(lines) == 7


def failed(lines):
    return sorted(k for k, v in lines.items() if v == "FAIL")


def test_wrong_pbx_db_password(capsys, setup):
    settings, env = setup
    code, lines, out = check(capsys, replace(settings, pbx_db_password="wrong-pw"), env)
    assert code == 1 and failed(lines) == ["PBX database"]
    assert lines["recording"] == "SKIP" and "password authentication failed" in out


def test_wrong_app_db_password(capsys, setup):
    settings, env = setup
    code, lines, _ = check(capsys, replace(settings, db_password="wrong-pw"), env)
    assert code == 1 and failed(lines) == ["app database"]


def test_wrong_ssh_key(capsys, setup):
    settings, env = setup
    key = settings.pbx_ssh_known_hosts.replace("known_hosts", "other_key")
    code, lines, _ = check(capsys, replace(settings, pbx_ssh_key_file=key), env)
    assert code == 1 and failed(lines) == ["SSH login"]
    assert lines["PBX database"] == lines["recording"] == "SKIP"


def test_wrong_api_key_and_smtp_password(capsys, setup):
    settings, env = setup
    code, lines, out = check(
        capsys, replace(settings, google_api_key="bad-key", smtp_password="bad-pass"), env)
    assert code == 1 and failed(lines) == ["Gemini", "SMTP login"]
    assert "API key not valid" in out
    assert "bad-key" not in out and "bad-pass" not in out


def test_missing_setting_is_named(capsys, setup):
    settings, env = setup
    del env["SECRET_KEY"]
    code, lines, out = check(capsys, settings, env)
    assert code == 1 and failed(lines) == ["settings"] and "SECRET_KEY" in out


def test_create_user_reads_password_from_stdin(app_settings, db, monkeypatch):
    saved = []
    fake = SimpleNamespace(create_user=lambda conn, *args: saved.append(args))
    monkeypatch.setitem(sys.modules, "callmonitor.auth", fake)
    monkeypatch.setattr(callmonitor, "auth", fake, raising=False)
    monkeypatch.setattr("callmonitor.__main__.load_settings", lambda command: app_settings)
    monkeypatch.setattr(sys, "stdin", io.StringIO("pass word\n"))
    assert main(["create-user", "a@example.test", "--role", "admin"]) == 0
    assert saved == [("a@example.test", "pass word", "admin")]
