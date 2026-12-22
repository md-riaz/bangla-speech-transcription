import threading

import pytest

pytest.importorskip("psycopg")

from callmonitor.db import connect, migrate  # noqa: E402
from callmonitor.settings import SettingsError, load_settings  # noqa: E402


def test_missing_settings_are_named():
    with pytest.raises(SettingsError, match="POSTGRES_PASSWORD.*GOOGLE_API_KEY.*PBX_SSH_HOST"):
        load_settings("worker", {})


@pytest.mark.parametrize("key", ["", "changeme", "short"])
def test_web_refuses_weak_secret_key(key):
    with pytest.raises(SettingsError, match="SECRET_KEY"):
        load_settings("web", {"POSTGRES_PASSWORD": "p", "SECRET_KEY": key})


def test_repr_hides_secrets():
    s = load_settings("check", {"SMTP_PASSWORD": "hunter2", "GOOGLE_API_KEY": "gkey"})
    assert "hunter2" not in repr(s) and "gkey" not in repr(s)


def test_concurrent_migrations_apply_once(app_settings):
    applied, errors = [], []

    def run():
        try:
            with connect(app_settings) as conn:
                applied.extend(migrate(conn))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert applied == ["001_initial.sql"]
