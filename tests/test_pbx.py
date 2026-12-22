"""PBX connector tests: a fake FusionPBX schema in Postgres and a real local sshd."""

import getpass
import os
import shutil
import signal
import socket
import subprocess
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("paramiko")

from callmonitor import pbx
from callmonitor.db import connect

DOMAIN = uuid.uuid4()
QUEUE = uuid.uuid4()
AGENT = uuid.uuid4()
EXTENSION = uuid.uuid4()
SSHD = "/usr/sbin/sshd"

SCHEMA = """
CREATE TABLE v_xml_cdr (
    xml_cdr_uuid uuid PRIMARY KEY, domain_uuid uuid, extension_uuid uuid, direction text,
    caller_id_name text, caller_id_number text, destination_number text,
    start_epoch numeric, end_epoch numeric, billsec numeric, record_path text,
    record_name text, record_length numeric, cc_side text, cc_agent text, cc_queue text,
    call_center_queue_uuid uuid);
CREATE TABLE v_call_center_agents (
    call_center_agent_uuid uuid PRIMARY KEY, domain_uuid uuid, agent_name text);
CREATE TABLE v_call_center_queues (call_center_queue_uuid uuid PRIMARY KEY, queue_name text);
CREATE TABLE v_extensions (
    extension_uuid uuid PRIMARY KEY, domain_uuid uuid, extension text,
    effective_caller_id_name text);
"""


@pytest.fixture
def fake_pbx(app_settings, tmp_path):
    """Returns (settings, connection): the test database doubles as the FusionPBX one."""
    root = tmp_path / "recordings"
    root.mkdir()
    settings = replace(
        app_settings, pbx_db_via_ssh=False, pbx_db_host=app_settings.db_host,
        pbx_db_port=app_settings.db_port, pbx_db_name=app_settings.db_name,
        pbx_db_user=app_settings.db_user, pbx_db_password=app_settings.db_password,
        recording_source="local", pbx_recordings_root=str(root),
        local_recordings_root=str(root), data_dir=str(tmp_path / "data"),
    )
    with connect(app_settings, autocommit=True) as conn:
        conn.execute(SCHEMA)
        conn.execute("INSERT INTO v_call_center_queues VALUES (%s, 'Support')", (QUEUE,))
        conn.execute("INSERT INTO v_call_center_agents VALUES (%s, %s, 'Rahim')", (AGENT, DOMAIN))
        conn.execute("INSERT INTO v_extensions VALUES (%s, %s, '101', 'Desk 101')",
                     (EXTENSION, DOMAIN))
        yield settings, conn


def add_cdr(conn, **overrides):
    end = int(time.time()) - 60
    row = {
        "xml_cdr_uuid": uuid.uuid4(), "domain_uuid": DOMAIN, "extension_uuid": None,
        "direction": "inbound", "caller_id_name": "Caller", "caller_id_number": "01000000000",
        "destination_number": "100", "start_epoch": end - 60, "end_epoch": end, "billsec": 60,
        "record_path": "/var/lib/freeswitch/recordings/x", "record_name": f"{uuid.uuid4()}.wav",
        "record_length": 60, "cc_side": None, "cc_agent": None, "cc_queue": None,
        "call_center_queue_uuid": None, **overrides,
    }
    conn.execute(
        f"INSERT INTO v_xml_cdr ({', '.join(row)}) "
        f"VALUES ({', '.join(f'%({k})s' for k in row)})", row,
    )
    return row


def since(hours=1):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def fetch(settings, hours=1):
    with pbx.PbxClient(settings) as client:
        return client.fetch_calls(since(hours))


def test_agent_name_precedence_and_queue(fake_pbx):
    settings, conn = fake_pbx
    conn.execute("INSERT INTO v_call_center_agents VALUES (%s, %s, 'Other domain')",
                 (uuid.uuid4(), uuid.uuid4()))
    add_cdr(conn, record_name="a.wav", cc_agent=str(AGENT), extension_uuid=EXTENSION,
            call_center_queue_uuid=QUEUE)
    add_cdr(conn, record_name="b.wav", cc_agent="Rahim")
    add_cdr(conn, record_name="c.wav", extension_uuid=EXTENSION)
    add_cdr(conn, record_name="d.wav")
    rows = {r["record_name"]: r for r in fetch(settings)}
    assert (rows["a.wav"]["agent_name"], rows["a.wav"]["queue_name"]) == ("Rahim", "Support")
    assert rows["a.wav"]["extension"] == "101"
    assert rows["b.wav"]["agent_name"] == "Rahim"
    assert rows["c.wav"]["agent_name"] == "Desk 101"
    assert rows["d.wav"]["agent_name"] is None
    assert isinstance(rows["d.wav"]["duration_seconds"], int)
    assert rows["d.wav"]["ended_at"].tzinfo


def test_duplicate_agent_names_do_not_duplicate_rows(fake_pbx):
    settings, conn = fake_pbx
    conn.execute("INSERT INTO v_call_center_agents VALUES (%s, %s, 'Rahim')",
                 (uuid.uuid4(), DOMAIN))
    add_cdr(conn, cc_agent="Rahim")
    assert len(fetch(settings)) == 1


def test_filters(fake_pbx):
    settings, conn = fake_pbx
    add_cdr(conn, record_name="ok.wav", record_length=0, billsec=20)
    add_cdr(conn, record_name="short.wav", record_length=10, billsec=100)
    add_cdr(conn, record_name="local.wav", direction="local")
    add_cdr(conn, record_name=None)
    add_cdr(conn, record_path="", record_name="nopath.wav")
    add_cdr(conn, record_name="old.wav", end_epoch=int(time.time()) - 7200)
    assert [r["record_name"] for r in fetch(settings)] == ["ok.wav"]


def test_agent_leg_is_returned_after_its_main_row(fake_pbx):
    settings, conn = fake_pbx
    end = int(time.time()) - 60
    add_cdr(conn, record_name="q.wav", direction="local", cc_side="agent", cc_agent=str(AGENT),
            end_epoch=end - 5, record_length=5)
    add_cdr(conn, record_name="q.wav", cc_side="member", end_epoch=end)
    add_cdr(conn, record_name="lonely.wav", direction="local", cc_side="agent")
    rows = fetch(settings)
    assert [(r["direction"], r["agent_name"]) for r in rows] == [
        ("inbound", None), ("local", "Rahim")]


def test_pbx_session_is_read_only(fake_pbx):
    settings, _ = fake_pbx
    with pbx.PbxClient(settings) as client:
        with pytest.raises(pbx.PbxError, match="read-only"):
            with client._db() as conn:
                conn.execute("DELETE FROM v_xml_cdr")


def test_missing_columns_are_named(fake_pbx):
    settings, conn = fake_pbx
    with pbx.PbxClient(settings) as client:
        assert client.missing_columns() == []
        conn.execute("ALTER TABLE v_xml_cdr DROP COLUMN record_length")
        assert client.missing_columns() == ["v_xml_cdr.record_length"]


def test_refused_forwarding_is_named(fake_pbx, sshd):
    settings, _ = fake_pbx
    settings = ssh_settings(settings, sshd, pbx_db_port=_free_port())
    with pytest.raises(pbx.PbxError, match="SSH forwarding failed"):
        fetch(settings)


def test_wrong_db_password_is_reported(fake_pbx):
    settings, _ = fake_pbx
    with pytest.raises(pbx.PbxError, match="password authentication failed"):
        fetch(replace(settings, pbx_db_password="nope"))


def test_local_fetch_and_path_checks(fake_pbx, tmp_path):
    settings, _ = fake_pbx
    root = Path(settings.pbx_recordings_root)
    (root / "d").mkdir()
    (root / "d" / "a.wav").write_bytes(b"audio")
    (root / "empty.wav").touch()
    secret = tmp_path / "secret.wav"
    secret.write_bytes(b"secret")
    (root / "d" / "link.wav").symlink_to(secret)
    (tmp_path / "recordings-evil").mkdir()
    dest = tmp_path / "out" / "1.wav"
    with pbx.PbxClient(settings) as client:
        client.fetch_recording(str(root / "d"), "a.wav", dest)
        assert dest.read_bytes() == b"audio"
        bad = [
            (str(root / ".."), "secret.wav"),
            (f"{root}/d/../..", "secret.wav"),
            (f"{root}-evil", "a.wav"),
            (str(root), "../secret.wav"),
            (str(root), str(secret)),
            (str(root), ".."),
            (str(root / "d"), "link.wav"),
        ]
        for path, name in bad:
            with pytest.raises(pbx.PbxPathError):
                client.fetch_recording(path, name, dest)
        for name in ("missing.wav", "empty.wav"):
            with pytest.raises(pbx.RecordingNotFound):
                client.fetch_recording(str(root), name, dest)
    assert dest.read_bytes() == b"audio"
    assert os.listdir(dest.parent) == ["1.wav"]


# -- real sshd -----------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)


@pytest.fixture
def sshd(tmp_path):
    if not os.path.exists(SSHD) or not shutil.which("ssh-keygen"):
        pytest.skip("sshd is not installed")
    home = tmp_path / "ssh"
    home.mkdir()
    for name in ("host_key", "client_key", "other_key"):
        _keygen(home / name)
    shutil.copy(home / "client_key.pub", home / "authorized_keys")
    port = _free_port()
    config = home / "sshd_config"
    config.write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {home}/host_key\n"
        f"AuthorizedKeysFile {home}/authorized_keys\nPidFile {home}/sshd.pid\n"
        "StrictModes no\nUsePAM no\nPasswordAuthentication no\nPermitRootLogin yes\n"
        "AllowTcpForwarding yes\nSubsystem sftp internal-sftp\n"
    )
    if os.getuid() == 0:
        os.makedirs("/run/sshd", exist_ok=True)
    proc = subprocess.Popen([SSHD, "-D", "-e", "-f", str(config)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            if proc.poll() is not None:
                pytest.skip("sshd could not start")
            time.sleep(0.05)
    public = (home / "host_key.pub").read_text().split()[:2]
    (home / "known_hosts").write_text(f"[127.0.0.1]:{port} {' '.join(public)}\n")
    yield {"port": port, "home": home, "pid": proc.pid}
    proc.terminate()
    proc.wait(timeout=10)


def ssh_settings(settings, sshd, **overrides):
    values = {
        "pbx_ssh_host": "127.0.0.1", "pbx_ssh_port": sshd["port"],
        "pbx_ssh_user": getpass.getuser(),
        "pbx_ssh_key_file": str(sshd["home"] / "client_key"),
        "pbx_ssh_known_hosts": str(sshd["home"] / "known_hosts"),
        "pbx_db_via_ssh": True, "recording_source": "sftp", **overrides,
    }
    return replace(settings, **values)


def descendants(pid):
    children = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                stat = Path("/proc", entry, "stat").read_text()
            except OSError:
                continue
            children.setdefault(int(stat.rsplit(")", 1)[1].split()[1]), []).append(int(entry))
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def test_tunnel_and_sftp(fake_pbx, sshd, tmp_path):
    settings, conn = fake_pbx
    settings = ssh_settings(settings, sshd)
    root = Path(settings.pbx_recordings_root)
    (root / "a.wav").write_bytes(b"audio" * 100_000)
    secret = tmp_path / "secret.wav"
    secret.write_bytes(b"secret")
    (root / "link.wav").symlink_to(secret)
    (root / "outdir").symlink_to(tmp_path)
    add_cdr(conn, record_path=str(root), record_name="a.wav")
    dest = tmp_path / "out" / "1.wav"
    with pbx.PbxClient(settings) as client:
        assert [r["record_name"] for r in client.fetch_calls(since())] == ["a.wav"]
        assert client.missing_columns() == []
        client.fetch_recording(str(root), "a.wav", dest)
        assert dest.read_bytes() == (root / "a.wav").read_bytes()
        for path, name in ((str(root), "link.wav"), (str(root / "outdir"), "secret.wav"),
                           (f"{root}/..", "secret.wav")):
            with pytest.raises(pbx.PbxPathError):
                client.fetch_recording(path, name, dest)
        with pytest.raises(pbx.RecordingNotFound):
            client.fetch_recording(str(root), "missing.wav", dest)
    assert os.listdir(dest.parent) == ["1.wav"]


def test_reconnects_after_dropped_ssh(fake_pbx, sshd):
    settings, _ = fake_pbx
    with pbx.PbxClient(ssh_settings(settings, sshd)) as client:
        client.fetch_calls(since())
        first = client.connect_ssh()
        for pid in descendants(sshd["pid"]):
            os.kill(pid, signal.SIGKILL)
        first.join(timeout=10)
        assert not first.is_active()
        assert client.fetch_calls(since()) == []
        assert client.connect_ssh() is not first


@pytest.mark.parametrize("known", ["", "other"])
def test_unknown_or_changed_host_key_is_refused(fake_pbx, sshd, known):
    settings, _ = fake_pbx
    path = sshd["home"] / "bad_known_hosts"
    if known:
        public = (sshd["home"] / "other_key.pub").read_text().split()[:2]
        known = f"[127.0.0.1]:{sshd['port']} {' '.join(public)}\n"
    path.write_text(known)
    settings = ssh_settings(settings, sshd, pbx_ssh_known_hosts=str(path))
    with pytest.raises(pbx.PbxError, match="known_hosts"):
        fetch(settings)
    assert path.read_text() == known  # never auto-added


def test_wrong_ssh_key_and_unreachable_host(fake_pbx, sshd):
    settings, _ = fake_pbx
    wrong = ssh_settings(settings, sshd, pbx_ssh_key_file=str(sshd["home"] / "other_key"))
    with pytest.raises(pbx.PbxError, match="SSH login refused"):
        fetch(wrong)
    with pytest.raises(pbx.PbxError, match="SSH connection failed"):
        fetch(ssh_settings(settings, sshd, pbx_ssh_port=_free_port()))
