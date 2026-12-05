"""Interactive setup for the downloaded Windows executable."""

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from windows_app import VERSION, settings, suite


def main(install):
    Installer(install).run()


class Installer:
    def __init__(self, install):
        self.install = install
        self.window = tk.Tk()
        self.window.title(f"Установка Telegram WhatsApp MCP {VERSION}")
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.results = queue.Queue()
        self.busy = False
        self.frame = ttk.Frame(self.window, padding=24)
        self.frame.pack(fill="both", expand=True)
        self.show_options()

    def clear(self):
        for widget in self.frame.winfo_children():
            widget.destroy()

    def heading(self, text):
        ttk.Label(self.frame, text=text, font=("Segoe UI", 16, "bold")).pack(anchor="w")

    def label(self, text):
        ttk.Label(self.frame, text=text, wraplength=480, justify="left").pack(
            anchor="w", pady=(8, 0)
        )

    def buttons(self):
        bar = ttk.Frame(self.frame)
        bar.pack(fill="x", pady=(20, 0))
        return bar

    def show_options(self, selected=None, autostart=None):
        self.clear()
        self.heading(f"Telegram WhatsApp MCP {VERSION}")
        self.label(f"Папка установки\n{settings.root()}")
        installed = settings.executable().is_file()
        if installed and not suite.installer_needs_update() and not suite.installer_can_repair():
            self.label("На компьютере уже установлена более новая версия.")
            ttk.Button(self.buttons(), text="Закрыть", command=self.close).pack(side="right")
            return
        saved = settings.options()
        if autostart is None:
            autostart = saved.get("autostart", True)
        if selected is None:
            selected = saved.get("clients", list(settings.client_paths()))
        self.autostart = tk.BooleanVar(value=autostart)
        self.clients = {
            name: tk.BooleanVar(value=name in selected) for name in settings.client_paths()
        }
        self.label("Приложения, в которых установщик настроит MCP")
        for name, title in (
            ("codex", "Codex"), ("claude-desktop", "Claude Desktop"), ("claude-code", "Claude Code")
        ):
            ttk.Checkbutton(self.frame, text=title, variable=self.clients[name]).pack(anchor="w")
        ttk.Checkbutton(
            self.frame, text="Запускать при входе в Windows", variable=self.autostart
        ).pack(anchor="w", pady=(8, 0))
        action = "Установить"
        if installed:
            action = "Восстановить" if suite.installer_can_repair() else "Обновить"
        bar = self.buttons()
        ttk.Button(bar, text=action, command=self.start).pack(side="right")
        ttk.Button(bar, text="Отмена", command=self.close).pack(side="right", padx=(0, 8))

    def start(self):
        selected = [name for name, option in self.clients.items() if option.get()]
        autostart = self.autostart.get()
        self.busy = True
        self.clear()
        self.heading("Установка Telegram WhatsApp MCP")
        self.label("Устанавливаю файлы, настраиваю приложения и проверяю запуск.")
        progress = ttk.Progressbar(self.frame, mode="indeterminate", length=440)
        progress.pack(fill="x", pady=(16, 0))
        progress.start()

        def worker():
            try:
                self.results.put(self.install(selected, autostart))
            except Exception as error:
                self.results.put(error)

        threading.Thread(target=worker, daemon=True).start()
        self.window.after(100, self.poll, selected, autostart)

    def poll(self, selected, autostart):
        try:
            result = self.results.get_nowait()
        except queue.Empty:
            self.window.after(100, self.poll, selected, autostart)
            return
        self.busy = False
        if isinstance(result, Exception):
            messagebox.showerror("Установка не завершена", str(result), parent=self.window)
            self.show_options(selected, autostart)
            return
        self.clear()
        self.heading("Установка завершена")
        self.label(f"Установлено в {settings.root()}")
        self.label("Автозапуск включён." if autostart else "Автозапуск выключен.")
        names = {"codex": "Codex", "claude-code": "Claude Code", "claude-desktop": "Claude Desktop"}
        configured = ", ".join(names[name] for name in selected)
        self.label(f"Настройки MCP — {configured or 'нет выбранных приложений'}")
        if selected and result["telegram"] == "pairing_required":
            self.label("Установщик добавит Telegram в настройки приложений после входа.")
        states = {
            "connected": "подключён",
            "pairing_required": "требуется вход",
            "reconnecting": "переподключается",
            "unavailable": "не ответил при проверке",
        }
        for name, title in (("telegram", "Telegram"), ("whatsapp", "WhatsApp")):
            self.label(f"{title} — {states.get(result[name], result[name])}")
        bar = self.buttons()
        ttk.Button(bar, text="Готово", command=self.close).pack(side="right")
        ttk.Button(bar, text="Открыть настройки", command=self.open_settings).pack(
            side="right", padx=(0, 8)
        )

    def open_settings(self):
        suite.launch(settings.command())
        self.close()

    def close(self):
        if not self.busy:
            self.window.destroy()

    def run(self):
        self.window.mainloop()
