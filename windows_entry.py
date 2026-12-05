"""Single EXE entry: setup GUI, shared daemon, or MCP transport bridge."""

import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import shutil
import sys
from tempfile import TemporaryDirectory

from windows_app import VERSION, settings, service, suite, windows_stdio


def upgrade_current(selected=None, autostart=None):
    settings.prepare()
    saved = settings.options()
    selected = (
        selected if selected is not None else saved.get("clients", list(settings.client_paths()))
    )
    autostart = autostart if autostart is not None else saved.get("autostart", True)
    target = settings.executable()
    legacy = suite.legacy_path()
    settings.preflight_whatsapp_clients(selected, legacy)
    was_enabled = settings.env_path().is_file() and not (settings.state() / "stopped").exists()
    with (
        service.local_lock("bootstrap.lock", timeout=180),
        TemporaryDirectory(prefix="suite-upgrade-", dir=settings.state()) as checkpoint,
    ):
        if (
            suite.running_external_installer()
            and target.is_file()
            and not suite.installer_needs_update()
            and not suite.installer_can_repair()
        ):
            raise RuntimeError("На компьютере уже установлена более новая версия.")
        previous = Path(checkpoint) / "TelegramMCP.exe"
        registered = (settings.state() / "task-registered").is_file()
        suite.stop_tray()
        if settings.env_path().is_file():
            service.stop_service()
        if target.is_file():
            shutil.copy2(target, previous)
        try:
            settings.install_binary()
            with suite.prepare_install(legacy=legacy):
                settings.register_task(autostart)
                settings.configure_clients(selected, legacy=legacy)
        except Exception:
            if previous.is_file():
                rollback = target.with_suffix(".rollback.exe")
                shutil.copy2(previous, rollback)
                settings.replace_binary(rollback, target)
            elif target.is_file():
                target.unlink()
            if registered:
                settings.register_task(saved.get("autostart", True))
            elif (settings.state() / "task-registered").is_file():
                removed = settings.run_hidden(
                    ["schtasks", "/Delete", "/TN", settings.TASK_NAME, "/F"]
                )
                if removed.returncode:
                    raise RuntimeError(
                        "Установка не завершена. Windows не удалила задачу автозапуска при откате."
                    )
                (settings.state() / "task-registered").unlink(missing_ok=True)
            if was_enabled:
                (settings.state() / "stopped").unlink(missing_ok=True)
                settings.run_hidden(["schtasks", "/Run", "/TN", settings.TASK_NAME])
            raise
        if settings.env_path().is_file():
            (settings.state() / "stopped").unlink(missing_ok=True)
    suite.start_tray()
    result = {"version": VERSION, "installed": True}
    result.update(suite.check_startup(settings.env_path().is_file()))
    print(json.dumps(result))
    return result


def migrate_legacy(folder: Path):
    from dotenv import dotenv_values

    old = dotenv_values(folder / "state" / ".env")
    source = Path(old["TELEGRAM_SESSION_NAME"] + ".session")
    if not source.is_absolute():
        source = (folder / source).resolve()
    service.stop_service()
    settings.install_binary()
    destination = settings.state() / "telegram.session"
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
        if destination.exists():
            with sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True) as existing:
                identity = original.execute("SELECT dc_id, auth_key FROM sessions").fetchone()
                saved_identity = existing.execute(
                    "SELECT dc_id, auth_key FROM sessions"
                ).fetchone()
            if not identity or not identity[1] or identity != saved_identity:
                raise RuntimeError("Новая установка содержит другой сеанс. Перенос не выполнен.")
        else:
            with sqlite3.connect(destination) as target:
                original.backup(target)
    settings.save_credentials(old["TELEGRAM_API_ID"], old["TELEGRAM_API_HASH"])
    aliases = folder / "state" / "aliases.json"
    if aliases.exists() and not (settings.state() / "aliases.json").exists():
        shutil.copy2(aliases, settings.state() / "aliases.json")
    for source_folder, target_folder in (
        (folder / "state" / "transcripts", settings.state() / "transcripts"),
        (folder / "files", settings.root() / "files"),
    ):
        if source_folder.exists():
            for item in source_folder.rglob("*"):
                target = target_folder / item.relative_to(source_folder)
                if item.is_file() and not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
    settings.save({"TELEGRAM_EXPECTED_USERNAME": old.get("TELEGRAM_EXPECTED_USERNAME", "")})
    settings.register_task(True)
    settings.configure_clients(["codex", "claude-desktop", "claude-code"])
    print(json.dumps(service.ensure_service(explicit=True)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--stdio", action="store_true")
    parser.add_argument("--whatsapp-stdio", action="store_true")
    parser.add_argument("--suite-tray", action="store_true")
    parser.add_argument("--show-help", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--start", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--upgrade", action="store_true")
    parser.add_argument("--migrate-legacy", type=Path)
    args = parser.parse_args()
    if args.self_check:
        import tkinter
        from importlib import metadata
        from telegram_mcp.install_guard import assert_safe_distribution
        from windows_app import help_text

        assert_safe_distribution()
        interpreter = tkinter.Tcl()  # Tcl only: no window or screen access.
        library = Path(interpreter.eval("info library"))
        bundled = not getattr(sys, "frozen", False) or library.is_relative_to(Path(sys._MEIPASS))
        assert bundled, "Tcl data was not bundled"
        provenance = json.loads(metadata.distribution("telegram-mcp").read_text("direct_url.json"))
        print(
            json.dumps(
                {
                    "tcl": interpreter.eval("info patchlevel"),
                    "tcl_bundled": bundled,
                    "source": provenance["url"],
                    "console_attached": windows_stdio.console_attached(),
                    "whatsapp_bridge_bundled": (
                        suite.runtime_root() / "whatsapp-bin" / "whatsapp-bridge.exe"
                    ).is_file(),
                    "help_sections": [title for title, _ in help_text.SECTIONS],
                    "pe_subsystem": (
                        windows_stdio.pe_subsystem(Path(sys.executable))
                        if getattr(sys, "frozen", False)
                        else None
                    ),
                }
            )
        )
    elif args.upgrade:
        upgrade_current()
    elif args.serve:
        service.serve()
    elif args.suite_tray:
        suite.tray()
    elif args.whatsapp_stdio:
        suite.whatsapp_stdio()
    elif args.stdio:
        asyncio.run(service.bridge())
    elif args.status:
        print(json.dumps(service.status() or {"running": False}))
    elif args.start:
        print(json.dumps(service.ensure_service(explicit=True)))
    elif args.stop:
        service.stop_service()
        print(json.dumps({"stopped": True}))
    elif args.migrate_legacy:
        migrate_legacy(args.migrate_legacy)
    elif not args.show_help and suite.running_external_installer():
        from windows_app.installer import main as installer_main

        installer_main(upgrade_current)
    else:
        from windows_app.gui import main as gui_main

        gui_main("help" if args.show_help else "settings")


if __name__ == "__main__":
    try:
        windows_stdio.configure_standard_streams(
            require_protocol=any(arg in sys.argv for arg in ("--stdio", "--whatsapp-stdio"))
        )
        main()
    except Exception as error:
        print(f"Telegram MCP: {type(error).__name__}: {error}", file=sys.stderr)
        if len(sys.argv) == 1:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None,
                "Не удалось открыть настройки. Проверьте файлы приложения.",
                "Telegram WhatsApp MCP",
                0x10,
            )
        raise SystemExit(1)
