"""Assertions against the running end-to-end stack. Started by run.sh, standard library only."""

import http.cookiejar
import json
import os
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

COMPOSE = shlex.split(os.environ["E2E_COMPOSE"])
with open(os.environ["CALLMONITOR_ENV_FILE"]) as f:
    ENV = dict(line.rstrip("\n").split("=", 1) for line in f if "=" in line)
BASE = ENV["PUBLIC_URL"]
ARCHIVE = "/var/lib/freeswitch/recordings/e2e.test/archive"
AGENT = "11111111-1111-1111-1111-111111111111"
QUEUE = "22222222-2222-2222-2222-222222222222"
EXTENSION = "33333333-3333-3333-3333-333333333333"
DOMAIN = "44444444-4444-4444-4444-444444444444"


def compose(*args, check=True, stdin=None, text=True):
    result = subprocess.run([*COMPOSE, *args], input=stdin, capture_output=True, text=text,
                            timeout=300)
    if check and result.returncode:
        raise AssertionError(f"compose {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
    return result


def step(message):
    print(f"== {message}", flush=True)


def wait_for(what, probe, timeout=180):
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = probe()
            if value:
                return value
        except (AssertionError, OSError, ValueError):
            pass
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(3)


def app_sql(query):
    return compose("exec", "-T", "db", "psql", "-U", "callmonitor", "-d", "callmonitor",
                   "-tAc", query).stdout.strip()


def internal_json(url, payload=None):
    """Request a service that publishes no port, from inside the web container."""
    code = ("import sys, urllib.request as u; d = sys.stdin.buffer.read() or None; "
            "print(u.urlopen(u.Request(sys.argv[1], d, {'Content-Type': 'application/json'}), "
            "timeout=10).read().decode())")
    body = json.dumps(payload) if payload is not None else ""
    return json.loads(compose("exec", "-T", "web", "python", "-c", code, url, stdin=body).stdout)


def gemini_stats():
    return internal_json("http://fakegemini:8000/admin/stats")


def fail_next(mode, target):
    internal_json("http://fakegemini:8000/admin/mode",
                  {"mode": mode, "target": target, "count": 1})


def mails():
    return internal_json("http://mailpit:8025/api/v1/messages?limit=100")["messages"]


def add_cdr(number, recording, seconds=20, direction="inbound", cc_side="", agent="",
            queue="", extension=""):
    def uuid(value):
        return f"'{value}'" if value else "NULL"

    record_path = ARCHIVE if recording else ""
    record_name = f"{recording}.wav" if recording else ""
    end = int(time.time()) - 300
    query = (
        "INSERT INTO v_xml_cdr VALUES ("
        f"'00000000-0000-0000-0000-{number:012d}', '{DOMAIN}', {uuid(extension)}, "
        f"'{direction}', 'Synthetic Caller', '0000000{number:03d}', '1001', "
        f"{end - seconds}, {end}, {seconds}, '{record_path}', '{record_name}', {seconds}, "
        f"'{cc_side}', '{agent}', '', {uuid(queue)})"
    )
    pbx_sql(query)


def pbx_sql(query):
    compose("exec", "-T", "fakepbx", "psql", "-U", "postgres", "-d", "fusionpbx",
            "-v", "ON_ERROR_STOP=1", "-c", query)


def call_row(recording, columns):
    return app_sql(f"SELECT {columns} FROM calls WHERE record_name = '{recording}.wav'")


def wait_done(recording, timeout=240):
    wait_for(f"call {recording} to be done",
             lambda: call_row(recording, "status") == "done", timeout)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Browser:
    def __init__(self):
        jar = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        self.opener = urllib.request.build_opener(jar, NoRedirect)

    def request(self, path, form=None, headers=None):
        data = urllib.parse.urlencode(form).encode() if form else None
        request = urllib.request.Request(BASE + path, data, headers or {})
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()


def healthy():
    return Browser().request("/healthz")[0] == 200


def check_dashboard():
    step("dashboard: login required, login works, pages and audio served")
    call_id = call_row("queue", "id")
    anonymous = Browser()
    for path in ("/", "/calls", f"/calls/{call_id}", "/agents", "/emails"):
        status = anonymous.request(path)[0]
        assert status == 303, f"{path} without login: {status}"
    assert anonymous.request(f"/calls/{call_id}/audio")[0] == 401

    user = Browser()
    page = user.request("/login")[2].decode()
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    status, headers, _ = user.request("/login", {
        "email": ENV["ADMIN_EMAIL"], "password": ENV["ADMIN_PASSWORD"], "csrf_token": token,
    })
    assert status == 303, f"login: {status}"
    for path in ("/", "/calls", "/agents", "/emails"):
        status = user.request(path)[0]
        assert status == 200, f"{path}: {status}"
    status, _, body = user.request(f"/calls/{call_id}")
    assert status == 200 and "E2E-TRANSCRIPT-MARKER" in body.decode()
    status, _, body = user.request(f"/calls/{call_id}/audio", headers={"Range": "bytes=0-99"})
    assert status == 206 and len(body) == 100, f"audio range: {status}, {len(body)} bytes"


def check_containers():
    step("containers run as non-root; only the web port is published")
    for service, uid in (("web", "10001"), ("worker", "10001"), ("scheduler", "10001"),
                         ("db", "70")):
        actual = compose("exec", "-T", service, "id", "-u").stdout.strip()
        assert actual == uid, f"{service} runs as uid {actual}"
    for service in ("db", "scheduler", "worker", "fakepbx"):
        ident = compose("ps", "-q", service).stdout.strip()
        ports = subprocess.run(["docker", "port", ident], capture_output=True, text=True).stdout
        assert not ports.strip(), f"{service} publishes {ports}"


def check_dependency_failures():
    step("check names the broken dependency")
    for override, expected in (
        ("PBX_DB_PASSWORD=wrong-password", "FAIL PBX database"),
        ("PBX_SSH_KEY_FILE=/ssh/missing", "FAIL SSH login"),
    ):
        result = compose("run", "--rm", "-T", "-e", override, "scheduler", "check", check=False)
        assert result.returncode != 0 and expected in result.stdout, result.stdout


def check_logs():
    step("logs contain no secrets or transcript text")
    logs = compose("logs", "--no-color", "db", "migrate", "scheduler", "worker", "web").stdout
    for key in ("SECRET_KEY", "ADMIN_PASSWORD", "POSTGRES_PASSWORD", "PBX_DB_PASSWORD",
                "GOOGLE_API_KEY"):
        assert ENV[key] not in logs, f"{key} appears in the logs"
    assert "E2E-TRANSCRIPT-MARKER" not in logs, "transcript text appears in the logs"


def check_backup_restore():
    step("database backup and restore as documented")
    before = app_sql("SELECT count(*) FROM calls")
    dump = compose("exec", "-T", "db", "pg_dump", "-U", "callmonitor", "-Fc", "callmonitor",
                   text=False).stdout
    compose("stop", "web", "worker", "scheduler")
    compose("exec", "-T", "db", "dropdb", "-U", "callmonitor", "--force", "callmonitor")
    compose("exec", "-T", "db", "createdb", "-U", "callmonitor", "callmonitor")
    compose("exec", "-T", "db", "pg_restore", "-U", "callmonitor", "-d", "callmonitor",
            "--exit-on-error", stdin=dump, text=False)
    compose("up", "-d")
    wait_for("web after restore", healthy)
    assert app_sql("SELECT count(*) FROM calls") == before


def main():
    step("stack becomes healthy")
    wait_for("web /healthz", healthy)

    step("insert call records on the fake PBX")
    pbx_sql("INSERT INTO v_call_center_agents (call_center_agent_uuid, domain_uuid, agent_name) "
            f"VALUES ('{AGENT}', '{DOMAIN}', 'Agent Karim')")
    pbx_sql(f"INSERT INTO v_call_center_queues VALUES ('{QUEUE}', '{DOMAIN}', 'Support')")
    pbx_sql(f"INSERT INTO v_extensions VALUES ('{EXTENSION}', '{DOMAIN}', '1002', 'Agent Rina')")
    # One queue call with a member leg and an agent leg for the same recording.
    add_cdr(1, "queue", cc_side="member", queue=QUEUE)
    add_cdr(2, "queue", cc_side="agent", agent=AGENT, queue=QUEUE)
    add_cdr(3, "outbound", direction="outbound", extension=EXTENSION)
    # None of these may be processed: too short, internal, not recorded.
    add_cdr(4, "call", seconds=5)
    add_cdr(5, "call", direction="local")
    add_cdr(6, "")

    step("calls reach done")
    wait_done("queue")
    wait_done("outbound")
    assert app_sql("SELECT count(*) FROM calls") == "2", "expected exactly two calls"
    assert call_row("queue", "agent_name, queue_name") == "Agent Karim|Support"
    assert call_row("outbound", "agent_name") == "Agent Rina"
    assert app_sql("SELECT DISTINCT agent_score FROM analyses") == "52"

    step("daily report and one alert per call arrive")
    wait_for("report and alert mail",
             lambda: sum(m["Subject"].startswith("Call alert:") for m in mails()) >= 2
             and any(not m["Subject"].startswith("Call alert:") for m in mails()), 90)
    subjects = [m["Subject"] for m in mails()]
    assert sum(s.startswith("Call alert:") for s in subjects) == 2, subjects

    step("check passes, including a test email")
    output = compose("run", "--rm", "-T", "scheduler", "check", "--send-test-email").stdout
    print(output)
    assert "FAIL" not in output

    check_dashboard()
    check_containers()
    check_dependency_failures()

    step("invalid analysis is retried without transcribing again")
    before = gemini_stats()
    fail_next("invalid_json", "analysis")
    add_cdr(7, "invalid-json")
    wait_done("invalid-json")
    after = gemini_stats()
    assert after["failed"] == before["failed"] + 1, (before, after)
    assert after["audio"] == before["audio"] + 1, (before, after)
    assert call_row("invalid-json", "attempts") == "2"

    step("rate limiting delays a call without using an attempt")
    fail_next("429", "audio")
    add_cdr(8, "rate-limit")
    wait_done("rate-limit")
    assert gemini_stats()["failed"] == after["failed"] + 1
    assert call_row("rate-limit", "attempts") == "1"

    check_logs()

    step("data survives down and up")
    emails = app_sql("SELECT count(*) FROM emails WHERE kind <> 'test'")
    compose("down")
    compose("up", "-d")
    wait_for("web after restart", healthy)
    assert app_sql("SELECT count(*) FROM calls WHERE status = 'done'") == "4"
    time.sleep(20)  # at least one scheduler round: nothing may be queued again
    assert app_sql("SELECT count(*) FROM emails WHERE kind <> 'test'") == emails

    check_backup_restore()
    step("all end-to-end checks passed")


if __name__ == "__main__":
    main()
