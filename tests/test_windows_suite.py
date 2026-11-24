import json
import sqlite3

import pytest

from windows_app import settings, suite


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


def test_install_rolls_back_a_failed_migration(tmp_path, monkeypatch):
    root, legacy = tmp_path / "suite", tmp_path / "legacy"
    source = legacy / "whatsapp-bridge" / "store"
    source.mkdir(parents=True)
    launcher = legacy / "whatsapp-bridge-background.py"
    launcher.touch()
    with sqlite3.connect(source / "messages.db") as old:
        old.execute("CREATE TABLE fixture (id INT)")
        old.execute("INSERT INTO fixture VALUES (33)")
    old.close()
    monkeypatch.setenv("ALEX_TELEGRAM_MCP_HOME", str(root))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setattr(suite, "legacy_path", lambda: legacy)
    monkeypatch.setattr(suite, "_legacy_processes", lambda _: [])
    monkeypatch.setattr(settings, "prepare", lambda: settings.state().mkdir(parents=True))

    with pytest.raises(ValueError, match="fixture update"):
        with suite.prepare_install():
            assert suite.enabled()
            assert (suite.data_root() / "store/messages.db").is_file()
            raise ValueError("fixture update")

    assert not suite.enabled()
    assert (source / "messages.db").is_file()
    assert list(suite.data_root().glob("migration-backup-*/messages.db"))


def test_whatsapp_only_setup_writes_both_empty_claude_configs(tmp_path, monkeypatch):
    monkeypatch.setenv("ALEX_TELEGRAM_MCP_HOME", str(tmp_path / "suite"))
    settings.atomic_write(suite.marker(), "1.1.0")
    paths = {name: tmp_path / (name + ".json") for name in ("claude-desktop", "claude-code")}
    settings.configure_clients(list(paths), paths)
    for path in paths.values():
        servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
        assert set(servers) == {"whatsapp"}
        assert servers["whatsapp"]["args"][-1] == "--whatsapp-stdio"
