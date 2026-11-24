import json
import sqlite3
from pathlib import Path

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
    monkeypatch.setattr(
        settings, "prepare", lambda: settings.state().mkdir(parents=True, exist_ok=True)
    )
    (suite.data_root() / "store").mkdir(parents=True)

    with pytest.raises(ValueError, match="fixture update"):
        with suite.prepare_install():
            assert suite.enabled()
            assert (suite.data_root() / "store/messages.db").is_file()
            raise ValueError("fixture update")

    assert not suite.enabled()
    assert (source / "messages.db").is_file()
    assert list(suite.data_root().glob("migration-backup-*/messages.db"))


@pytest.mark.parametrize("store_package", [False, True])
def test_find_legacy_install_and_recognize_its_codex_entry(tmp_path, monkeypatch, store_package):
    local = tmp_path / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    alias = local / "WhatsAppMCP"
    legacy = (
        local / "Packages/OpenAI.Codex_test/LocalCache/Local/WhatsAppMCP"
        if store_package
        else alias
    )
    script = Path("whatsapp-mcp-server/main.py")
    interpreter = Path("whatsapp-mcp-server/.venv/Scripts/python.exe")
    for relative in (
        script,
        interpreter,
        Path("whatsapp-bridge-background.py"),
        Path("whatsapp-bridge/whatsapp-bridge.exe"),
        Path("whatsapp-bridge/store/whatsapp.db"),
    ):
        target = legacy / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()

    assert suite.legacy_path() == legacy
    entry = {"command": str(alias / interpreter), "args": [str(alias / script)]}
    assert suite.owns_legacy_registration(entry, legacy)
    assert not suite.owns_legacy_registration({**entry, "command": "unrelated.exe"}, legacy)
    if store_package:
        assert not alias.exists()
        assert suite._legacy_file_matches(
            str(alias / "whatsapp-bridge-background.py"), legacy, "whatsapp-bridge-background.py"
        )


def test_frozen_external_installer_runs_only_for_a_new_version(tmp_path, monkeypatch):
    monkeypatch.setenv("ALEX_TELEGRAM_MCP_HOME", str(tmp_path / "suite"))
    monkeypatch.setattr(suite.sys, "frozen", True, raising=False)
    monkeypatch.setattr(suite.sys, "executable", str(tmp_path / "Setup.exe"))
    assert suite.installer_needs_update()
    settings.atomic_write(suite.marker(), suite.VERSION)
    settings.executable().touch()
    assert not suite.installer_needs_update()
    settings.atomic_write(suite.marker(), "1.1.0")
    assert suite.installer_needs_update()
    monkeypatch.setattr(suite.sys, "executable", str(settings.executable()))
    assert not suite.installer_needs_update()


def test_whatsapp_only_setup_writes_both_empty_claude_configs(tmp_path, monkeypatch):
    monkeypatch.setenv("ALEX_TELEGRAM_MCP_HOME", str(tmp_path / "suite"))
    settings.atomic_write(suite.marker(), "1.1.0")
    paths = {name: tmp_path / (name + ".json") for name in ("claude-desktop", "claude-code")}
    settings.configure_clients(list(paths), paths)
    for path in paths.values():
        servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
        assert set(servers) == {"whatsapp"}
        assert servers["whatsapp"]["args"][-1] == "--whatsapp-stdio"
