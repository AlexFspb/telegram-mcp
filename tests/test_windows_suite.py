import json
import sqlite3

import pytest

from windows_app import suite


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"connected": True, "logged_in": True, "watchdog": {}}, "connected"),
        ({"connected": False, "logged_in": True, "watchdog": {}}, "reconnecting"),
        ({"connected": False, "logged_in": False, "watchdog": {}}, "pairing_required"),
        ({"connected": True, "logged_in": True}, "unavailable"),
        (None, "unavailable"),
    ],
)
def test_suite_status(monkeypatch, payload, expected):
    monkeypatch.setattr(suite, "request", lambda _: json.dumps(payload).encode())
    assert suite.status() == expected


def test_sqlite_migration_keeps_wal_data(tmp_path):
    source = tmp_path / "original"
    source.mkdir()
    session = sqlite3.connect(source / "whatsapp.db")
    try:
        session.execute("PRAGMA journal_mode = WAL")
        session.execute("CREATE TABLE fixture (id INTEGER)")
        session.execute("INSERT INTO fixture VALUES (80)")
        session.commit()
        destination = tmp_path / "new"
        suite.copy_store(source, destination)
        with sqlite3.connect(destination / "whatsapp.db") as copied:
            assert copied.execute("SELECT id FROM fixture").fetchall() == [(80,)]
    finally:
        session.close()
