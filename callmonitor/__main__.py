"""python -m callmonitor web|worker|scheduler|migrate|check|create-user"""

from __future__ import annotations

import argparse
import getpass
import logging
import signal
import sys
import threading

from .settings import SettingsError, load_settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="callmonitor")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("web", "worker", "scheduler", "migrate"):
        commands.add_parser(name)
    check = commands.add_parser("check", help="test every dependency")
    check.add_argument("--send-test-email", action="store_true")
    user = commands.add_parser("create-user", help="create or update a login")
    user.add_argument("email")
    user.add_argument("--role", choices=("admin", "viewer"), default="viewer")
    return parser


def _stop_on_signal() -> threading.Event:
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    return stop


def _read_password() -> str:
    if sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if getpass.getpass("Repeat password: ") != password:
            raise SystemExit("Passwords do not match")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        raise SystemExit("Password must not be empty")
    return password


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("paramiko", "httpx", "httpx2", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        settings = load_settings(args.command)
    except SettingsError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 1

    if args.command == "web":
        import uvicorn

        from .web import create_app

        uvicorn.run(create_app(settings), host="0.0.0.0", port=8080)
    elif args.command == "worker":
        from .jobs import run_worker

        run_worker(settings, _stop_on_signal())
    elif args.command == "scheduler":
        from .scheduler import run_scheduler

        run_scheduler(settings, _stop_on_signal())
    elif args.command == "migrate":
        from .db import connect, migrate

        with connect(settings) as conn:
            applied = migrate(conn)
        print(f"Applied {len(applied)} migration(s)")
    elif args.command == "check":
        from .checks import run_checks

        return run_checks(settings, send_test_email=args.send_test_email)
    else:
        from . import auth
        from .db import connect

        password = _read_password()
        with connect(settings, autocommit=True) as conn:
            auth.create_user(conn, args.email, password, args.role)
        print(f"Saved {args.role} {args.email}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
