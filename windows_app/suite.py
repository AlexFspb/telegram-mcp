"""Windows tray, authenticated WhatsApp bridge and local migration."""

from contextlib import closing, contextmanager, suppress
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import runpy
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import psutil

from windows_app import VERSION, security, service, settings


def marker():
    return settings.state() / "suite-version"


def enabled():
    return marker().is_file()


def running_external_installer():
    return (
        getattr(sys, "frozen", False)
        and Path(sys.executable).resolve() != settings.executable().resolve()
    )


def installer_needs_update():
    if not running_external_installer():
        return False
    if not settings.executable().is_file():
        return True
    try:
        installed = tuple(map(int, marker().read_text(encoding="utf-8").strip().split(".")))
    except (FileNotFoundError, ValueError):
        return True
    return tuple(map(int, VERSION.split("."))) > installed


def installer_can_repair():
    return running_external_installer() and marker().is_file() and (
        marker().read_text(encoding="utf-8").strip() == VERSION
    )


def data_root():
    return settings.state() / "whatsapp"


def runtime_root():
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))


def endpoint():
    return json.loads((data_root() / "endpoint.json").read_text(encoding="utf-8"))


def allocate_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def port_available(port):
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def request(path, limit=16_384):
    config = endpoint()
    connection = http.client.HTTPSConnection(
        "127.0.0.1", config["port"], timeout=2, context=security.tls_context()
    )
    try:
        connection.request("GET", path, headers={"Authorization": "Bearer " + config["token"]})
        reply = connection.getresponse()
        return reply.read(limit) if reply.status == 200 else None
    finally:
        connection.close()


def status():
    try:
        payload = request("/api/status")
        state = json.loads(payload) if payload else {}
    except (OSError, ValueError, http.client.HTTPException):
        return "unavailable"
    if not isinstance(state, dict) or not isinstance(state.get("watchdog"), dict):
        return "unavailable"
    if state.get("logged_in") is False:
        return "pairing_required"
    return "connected" if state.get("connected") is True else "reconnecting"


def qr():
    try:
        data = request("/qr.png", 262_144)
        if data and data.startswith(b"\x89PNG\r\n\x1a\n"):
            return data
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return None


def legacy_alias():
    return Path(os.environ["LOCALAPPDATA"]) / "WhatsAppMCP"


def same_path(candidate, expected):
    try:
        return Path(candidate).samefile(expected)
    except (OSError, ValueError):
        return False


def _legacy_layout(root):
    return all(
        (root / name).is_file()
        for name in (
            "whatsapp-bridge-background.py",
            "whatsapp-bridge/whatsapp-bridge.exe",
            "whatsapp-bridge/store/whatsapp.db",
            "whatsapp-mcp-server/main.py",
        )
    )


def _codex_roots():
    return (legacy_alias().parent / "Packages").glob("OpenAI.Codex_*/LocalCache/Local")


def legacy_path():
    # Codex's MSIX package can write to its per-package AppData projection.
    # Prefer the physical path so a setup started from Explorer can use it too.
    roots = []
    for root in [*(path / "WhatsAppMCP" for path in _codex_roots()), legacy_alias()]:
        if _legacy_layout(root) and not any(same_path(root, old) for old in roots):
            roots.append(root)
    if len(roots) < 2:
        return roots[0] if roots else legacy_alias()

    images = [
        process.info["exe"] for process in psutil.process_iter(["exe"]) if process.info["exe"]
    ]
    active = [
        root
        for root in roots
        if any(same_path(image, root / "whatsapp-bridge/whatsapp-bridge.exe") for image in images)
    ]
    if len(active) == 1:
        return active[0]
    raise ValueError("Обнаружено несколько прежних установок WhatsApp. Перенос остановлен.")


def _legacy_file_matches(candidate, legacy, relative):
    if not isinstance(candidate, (str, Path)):
        return False
    candidate = Path(candidate)
    if not candidate.is_absolute():
        return False
    if same_path(candidate, legacy / relative):
        return True
    alias = legacy_alias() / relative
    # The nominal path stored by Codex may not resolve outside its package.
    # Only accept that alias for the identified package copy and only if it
    # doesn't point to a different native installation.
    codex_copy = any(legacy == root / "WhatsAppMCP" for root in _codex_roots())
    return codex_copy and not alias.exists() and candidate == alias


def owns_legacy_registration(entry, legacy=None):
    legacy = legacy if legacy is not None else legacy_path()
    invocation = entry.get("args")
    if not _legacy_layout(legacy) or not isinstance(invocation, list):
        return False
    command = entry.get("command")
    if len(invocation) == 1:
        return _legacy_file_matches(
            command, legacy, "whatsapp-mcp-server/.venv/Scripts/python.exe"
        ) and _legacy_file_matches(invocation[0], legacy, "whatsapp-mcp-server/main.py")
    return (
        isinstance(command, str)
        and Path(command).name.lower() in {"uv.exe", "uv"}
        and len(invocation) == 4
        and invocation[0] == "--directory"
        and invocation[2:] == ["run", "main.py"]
        and _legacy_file_matches(invocation[1], legacy, "whatsapp-mcp-server")
    )


def _legacy_processes(legacy):
    binary = legacy / "whatsapp-bridge" / "whatsapp-bridge.exe"
    parents, bridges = [], []
    owner = psutil.Process().username()
    for process in psutil.process_iter(["exe", "cmdline", "username"]):
        try:
            if process.info["username"] != owner:
                continue
            image = process.info["exe"] or ""
            arguments = process.info["cmdline"] or []
            if (
                Path(image).name.lower() == "pythonw.exe"
                and len(arguments) == 2
                and _legacy_file_matches(arguments[1], legacy, "whatsapp-bridge-background.py")
            ):
                parents.append(process)
            elif same_path(image, binary):
                bridges.append(process)
        except (psutil.Error, OSError):
            continue
    return parents + bridges


def _ours_shortcut(path, legacy):
    escaped = str(path).replace("'", "''")
    script = (
        "$shell = New-Object -ComObject WScript.Shell; "
        f"$shell.CreateShortcut('{escaped}').Arguments"
    )
    result = settings.run_hidden(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], check=True
    )
    return _legacy_file_matches(
        result.stdout.strip().strip('"'), legacy, "whatsapp-bridge-background.py"
    )


def _legacy_startup_shortcuts():
    name = Path("Microsoft/Windows/Start Menu/Programs/Startup/WhatsApp MCP.lnk")
    candidates = [
        *(root.parent / "Roaming" / name for root in _codex_roots()),
        Path(os.environ["APPDATA"]) / name,
    ]
    found = []
    for candidate in candidates:
        if candidate.is_file() and not any(same_path(candidate, old) for old in found):
            found.append(candidate)
    return found


def copy_store(source, destination):
    destination.mkdir(parents=True, exist_ok=False)
    db_names = {"whatsapp.db", "messages.db"}
    for name in db_names:
        original = source / name
        if not original.is_file():
            continue
        with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(destination / name)) as new:
                old.backup(new)
                if new.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("SQLite не удалось проверить копию истории WhatsApp.")
    for item in source.iterdir():
        if item.name in db_names or any(item.name.startswith(n + "-") for n in db_names):
            continue
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            continue
        if item.is_dir():
            shutil.copytree(item, destination / item.name, symlinks=True)
        elif item.is_file():
            shutil.copy2(item, destination / item.name)


def launch(args, **options):
    if "env" not in options:
        options["env"] = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    return subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=settings.CREATE_HIDDEN,
        close_fds=True,
        **options,
    )


@contextmanager
def prepare_install(migrate=True, *, legacy=None):
    """Stage WhatsApp data and restore the old launcher if setup fails."""
    settings.prepare()
    security.prepare_endpoint()
    legacy = legacy if legacy is not None else legacy_path()
    source = legacy / "whatsapp-bridge" / "store"
    installed = enabled()
    prior_version = marker().read_text(encoding="utf-8") if installed else None
    moved_shortcuts = []
    legacy_python = None
    staged_store = None
    destination = data_root() / "store"
    try:
        empty_destination = not destination.exists() or (
            destination.is_dir() and not any(destination.iterdir())
        )
        if not installed and migrate and source.is_dir() and empty_destination:
            legacy_bridge = legacy / "whatsapp-bridge-background.py"
            if not legacy_bridge.is_file():
                raise RuntimeError("Не удалось определить прежний способ запуска WhatsApp.")
            for shortcut in _legacy_startup_shortcuts():
                if not _ours_shortcut(shortcut, legacy):
                    raise RuntimeError("Ярлык WhatsApp относится к другой установке.")
                disabled = legacy / ("WhatsApp MCP.before-suite-" + secrets.token_hex(5) + ".lnk")
                shortcut.rename(disabled)
                moved_shortcuts.append((disabled, shortcut))
            for process in _legacy_processes(legacy):
                try:
                    if Path(process.exe()).name.lower() == "pythonw.exe":
                        legacy_python = process.exe()
                    process.terminate()
                    process.wait(timeout=8)
                except psutil.NoSuchProcess:
                    pass
            for process in _legacy_processes(legacy):
                process.terminate()
                process.wait(timeout=8)
            staged_store = data_root() / ("store-backup-" + secrets.token_hex(5))
            copy_store(source, staged_store)
            if destination.is_dir():
                destination.rmdir()  # Remove only a genuinely empty directory.
            staged_store.rename(destination)
            staged_store = destination
        destination.mkdir(parents=True, exist_ok=True)
        (settings.root() / "files" / "WhatsApp Outbox").mkdir(parents=True, exist_ok=True)
        if not (data_root() / "endpoint.json").exists():
            settings.atomic_write(
                data_root() / "endpoint.json",
                json.dumps({"port": allocate_port(), "token": secrets.token_urlsafe(48)}),
            )
        settings.atomic_write(marker(), VERSION)
        yield legacy
    except Exception:
        if prior_version is None:
            marker().unlink(missing_ok=True)
        else:
            settings.atomic_write(marker(), prior_version)
        if staged_store and staged_store.exists():
            staged_store.rename(data_root() / ("migration-backup-" + secrets.token_hex(5)))
        if prior_version is None:
            with suppress(OSError):
                destination.rmdir()
        for disabled, shortcut in reversed(moved_shortcuts):
            disabled.rename(shortcut)
        if legacy_python:
            launcher = legacy / "whatsapp-bridge-background.py"
            if launcher.is_file():
                launch([legacy_python, str(launcher)])
        raise


def start_tray():
    if enabled():
        launch(
            settings.command("--suite-tray"),
            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
        )


def check_startup(expect_telegram, timeout=45):
    deadline = time.monotonic() + timeout
    while True:
        whatsapp = status()
        telegram = "pairing_required"
        if expect_telegram:
            result = service.status()
            telegram = "connected" if result and result.get("connected") is True else "unavailable"
        ready = whatsapp in {"connected", "pairing_required"} and telegram != "unavailable"
        if ready or time.monotonic() >= deadline:
            return {"telegram": telegram, "whatsapp": whatsapp}
        time.sleep(0.4)


def stop_tray(timeout=12):
    if not enabled():
        return
    settings.atomic_write(data_root() / "exit", "1\n")
    with service.local_lock("suite-tray.lock", timeout):
        (data_root() / "exit").unlink(missing_ok=True)


def _bridge_loop(stop, logger):
    binary = runtime_root() / "whatsapp-bin" / "whatsapp-bridge.exe"
    if not binary.is_file():
        logger.error("Бинарный файл моста WhatsApp отсутствует.")
        return
    while not stop.is_set():
        config = endpoint()
        if not port_available(config["port"]):
            config["port"] = allocate_port()
            settings.atomic_write(data_root() / "endpoint.json", json.dumps(config))
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("WHATSAPP_", "TRANSCRIPTION_", "WA_PAIR_"))
        }
        env.update(
            WHATSAPP_MANAGED="1",
            WHATSAPP_BRIDGE_PORT=str(config["port"]),
            BIND_ADDR="127.0.0.1",
            API_AUTH_TOKEN=config["token"],
            WHATSAPP_TLS_CERT=str(security.certificate()),
            WHATSAPP_TLS_KEY=str(security.private_key()),
            WHATSAPP_OUTBOX=str(settings.root() / "files" / "WhatsApp Outbox"),
        )
        try:
            process = launch([str(binary)], cwd=data_root(), env=env)
        except OSError:
            logger.error("Windows не запустила мост WhatsApp.")
            stop.wait(10)
            continue
        try:
            while process.poll() is None and not stop.wait(0.5):
                pass
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=8)
        if not stop.is_set():
            logger.warning("Мост WhatsApp завершился, код %s.", process.returncode)
            stop.wait(5)


def _start_telegram(stop, logger):
    for delay in (5, 15, 30, None):
        if stop.is_set() or not settings.env_path().is_file():
            return
        if (settings.state() / "stopped").exists():
            return
        try:
            service.ensure_service()
            return
        except (RuntimeError, OSError) as exc:
            logger.warning("Запуск Telegram MCP завершился ошибкой: %s", exc)
        if delay is None or stop.wait(delay):
            return


def _log_startup(stop, logger):
    expect_telegram = settings.env_path().is_file()
    result = check_startup(expect_telegram, timeout=240)
    if not stop.is_set():
        logger.log(
            logging.INFO
            if all(state in {"connected", "pairing_required"} for state in result.values())
            else logging.WARNING,
            "Проверка запуска: Telegram=%s, WhatsApp=%s",
            result["telegram"],
            result["whatsapp"],
        )


def tray():
    import pystray
    from PIL import Image, ImageDraw

    if not enabled():
        return
    try:
        with service.local_lock("suite-tray.lock", timeout=0):
            _run_tray(pystray, Image, ImageDraw)
    except RuntimeError:
        return


def _run_tray(pystray, Image, ImageDraw):
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((3, 3, 61, 61), radius=14, fill="#17628a")
    draw.ellipse((11, 16, 36, 42), fill="#ffffff")
    draw.ellipse((27, 28, 54, 55), fill="#20bf77", outline="#ffffff", width=2)
    stop = threading.Event()
    exiting = threading.Event()
    exit_file = data_root() / "exit"
    logger = logging.getLogger("suite")
    logger.setLevel(logging.INFO)
    logger.addHandler(
        RotatingFileHandler(
            settings.root() / "logs" / "suite.log", maxBytes=200_000, backupCount=2
        )
    )

    def monitor():
        while not stop.is_set():
            if exit_file.exists():
                icon.stop()
                return
            telegram = (service.status() or {}).get("connected") is True
            whatsapp = status() == "connected"
            icon.title = (
                f"Telegram {'✓' if telegram else '—'} · WhatsApp {'✓' if whatsapp else '—'}"
            )
            stop.wait(2)

    def setup(icon):
        icon.visible = True
        threading.Thread(target=monitor, daemon=True).start()

    def quit_app(icon, _item):
        exiting.set()
        icon.stop()

    icon = pystray.Icon(
        "TelegramWhatsAppMCP",
        image,
        "Telegram WhatsApp MCP",
        menu=pystray.Menu(
            pystray.MenuItem(
                "Настройки и состояние", lambda: launch(settings.command()), default=True
            ),
            pystray.MenuItem("Справка", lambda: launch(settings.command("--show-help"))),
            pystray.MenuItem("Выход", quit_app),
        ),
    )
    worker = threading.Thread(target=_bridge_loop, args=(stop, logger), daemon=True)
    worker.start()
    threading.Thread(target=_start_telegram, args=(stop, logger), daemon=True).start()
    threading.Thread(target=_log_startup, args=(stop, logger), daemon=True).start()
    try:
        icon.run(setup=setup)
    finally:
        stop.set()
        worker.join(10)
        exit_file.unlink(missing_ok=True)
        if exiting.is_set():
            service.stop_service()


def whatsapp_stdio():
    import requests

    config = endpoint()
    base = f"https://127.0.0.1:{config['port']}"
    os.environ["WHATSAPP_API_BASE_URL"] = base + "/api"
    os.environ["WHATSAPP_API_AUTH_TOKEN"] = config["token"]
    os.environ["WHATSAPP_MANAGED"] = "1"
    directory = runtime_root() / "extensions" / "whatsapp" / "whatsapp-mcp-server"
    sys.path.insert(0, str(directory))
    import whatsapp

    class LocalSession(requests.Session):
        def request(self, method, url, **kwargs):
            current = endpoint()
            active = f"https://127.0.0.1:{current['port']}"
            if not url.startswith(base + "/"):
                raise requests.RequestException("Expected a local WhatsApp API URL")
            headers = kwargs.pop("headers", {}).copy()
            headers["Authorization"] = "Bearer " + current["token"]
            return super().request(
                method, active + url[len(base) :], headers=headers, allow_redirects=False, **kwargs
            )

    session = LocalSession()
    session.trust_env = False
    session.verify = str(security.certificate())
    whatsapp.requests = session
    # The extension catches requests.RequestException and references it via
    # its requests module alias in both managed and standalone operation.
    session.RequestException = requests.RequestException
    runpy.run_path(str(directory / "main.py"), run_name="__main__")
