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

import psutil

from windows_app import VERSION, security, service, settings


def marker():
    return settings.state() / "suite-version"


def enabled():
    return marker().is_file()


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


def legacy_path():
    return Path(os.environ["LOCALAPPDATA"]) / "WhatsAppMCP"


def same_path(candidate, expected):
    try:
        return Path(candidate).samefile(expected)
    except (OSError, ValueError):
        return False


def _legacy_processes(legacy):
    launcher = legacy / "whatsapp-bridge-background.py"
    binary = legacy / "whatsapp-bridge" / "whatsapp-bridge.exe"
    parents, bridges = [], []
    for process in psutil.process_iter(["exe", "cmdline"]):
        try:
            image = process.info["exe"] or ""
            arguments = process.info["cmdline"] or []
            if Path(image).name.lower() == "pythonw.exe" and any(
                same_path(arg, launcher) for arg in arguments[1:]
            ):
                parents.append(process)
            elif same_path(image, binary):
                bridges.append(process)
        except (psutil.Error, OSError):
            continue
    return parents + bridges


def _ours_shortcut(path, launcher):
    escaped = str(path).replace("'", "''")
    script = (
        "$shell = New-Object -ComObject WScript.Shell; "
        f"$shell.CreateShortcut('{escaped}').Arguments"
    )
    result = settings.run_hidden(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], check=True
    )
    return same_path(result.stdout.strip().strip('"'), launcher)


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
def prepare_install(migrate=True):
    """Stage WhatsApp data and restore the old launcher if setup fails."""
    settings.prepare()
    security.prepare_endpoint()
    legacy = legacy_path()
    source = legacy / "whatsapp-bridge" / "store"
    installed = enabled()
    prior_version = marker().read_text(encoding="utf-8") if installed else None
    shortcut = (
        Path(os.environ["APPDATA"])
        / "Microsoft/Windows/Start Menu/Programs/Startup/WhatsApp MCP.lnk"
    )
    disabled = legacy / "WhatsApp MCP.before-suite.lnk"
    moved_shortcut = False
    legacy_python = None
    staged_store = None
    try:
        if not installed and migrate and source.is_dir() and not (data_root() / "store").exists():
            legacy_bridge = legacy / "whatsapp-bridge-background.py"
            if not legacy_bridge.is_file():
                raise RuntimeError("Не удалось определить прежний способ запуска WhatsApp.")
            if shortcut.exists():
                if not _ours_shortcut(shortcut, legacy_bridge):
                    raise RuntimeError("Ярлык WhatsApp относится к другой установке.")
                if disabled.exists():
                    raise RuntimeError("Резервный ярлык WhatsApp уже существует.")
                shortcut.rename(disabled)
                moved_shortcut = True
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
            staged_store.rename(data_root() / "store")
            staged_store = data_root() / "store"
        (data_root() / "store").mkdir(parents=True, exist_ok=True)
        (settings.root() / "files" / "WhatsApp Outbox").mkdir(parents=True, exist_ok=True)
        if not (data_root() / "endpoint.json").exists():
            settings.atomic_write(
                data_root() / "endpoint.json",
                json.dumps({"port": allocate_port(), "token": secrets.token_urlsafe(48)}),
            )
        settings.atomic_write(marker(), VERSION)
        yield
    except Exception:
        if prior_version is None:
            marker().unlink(missing_ok=True)
        else:
            settings.atomic_write(marker(), prior_version)
        if staged_store and staged_store.exists():
            staged_store.rename(data_root() / ("migration-backup-" + secrets.token_hex(5)))
        if moved_shortcut:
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


def _start_telegram():
    if settings.env_path().is_file() and not (settings.state() / "stopped").exists():
        with suppress(RuntimeError, OSError):
            service.ensure_service()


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
    threading.Thread(target=_start_telegram, daemon=True).start()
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
