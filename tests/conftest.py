"""Shared fixtures. Database tests need a Postgres superuser given by TEST_DB_HOST,
TEST_DB_PORT, TEST_DB_USER and TEST_DB_PASSWORD; without TEST_DB_HOST they are skipped.
Each test gets its own database."""

import os
import uuid

import pytest


@pytest.fixture
def app_settings(tmp_path):
    """Settings pointing at a fresh, empty database."""
    psycopg = pytest.importorskip("psycopg")
    host = os.environ.get("TEST_DB_HOST")
    if not host:
        pytest.skip("TEST_DB_HOST is not set")
    from callmonitor.settings import load_settings

    admin = {
        "host": host, "port": int(os.environ.get("TEST_DB_PORT", "5432")),
        "user": os.environ.get("TEST_DB_USER", "postgres"),
        "password": os.environ.get("TEST_DB_PASSWORD", "postgres"),
    }
    name = f"cm_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(dbname="postgres", autocommit=True, **admin) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    yield load_settings("check", {
        "DB_HOST": admin["host"], "DB_PORT": str(admin["port"]), "DB_NAME": name,
        "DB_USER": admin["user"], "POSTGRES_PASSWORD": admin["password"],
        "SECRET_KEY": "test-secret-key-" + "x" * 32, "DATA_DIR": str(tmp_path),
        "GOOGLE_API_KEY": "test-key", "SMTP_HOST": "127.0.0.1",
        "SMTP_FROM": "monitor@example.test",
        "REPORT_RECIPIENTS": "boss@example.test", "ALERT_RECIPIENTS": "qa@example.test",
    })
    with psycopg.connect(dbname="postgres", autocommit=True, **admin) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def db(app_settings):
    """Autocommit connection to a migrated database."""
    from callmonitor.db import connect, migrate

    with connect(app_settings, autocommit=True) as conn:
        migrate(conn)
        yield conn
