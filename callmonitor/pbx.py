"""Read-only access to FusionPBX: SSH tunnel, CDR query and recording fetch."""

from __future__ import annotations

import errno
import logging
import os
import posixpath
import select
import shutil
import socket
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

import paramiko
import psycopg
from psycopg.rows import dict_row

from .settings import Settings

log = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 15
_IO_TIMEOUT = 60
_DB_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=60000"

REQUIRED_COLUMNS = {
    "v_xml_cdr": (
        "xml_cdr_uuid", "domain_uuid", "extension_uuid", "direction", "caller_id_name",
        "caller_id_number", "destination_number", "start_epoch", "end_epoch", "billsec",
        "record_path", "record_name", "record_length", "cc_side", "cc_agent", "cc_queue",
        "call_center_queue_uuid",
    ),
    "v_call_center_agents": ("call_center_agent_uuid", "domain_uuid", "agent_name"),
    "v_call_center_queues": ("call_center_queue_uuid", "queue_name"),
    "v_extensions": ("extension_uuid", "domain_uuid", "extension", "effective_caller_id_name"),
}

_LENGTH = "COALESCE(NULLIF(record_length, 0), billsec, 0)"

# Queue agent legs are returned too when the recording's main row qualifies, even if
# the leg itself does not: they can carry the agent. They sort after the main rows.
_CALLS_SQL = f"""
WITH wanted AS (
    SELECT xml_cdr_uuid, record_path, record_name FROM v_xml_cdr
    WHERE end_epoch >= %(since)s AND record_path <> '' AND record_name <> ''
      AND direction = ANY(%(directions)s) AND {_LENGTH} >= %(min_seconds)s
), picked AS (
    SELECT xml_cdr_uuid, false AS extra FROM wanted
    UNION ALL
    SELECT x.xml_cdr_uuid, true FROM v_xml_cdr x
    WHERE x.end_epoch >= %(since)s AND x.cc_side = 'agent'
      AND (x.record_path, x.record_name) IN (SELECT record_path, record_name FROM wanted)
      AND x.xml_cdr_uuid NOT IN (SELECT xml_cdr_uuid FROM wanted)
)
SELECT c.xml_cdr_uuid, c.domain_uuid, c.direction,
       NULLIF(c.caller_id_name, '') AS caller_name,
       NULLIF(c.caller_id_number, '') AS caller_number,
       NULLIF(c.destination_number, '') AS destination_number,
       COALESCE(NULLIF(a.agent_name, ''), NULLIF(e.effective_caller_id_name, ''),
                NULLIF(e.extension, '')) AS agent_name,
       NULLIF(e.extension, '') AS extension,
       NULLIF(q.queue_name, '') AS queue_name,
       to_timestamp(COALESCE(c.start_epoch, c.end_epoch)) AS started_at,
       to_timestamp(c.end_epoch) AS ended_at,
       COALESCE(NULLIF(c.record_length, 0), c.billsec, 0)::int AS duration_seconds,
       c.record_path, c.record_name
FROM picked p
JOIN v_xml_cdr c ON c.xml_cdr_uuid = p.xml_cdr_uuid
LEFT JOIN LATERAL (
    SELECT agent_name FROM v_call_center_agents a
    WHERE c.cc_agent <> '' AND a.domain_uuid = c.domain_uuid
      AND (a.call_center_agent_uuid::text = c.cc_agent OR a.agent_name = c.cc_agent)
    ORDER BY (a.call_center_agent_uuid::text = c.cc_agent) DESC, a.call_center_agent_uuid
    LIMIT 1
) a ON true
LEFT JOIN v_extensions e
       ON e.extension_uuid = c.extension_uuid AND e.domain_uuid = c.domain_uuid
LEFT JOIN v_call_center_queues q
       ON q.call_center_queue_uuid = c.call_center_queue_uuid
ORDER BY p.extra, c.end_epoch, c.xml_cdr_uuid
"""


class PbxError(Exception):
    """The PBX could not be reached or read. Messages never contain secrets."""


class PbxPathError(PbxError):
    """A recording path points outside the recordings root."""


class RecordingNotFound(PbxError):
    """The recording is missing or still empty."""


class PbxClient:
    """One SSH login shared by the database tunnel and SFTP. Reconnects when it drops."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._ssh: Optional[paramiko.SSHClient] = None
        self._sftp: Optional[paramiko.SFTPClient] = None
        self._forwarder: Optional[_Forwarder] = None

    def __enter__(self) -> "PbxClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._forwarder:
            self._forwarder.close()
        for closable in (self._sftp, self._ssh):
            if closable:
                try:
                    closable.close()
                except Exception:  # noqa: BLE001 - the connection may already be broken
                    pass
        self._ssh = self._sftp = self._forwarder = None

    # -- SSH ---------------------------------------------------------------

    def connect_ssh(self) -> paramiko.Transport:
        """Return a live transport, logging in again if the old one is dead."""
        if self._ssh:
            transport = self._ssh.get_transport()
            if transport and transport.is_active():
                return transport
            self.close()
        s = self.settings
        client = paramiko.SSHClient()
        try:
            client.load_host_keys(s.pbx_ssh_known_hosts)
        except OSError as e:
            raise PbxError(f"Cannot read PBX_SSH_KNOWN_HOSTS: {e.strerror}") from None
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            client.connect(
                s.pbx_ssh_host, port=s.pbx_ssh_port, username=s.pbx_ssh_user,
                key_filename=s.pbx_ssh_key_file, allow_agent=False, look_for_keys=False,
                timeout=_CONNECT_TIMEOUT, banner_timeout=_CONNECT_TIMEOUT,
                auth_timeout=_CONNECT_TIMEOUT,
            )
        except paramiko.BadHostKeyException:
            client.close()
            raise PbxError("SSH host key does not match known_hosts") from None
        except paramiko.AuthenticationException:
            client.close()
            raise PbxError("SSH login refused: check PBX_SSH_USER and the SSH key") from None
        except (paramiko.SSHException, OSError, ValueError) as e:
            client.close()
            raise PbxError(f"SSH connection failed: {e}") from None
        transport = client.get_transport()
        transport.set_keepalive(30)
        _set_tcp_timeouts(transport.sock)
        self._ssh = client
        return transport

    def _sftp_client(self) -> paramiko.SFTPClient:
        self.connect_ssh()
        if self._sftp is None:
            sftp = self._ssh.open_sftp()
            sftp.get_channel().settimeout(_IO_TIMEOUT)
            self._sftp = sftp
        return self._sftp

    # -- Database ----------------------------------------------------------

    @contextmanager
    def _db(self):
        s = self.settings
        host, port = s.pbx_db_host, s.pbx_db_port
        if s.pbx_db_via_ssh:
            transport = self.connect_ssh()
            if self._forwarder is None:
                self._forwarder = _Forwarder(transport, s.pbx_db_host, s.pbx_db_port)
            self._forwarder.error = None
            host, port = "127.0.0.1", self._forwarder.port
        try:
            with psycopg.connect(
                host=host, port=port, dbname=s.pbx_db_name, user=s.pbx_db_user,
                password=s.pbx_db_password, connect_timeout=_CONNECT_TIMEOUT,
                options=_DB_OPTIONS, autocommit=True, row_factory=dict_row,
            ) as conn:
                yield conn
        except psycopg.Error as e:
            reason = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            if self._forwarder and self._forwarder.error:
                reason = f"SSH forwarding failed: {self._forwarder.error}"
            raise PbxError(f"PBX database error: {reason}") from None

    def fetch_calls(self, since: datetime) -> list[dict]:
        """CDR rows with a recording that ended at or after `since`."""
        s = self.settings
        params = {
            "since": int(since.timestamp()),
            "directions": list(s.call_directions),
            "min_seconds": s.min_call_seconds,
        }
        with self._db() as conn:
            return conn.execute(_CALLS_SQL, params).fetchall()

    def missing_columns(self) -> list[str]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_name = ANY(%s) AND table_schema = ANY(current_schemas(false))",
                (list(REQUIRED_COLUMNS),),
            ).fetchall()
        found = {(r["table_name"], r["column_name"]) for r in rows}
        return [f"{t}.{c}" for t, cols in REQUIRED_COLUMNS.items() for c in cols
                if (t, c) not in found]

    # -- Recordings --------------------------------------------------------

    def fetch_recording(self, record_path: str, record_name: str, dest: Path) -> None:
        """Copy one recording to `dest`, refusing anything outside the recordings root."""
        root, full = self._checked_path(record_path, record_name)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=dest.parent)
        os.close(fd)
        try:
            if self.settings.recording_source == "local":
                self._copy_local(root, full, tmp)
            else:
                self._download(root, full, tmp)
            if os.path.getsize(tmp) == 0:
                raise RecordingNotFound("Recording is empty")
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _checked_path(self, record_path: str, record_name: str) -> tuple[str, str]:
        root = posixpath.normpath(self.settings.pbx_recordings_root)
        if ("/" in record_name or "\0" in record_name + record_path
                or record_name in ("", ".", "..")):
            raise PbxPathError("Recording name is not a plain file name")
        full = posixpath.normpath(posixpath.join(record_path, record_name))
        _require_inside(full, root)
        return root, full

    def _copy_local(self, root: str, full: str, tmp: str) -> None:
        local_root = os.path.realpath(self.settings.local_recordings_root)
        real = os.path.realpath(os.path.join(local_root, posixpath.relpath(full, root)))
        _require_inside(real, local_root)
        try:
            shutil.copyfile(real, tmp)
        except FileNotFoundError:
            raise RecordingNotFound("Recording not found") from None
        except OSError as e:
            raise PbxError(f"Cannot read recording: {e.strerror}") from None

    def _download(self, root: str, full: str, tmp: str) -> None:
        try:
            sftp = self._sftp_client()
            real_root = sftp.normalize(root)
            real = sftp.normalize(full)  # resolves symlinks on the server
            _require_inside(real, real_root)
            sftp.get(real, tmp)
        except PbxError:
            raise
        except (OSError, EOFError, paramiko.SSHException) as e:
            code = getattr(e, "errno", None)
            if code == errno.ENOENT:
                raise RecordingNotFound("Recording not found") from None
            if code == errno.EACCES:
                raise PbxError("Permission denied reading the recording") from None
            self.close()
            raise PbxError(f"SFTP transfer failed: {type(e).__name__}") from None


def _require_inside(path: str, root: str) -> None:
    if not path.startswith(root.rstrip("/") + "/"):
        raise PbxPathError("Recording path is outside the recordings root")


def _set_tcp_timeouts(sock) -> None:
    """Make a silently dead link fail within about two minutes (Linux options)."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4),
                            ("TCP_USER_TIMEOUT", 90_000)):
            if hasattr(socket, name):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
    except (OSError, AttributeError):
        pass


class _Forwarder:
    """Listen on 127.0.0.1 and forward each connection through a direct-tcpip channel."""

    def __init__(self, transport: paramiko.Transport, host: str, port: int):
        self._transport = transport
        self._target = (host, port)
        self._closed = threading.Event()
        self._threads: list[threading.Thread] = []
        self.error: Optional[str] = None
        self._server = socket.socket()
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(8)
        self._server.settimeout(0.2)
        self.port = self._server.getsockname()[1]
        self._start(self._accept)

    def _start(self, target, *args) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        thread = threading.Thread(target=target, args=args, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                sock, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            sock.settimeout(_IO_TIMEOUT)
            self._start(self._pump, sock)

    def _pump(self, sock: socket.socket) -> None:
        channel = None
        try:
            try:
                channel = self._transport.open_channel(
                    "direct-tcpip", self._target, sock.getpeername(), timeout=_CONNECT_TIMEOUT
                )
            except Exception as e:  # noqa: BLE001 - reported through the database error
                self.error = str(e) or type(e).__name__
                return
            channel.settimeout(_IO_TIMEOUT)
            pairs = {sock: channel, channel: sock}
            while not self._closed.is_set():
                ready, _, _ = select.select(list(pairs), [], [], 0.2)
                for source in ready:
                    data = source.recv(32768)
                    if not data:
                        return
                    pairs[source].sendall(data)
        except (OSError, EOFError, paramiko.SSHException):
            pass  # either side went away; the database client sees the closed socket
        finally:
            if channel:
                channel.close()
            sock.close()

    def close(self) -> None:
        self._closed.set()
        for thread in list(self._threads):
            thread.join(timeout=5)
        self._server.close()
