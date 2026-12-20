"""
MCP Server + ngrok - GUI Launcher
----------------------------------
A desktop GUI to start/stop the Joshua MCP server and ngrok, tail their
logs live, view the ngrok public URL, and control auto-start on login.

Closing the window (X) or minimizing sends it to the system tray.
Quitting is only possible from the tray icon's "Quit" menu item.

Requires: pip install pystray pillow requests
"""

import os
import json
import re
import signal
import subprocess
import sys
import threading
import webbrowser
import time
from pathlib import Path
from queue import Queue, Empty

import tkinter as tk
from tkinter import ttk, font as tkfont

import app_paths
import updater

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

KOFI_URL = "https://ko-fi.com/joshuastar"
KOFI_RED = "#FF5E5B"

if IS_WIN:
    import winreg

if IS_MAC:
    pystray = Item = Image = ImageDraw = None
else:
    import pystray
    from pystray import MenuItem as Item
    from PIL import Image, ImageDraw

try:
    import requests
except ImportError:
    requests = None

# ----------------------------------------------------------------------
# CONFIGURATION
# ----------------------------------------------------------------------
def _resolve_project_dir():
    env = os.environ.get("CODY_PROJECT_DIR")
    if env:
        return Path(env)
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    for cand in (base, base.parent):
        if (cand / "server.py").exists():
            return cand
    return base


PROJECT_DIR = _resolve_project_dir()
EXE_SUFFIX = ".exe" if IS_WIN else ""
VENV_PYTHON = PROJECT_DIR / "venv" / ("Scripts" if IS_WIN else "bin") / ("python.exe" if IS_WIN else "python")
SERVER_SCRIPT = PROJECT_DIR / "server.py"
NGROK_EXE = str(app_paths.resource_dir() / "bin" / f"ngrok{EXE_SUFFIX}") if app_paths.FROZEN else "ngrok"
NGROK_PORT = 8001
NGROK_API = "http://127.0.0.1:4040/api/tunnels"

LOG_DIR = app_paths.logs_dir()
LOG_ARCHIVE_DIR = LOG_DIR / "archive"
SERVER_LOG = LOG_DIR / "server.log"
NGROK_LOG = LOG_DIR / "ngrok.log"

APP_NAME = "CodyMCPServer"

if getattr(sys, "frozen", False):
    APP_EXECUTABLE_ARGS = [sys.executable]
else:
    APP_EXECUTABLE_ARGS = [sys.executable, str(Path(__file__).resolve())]

if IS_WIN:
    if getattr(sys, "frozen", False):
        APP_EXECUTABLE_CMD = f'"{sys.executable}"'
    else:
        APP_EXECUTABLE_CMD = f'wscript.exe "{PROJECT_DIR / "launch_mcp_gui.vbs"}"'

ICON_PATH = app_paths.resource_dir() / "assets" / "icon.ico"

LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)


CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0

# ----------------------------------------------------------------------
# THEME
# ----------------------------------------------------------------------
ACCENT = "#b5de71"
ACCENT_DARK = "#8fc24f"
BG = "#1e1f22"
BG_PANEL = "#26282b"
BG_LOG = "#141517"
FG = "#e7e9ea"
FG_DIM = "#9aa0a6"
BORDER = "#34363a"
RED = "#e06c75"
LOG_BG_DEEP = "#14161a"
LOG_TEXT = "#d7dae0"
LOG_DIM = "#6b7280"
LOG_GREEN = "#98c379"
LOG_AMBER = "#e5c07b"
LOG_RED = "#ef6b73"
LOG_BLUE = "#61afef"
LOG_CYAN = "#56b6c2"
LOG_PURPLE = "#c678dd"
LOG_CODE = "#c8d0dc"
LOG_CODE_BG = "#1b1e24"
LOG_GUTTER = "#3e4451"

_RUN_RE = re.compile(r"^(?P<ws>--?ws\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)?(?P<verb>\S+)(?P<rest>.*)$")
_VERB_LABELS = {
    "read": "READ",
    "edit": "EDIT",
    "medit": "EDIT",
    "new": "NEW",
    "append": "EDIT",
    "rm": "DEL",
    "undo": "UNDO",
    "find": "FIND",
    "glob": "FIND",
    "sym": "SYM",
    "tree": "TREE",
    "sh": "CMD",
    "proc": "PROC",
    "check": "CHECK",
    "batch": "BATCH",
    "b": "WEB",
    "graph": "GRAPH",
    "ws": "WS",
    "err": "ERR",
    "stats": "STATS",
    "help": "HELP",
}
_ACCESS_RE = re.compile(
    r'^INFO:\s+(?P<ip>\S+)\s+-\s+"(?P<method>[A-Z]+)\s+(?P<path>\S+)\s+HTTP/[\d.]+"\s+(?P<status>\d{3})(?P<tail>.*)$'
)

UI_FONT = "Segoe UI" if IS_WIN else "Helvetica Neue"
UI_BOLD = "Segoe UI Semibold" if IS_WIN else "Helvetica Neue"
MONO_FONT = "Consolas" if IS_WIN else "Menlo"


# ----------------------------------------------------------------------
# Process / log manager (core logic, independent of the UI)
# ----------------------------------------------------------------------
class ProcessManager:
    def __init__(self, log_callback):
        self._lock = threading.Lock()
        self.server_proc = None
        self.ngrok_proc = None
        self.server_log_fh = None
        self.ngrok_log_fh = None
        self.running = False
        self.auth_mode = "password"
        self.active_auth_mode = None
        self._tails = {}  # stream name -> (thread, stop flag)
        self.log_callback = log_callback  # called as log_callback(stream_name, line)
        self.clear_callback = None  # called with no args right before a fresh start

    @staticmethod
    def _timestamp():
        return time.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _filename_timestamp():
        return time.strftime("%Y-%m-%d_%H-%M-%S")

    def _archive_log(self, log_path: Path):
        if log_path.exists() and log_path.stat().st_size > 0:
            stamped = LOG_ARCHIVE_DIR / f"{log_path.stem}_{self._filename_timestamp()}{log_path.suffix}"
            try:
                log_path.rename(stamped)
            except OSError:
                pass

    def _open_server_log(self):
        if self.server_log_fh:
            self.server_log_fh.close()
        self._archive_log(SERVER_LOG)
        self.server_log_fh = open(SERVER_LOG, "a", buffering=1, encoding="utf-8")

    def _open_ngrok_log(self):
        if self.ngrok_log_fh:
            self.ngrok_log_fh.close()
        self._archive_log(NGROK_LOG)
        self.ngrok_log_fh = open(NGROK_LOG, "a", buffering=1, encoding="utf-8")

    def _tail_thread(self, path: Path, stream_name: str, stop_flag):
        """Follow a growing log file from the start and push new lines to the UI queue."""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                while not stop_flag["stop"]:
                    line = f.readline()
                    if line:
                        self.log_callback(stream_name, line.rstrip("\n"))
                    else:
                        time.sleep(0.3)
        except FileNotFoundError:
            pass

    def _start_tail(self, stream_name: str, path: Path):
        flag = {"stop": False}
        thread = threading.Thread(target=self._tail_thread, args=(path, stream_name, flag), daemon=True)
        self._tails[stream_name] = (thread, flag)
        thread.start()

    def _stop_tail(self, stream_name: str):
        entry = self._tails.pop(stream_name, None)
        if entry:
            thread, flag = entry
            flag["stop"] = True
            thread.join(timeout=0.5)  # so its last lines cannot land after a console clear

    # -------------------- commands / process helpers --------------------
    def _server_command(self):
        options = ["--port", str(NGROK_PORT), "--auth-mode", self.active_auth_mode or self.auth_mode]
        if app_paths.FROZEN:
            return [str(PROJECT_DIR / f"cody-server{EXE_SUFFIX}"), *options]
        return [str(VENV_PYTHON), str(SERVER_SCRIPT), *options]

    @staticmethod
    def _ngrok_command():
        command = [NGROK_EXE, "http", str(NGROK_PORT), "--log=stdout", "--log-format=term", "--log-level=warn"]
        config = app_paths.data_dir() / "ngrok.yml"
        if config.is_file():
            command += ["--config", str(config)]
        return command

    @staticmethod
    def _kill_tree(proc):
        """Hard-stop a process and its children. The venv python.exe is a launcher that runs
        the real interpreter as a child; killing only the launcher could leave the port held."""
        if proc is None or proc.poll() is not None:
            return
        if IS_WIN:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()

    def _spawn_server(self):
        """Start the server. Caller holds the lock and has opened the server log."""
        self.server_log_fh.write(f"\n--- started {self._timestamp()} (port {NGROK_PORT}) ---\n")
        self.active_auth_mode = self.auth_mode
        self.server_proc = subprocess.Popen(
            self._server_command(),
            cwd=str(PROJECT_DIR),
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", **({"CODY_DATA_DIR": str(app_paths.data_dir())} if app_paths.FROZEN else {})},
            stdout=self.server_log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            start_new_session=not IS_WIN,
        )
        self._start_tail("server", SERVER_LOG)

    # -------------------- lifecycle --------------------
    def start_all(self):
        with self._lock:
            if self.running:
                return
            self._open_server_log()
            self._open_ngrok_log()

            if self.clear_callback:
                self.clear_callback()

            self._spawn_server()

        time.sleep(1)  # let server bind the port before ngrok attaches

        with self._lock:
            self.ngrok_log_fh.write(f"\n--- started {self._timestamp()} ---\n")
            self.ngrok_proc = subprocess.Popen(
                self._ngrok_command(),
                cwd=str(PROJECT_DIR),
                stdout=self.ngrok_log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            self.running = True
            self._start_tail("ngrok", NGROK_LOG)

    @staticmethod
    def _kill_plain(proc):
        if proc is None or proc.poll() is not None:
            return
        proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass

    def stop_all(self):
        with self._lock:
            ngrok_proc, server_proc = self.ngrok_proc, self.server_proc
            self.ngrok_proc = None
            self.server_proc = None
            self.running = False
            for _thread, flag in self._tails.values():
                flag["stop"] = True
            killers = [
                threading.Thread(target=self._kill_plain, args=(ngrok_proc,), daemon=True),
                threading.Thread(target=self._kill_tree, args=(server_proc,), daemon=True),
            ]
            for killer in killers:
                killer.start()
            for killer in killers:
                killer.join()
            for stream in ("server", "ngrok"):
                self._stop_tail(stream)

    def restart_all(self):
        self.stop_all()
        time.sleep(1)
        self.start_all()

    def shutdown(self):
        self.stop_all()
        if self.server_log_fh:
            self.server_log_fh.close()
        if self.ngrok_log_fh:
            self.ngrok_log_fh.close()

    def get_ngrok_url(self):
        if requests is None:
            return None
        try:
            resp = requests.get(NGROK_API, timeout=1.5)
            tunnels = resp.json().get("tunnels", [])
            for t in tunnels:
                if t.get("proto") == "https":
                    return t.get("public_url", "").rstrip("/") + "/mcp"
            if tunnels:
                return tunnels[0].get("public_url", "").rstrip("/") + "/mcp"
        except Exception:
            return None
        return None


# ----------------------------------------------------------------------
# "Start at login" helper: Windows registry Run key / macOS LaunchAgent
# ----------------------------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
LAUNCH_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.joshua.codymcpserver.plist"
LOGIN_LABEL = "Windows" if IS_WIN else "macOS" if IS_MAC else "login"


def is_autostart_enabled():
    if IS_MAC:
        return LAUNCH_AGENT.is_file()
    if not IS_WIN:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_NAME)
            return True
    except FileNotFoundError:
        return False


def set_autostart(enabled: bool):
    if IS_MAC:
        if enabled:
            import plistlib
            LAUNCH_AGENT.parent.mkdir(parents=True, exist_ok=True)
            with open(LAUNCH_AGENT, "wb") as fh:
                plistlib.dump({"Label": "com.joshua.codymcpserver", "ProgramArguments": APP_EXECUTABLE_ARGS, "RunAtLoad": True}, fh)
        else:
            LAUNCH_AGENT.unlink(missing_ok=True)
        return
    if not IS_WIN:
        raise RuntimeError("start at login is not supported on this platform")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, APP_EXECUTABLE_CMD)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


# ----------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------
class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Cody MCP Server")
        self.root.geometry("820x560")
        self.root.minsize(740, 420)
        self.root.configure(bg=BG)
        try:
            if IS_WIN and ICON_PATH.exists():
                self.root.iconbitmap(str(ICON_PATH))
        except Exception:
            pass  # icon file missing/invalid -- fall back to default

        self.log_queue = Queue()
        self.log_buffers = {"server": [], "ngrok": []}
        self.current_stream = tk.StringVar(value="server")
        self.status_text = tk.StringVar(value="Stopped")
        self.ngrok_url_text = tk.StringVar(value="ngrok URL: —")
        self.password_text = tk.StringVar(value="—")
        self.auth_setting = app_paths.data_dir() / "gui-auth-mode"
        try:
            password_required = self.auth_setting.read_text(encoding="utf-8").strip() != "token"
        except OSError:
            password_required = True
        self.password_required = tk.BooleanVar(value=password_required)
        self.autostart_var = tk.BooleanVar(value=is_autostart_enabled())

        self.pm = ProcessManager(log_callback=self._on_log_line)
        self.pm.auth_mode = "password" if password_required else "token"
        self.pm.clear_callback = self._on_logs_cleared

        self._build_style()
        self._build_ui()
        self.tray_icon = None
        if not IS_MAC:
            self._build_tray()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        if IS_MAC:
            self.root.createcommand("tk::mac::ReopenApplication", self.show_from_tray)
            self.root.createcommand("tk::mac::Quit", self.quit_app)
        else:
            self.root.bind("<Unmap>", self._on_minimize)

        self._poll_log_queue()
        self._poll_status()

    # -------------------- styling --------------------
    def _build_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=BG_PANEL)
        style.configure("TLabel", background=BG, foreground=FG, font=(UI_FONT, 10))
        style.configure("Dim.TLabel", background=BG, foreground=FG_DIM, font=(UI_FONT, 9))
        style.configure("Title.TLabel", background=BG, foreground=FG, font=(UI_BOLD, 15))
        style.configure("Status.TLabel", background=BG, foreground=ACCENT, font=(UI_BOLD, 11))
        style.configure("Url.TLabel", background=BG_PANEL, foreground=ACCENT, font=(MONO_FONT, 10))

        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#111",
            font=(UI_BOLD, 10),
            borderwidth=0,
            focuscolor=ACCENT,
            padding=(14, 8),
        )
        style.map("Accent.TButton", background=[("active", ACCENT_DARK), ("disabled", "#4a4d3f")])

        style.configure(
            "Stop.TButton",
            background=BG_PANEL,
            foreground=FG,
            font=(UI_BOLD, 10),
            borderwidth=1,
            padding=(14, 8),
        )
        style.map("Stop.TButton", background=[("active", "#33353a")], foreground=[("disabled", FG_DIM)])

        style.configure(
            "TCombobox",
            fieldbackground=BG_PANEL,
            background=BG_PANEL,
            foreground=FG,
            arrowcolor=FG,
            borderwidth=0,
        )
        style.map("TCombobox", fieldbackground=[("readonly", BG_PANEL)])

        style.configure(
            "TCheckbutton",
            background=BG,
            foreground=FG,
            font=(UI_FONT, 10),
        )
        style.map("TCheckbutton", background=[("active", BG)])

    # -------------------- UI layout --------------------
    def _build_ui(self):
        pad = 16

        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=pad, pady=(pad, 8))

        ttk.Label(header, text="Cody MCP Server", style="Title.TLabel").pack(side="left")

        kofi = tk.Frame(header, bg=KOFI_RED, cursor="hand2")
        kofi.pack(side="right", padx=(12, 0))
        kofi_icon = tk.Canvas(kofi, width=24, height=20, bg=KOFI_RED, highlightthickness=0, cursor="hand2")
        kofi_icon.pack(side="left", padx=(8, 2), pady=4)
        self._draw_kofi_icon(kofi_icon)
        kofi_text = tk.Label(kofi, text="Ko-fi", bg=KOFI_RED, fg="#ffffff", font=(UI_BOLD, 9), cursor="hand2")
        kofi_text.pack(side="left", padx=(0, 10))
        for w in (kofi, kofi_icon, kofi_text):
            w.bind("<Button-1>", lambda e: webbrowser.open(KOFI_URL))
        self.update_btn = tk.Label(header, text="", bg=BG, fg=ACCENT, font=(UI_BOLD, 9), cursor="hand2")
        self._update_info = None
        self._update_win = None
        self.update_btn.bind("<Button-1>", lambda e: self._open_update_dialog(self._update_info))

        self.status_dot = tk.Canvas(header, width=12, height=12, bg=BG, highlightthickness=0)
        self.status_dot.pack(side="right", padx=(0, 6), pady=4)
        self._draw_dot(RED)
        ttk.Label(header, textvariable=self.status_text, style="Status.TLabel").pack(side="right", padx=(0, 8))

        # controls row
        controls = ttk.Frame(self.root)
        controls.pack(fill="x", padx=pad, pady=(0, 10))

        self.start_btn = ttk.Button(controls, text="▶  Start Server", style="Accent.TButton", command=self.on_start)
        self.start_btn.pack(side="left")

        self.stop_btn = ttk.Button(controls, text="■  Stop", style="Stop.TButton", command=self.on_stop)
        self.stop_btn.pack(side="left", padx=(8, 0))

        self.restart_btn = ttk.Button(controls, text="⟳  Restart", style="Stop.TButton", command=self.on_restart)
        self.restart_btn.pack(side="left", padx=(8, 0))

        # log stream selector
        sel_frame = ttk.Frame(controls)
        sel_frame.pack(side="right")
        ttk.Label(sel_frame, text="Log:", style="Dim.TLabel").pack(side="left", padx=(0, 6))
        self.log_selector = ttk.Combobox(
            sel_frame,
            textvariable=self.current_stream,
            values=["server", "ngrok"],
            state="readonly",
            width=10,
        )
        self.log_selector.pack(side="left")
        self.log_selector.bind("<<ComboboxSelected>>", lambda e: self._refresh_log_view())

        # log panel
        log_panel = tk.Frame(self.root, bg=BG_LOG, highlightbackground=BORDER, highlightthickness=1)
        log_panel.pack(fill="both", expand=True, padx=pad, pady=(0, 10))

        self.log_text = tk.Text(
            log_panel,
            bg=BG_LOG,
            fg=FG,
            insertbackground=FG,
            font=(MONO_FONT, 10),
            wrap="word",
            spacing1=1,
            spacing3=1,
            height=10,  # small requested height; the panel still expands to fill the window,
            borderwidth=0,  # and the footer (Copy URL / autostart) is never squeezed out
            padx=10,
            pady=8,
            state="disabled",
        )
        scrollbar = ttk.Scrollbar(log_panel, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        mono = (MONO_FONT, 10)
        mono_bold = (MONO_FONT, 10, "bold")
        self.log_text.tag_configure("dim", foreground=LOG_DIM)
        self.log_text.tag_configure("accent", foreground=ACCENT)
        self.log_text.tag_configure("ok", foreground=LOG_GREEN)
        self.log_text.tag_configure("warn", foreground=LOG_AMBER)
        self.log_text.tag_configure("err", foreground=LOG_RED)
        self.log_text.tag_configure("method", foreground=LOG_BLUE, font=mono_bold)
        self.log_text.tag_configure("args", foreground=LOG_TEXT)
        self.log_text.tag_configure("ws", foreground=LOG_DIM)
        self.log_text.tag_configure("verb", foreground=LOG_CYAN, font=mono_bold)
        self.log_text.tag_configure(
            "run_badge", foreground=LOG_BG_DEEP, background=LOG_BLUE, font=mono_bold
        )
        self.log_text.tag_configure("payload_head", foreground=LOG_PURPLE, font=mono_bold, spacing1=2)
        self.log_text.tag_configure("payload_meta", foreground=LOG_DIM)
        self.log_text.tag_configure("gutter", foreground=LOG_GUTTER, background=LOG_CODE_BG, lmargin2=30)
        self.log_text.tag_configure(
            "code", foreground=LOG_CODE, background=LOG_CODE_BG
        )
        self.log_text.tag_configure("auth_badge", foreground=LOG_BG_DEEP, background=LOG_AMBER, font=mono_bold)
        self.log_text.tag_configure("auth_text", foreground=LOG_AMBER)
        self._block_count = 0
        self._open_block = None
        self.log_text.tag_bind("toggle", "<Button-1>", self._toggle_block)
        self.log_text.tag_bind("toggle", "<Enter>", lambda e: self.log_text.configure(cursor="hand2"))
        self.log_text.tag_bind("toggle", "<Leave>", lambda e: self.log_text.configure(cursor=""))
        self.log_text.tag_configure("box", foreground=LOG_GUTTER)

        self.log_text.tag_configure("banner", foreground=LOG_GREEN, font=mono_bold)
        self.log_text.tag_raise("sel")



        # footer: ngrok url + autostart checkbox
        footer = tk.Frame(self.root, bg=BG_PANEL, highlightbackground=BORDER, highlightthickness=1)
        footer.pack(fill="x", padx=pad, pady=(0, pad))

        inner = ttk.Frame(footer, style="Panel.TFrame")
        inner.pack(fill="x", padx=12, pady=10)
        inner.configure(style="Panel.TFrame")

        ngrok_label_frame = tk.Frame(footer, bg=BG_PANEL)
        ngrok_label_frame.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(ngrok_label_frame, text="Public URL", bg=BG_PANEL, fg=FG_DIM, font=(UI_FONT, 8)).pack(anchor="w")
        self.url_label = tk.Label(
            ngrok_label_frame, textvariable=self.ngrok_url_text, bg=BG_PANEL, fg=ACCENT, font=(MONO_FONT, 11, "bold")
        )
        self.url_label.pack(anchor="w")
        tk.Label(ngrok_label_frame, text="Access password", bg=BG_PANEL, fg=FG_DIM, font=(UI_FONT, 8)).pack(anchor="w", pady=(8, 0))
        self.password_label = tk.Label(
            ngrok_label_frame, textvariable=self.password_text, bg=BG_PANEL, fg=ACCENT, font=(MONO_FONT, 11, "bold")
        )
        self.password_label.pack(anchor="w")
        ttk.Checkbutton(
            ngrok_label_frame,
            text="Require OAuth password (takes effect on restart)",
            variable=self.password_required,
            command=self.on_toggle_password,
        ).pack(anchor="w", pady=(4, 0))

        bottom_row = tk.Frame(footer, bg=BG_PANEL)
        bottom_row.pack(fill="x", padx=12, pady=(2, 10))

        self.copy_btn = tk.Button(
            bottom_row,
            text="Copy URL",
            command=self.copy_url,
            bg=BG_PANEL,
            fg=ACCENT,
            activebackground="#33353a",
            activeforeground=ACCENT,
            borderwidth=1,
            relief="solid",
            font=(UI_FONT, 9),
            padx=10,
        )
        self.copy_btn.pack(side="left")

        self.copy_pw_btn = tk.Button(
            bottom_row,
            text="Copy password",
            command=self.copy_password,
            bg=BG_PANEL,
            fg=ACCENT,
            activebackground="#33353a",
            activeforeground=ACCENT,
            borderwidth=1,
            relief="solid",
            font=(UI_FONT, 9),
            padx=10,
        )
        self.copy_pw_btn.pack(side="left", padx=(8, 0))
        tk.Button(
            bottom_row, text="Copy bearer token", command=self.copy_token,
            bg=BG_PANEL, fg=ACCENT, activebackground="#33353a", activeforeground=ACCENT,
            borderwidth=1, relief="solid", font=(UI_FONT, 9), padx=10,
        ).pack(side="left", padx=(8, 0))

        autostart_chk = ttk.Checkbutton(
            bottom_row,
            text=f"Start automatically when {LOGIN_LABEL} starts",
            variable=self.autostart_var,
            command=self.on_toggle_autostart,
        )
        autostart_chk.pack(side="right")

        threading.Thread(target=self._check_update, daemon=True).start()
        self._set_running_ui(False)

    def _check_update(self):
        info = updater.check()
        if info and info["available"]:
            self.root.after(0, lambda: self._show_update(info))

    def _show_update(self, info):
        self.update_btn.configure(text=f"Update {info['version']} available")
        self.update_btn.pack(side="right", padx=(0, 14))
        self._update_info = info
        if self.root.state() != "withdrawn":
            self._open_update_dialog(info)

    def _open_update_dialog(self, info):
        if not info:
            return
        if self._update_win is not None and self._update_win.winfo_exists():
            self._update_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._update_win = win
        win.title("Cody update")
        win.configure(bg=BG_PANEL)
        win.resizable(False, False)
        win.transient(self.root)

        style = ttk.Style()
        style.configure("Update.Horizontal.TProgressbar", troughcolor=BG, background=ACCENT, borderwidth=0)

        tk.Label(win, text="A new update is available for Cody", bg=BG_PANEL, fg=FG, font=(UI_BOLD, 13)).pack(
            anchor="w", padx=22, pady=(20, 4)
        )
        tk.Label(
            win,
            text=f"Version {info['version']} is ready. You have {info['current']}.",
            bg=BG_PANEL, fg=FG_DIM, font=(UI_FONT, 10),
        ).pack(anchor="w", padx=22)
        status = tk.StringVar(value="It installs automatically and the server restarts by itself.")
        tk.Label(
            win, textvariable=status, bg=BG_PANEL, fg=FG_DIM, font=(UI_FONT, 9), wraplength=380, justify="left"
        ).pack(anchor="w", padx=22, pady=(12, 8))
        bar = ttk.Progressbar(win, length=380, mode="determinate", style="Update.Horizontal.TProgressbar")

        row = tk.Frame(win, bg=BG_PANEL)
        row.pack(fill="x", padx=22, pady=(10, 20))
        dl_btn = tk.Button(
            row, text="Download and install", bg=ACCENT, fg="#111", activebackground=ACCENT_DARK,
            activeforeground="#111", relief="flat", borderwidth=0, font=(UI_BOLD, 10), padx=14, pady=7,
        )
        later_btn = tk.Button(
            row, text="Ask me later", bg=BG, fg=FG_DIM, activebackground="#33353a", activeforeground=FG,
            relief="flat", borderwidth=0, font=(UI_FONT, 10), padx=14, pady=7, command=win.destroy,
        )
        dl_btn.pack(side="left")
        later_btn.pack(side="left", padx=(10, 0))

        def progress(done, total):
            if total:
                self.root.after(0, lambda: bar.configure(value=done * 100 / total))

        def fail(message):
            status.set(f"Update failed: {message}")
            dl_btn.configure(state="normal", text="Try again")
            later_btn.configure(state="normal")

        def finish(path):
            status.set("Installing the update...")
            try:
                result = updater.install(path)
            except Exception as exc:
                fail(str(exc))
                return
            if result == "restart":
                self.quit_app()
                return
            status.set(result)
            later_btn.configure(state="normal", text="Close")

        def work():
            try:
                path = updater.download(info, progress)
            except Exception as exc:
                message = str(exc)
                self.root.after(0, lambda: fail(message))
                return
            self.root.after(0, lambda: finish(path))

        def start():
            if not app_paths.FROZEN:
                webbrowser.open(updater.SITE_URL)
                win.destroy()
                return
            dl_btn.configure(state="disabled")
            later_btn.configure(state="disabled")
            bar.configure(value=0)
            bar.pack(anchor="w", padx=22, before=row)
            status.set("Downloading...")
            threading.Thread(target=work, daemon=True).start()

        dl_btn.configure(command=start)


    def _draw_kofi_icon(self, c):
        c.create_polygon(1, 4, 17, 4, 15, 17, 3, 17, fill="#ffffff", outline="#ffffff", smooth=False)
        c.create_arc(13, 6, 22, 14, start=-90, extent=180, style="arc", outline="#ffffff", width=2)
        c.create_oval(5, 7, 9, 11, fill=KOFI_RED, outline=KOFI_RED)
        c.create_oval(9, 7, 13, 11, fill=KOFI_RED, outline=KOFI_RED)
        c.create_polygon(5, 10, 13, 10, 9, 14, fill=KOFI_RED, outline=KOFI_RED)

    def _draw_dot(self, color):
        self.status_dot.delete("all")
        self.status_dot.create_oval(1, 1, 11, 11, fill=color, outline="")

    # -------------------- tray --------------------
    def _build_tray(self):
        img = self._make_icon_image()
        self.tray_icon = pystray.Icon(
            "cody_mcp_gui",
            img,
            "Cody MCP Server",
            menu=pystray.Menu(
                Item("Open", self._tray_open, default=True),
                Item("Start", self._tray_start, enabled=lambda item: not self.pm.running),
                Item("Stop", self._tray_stop, enabled=lambda item: self.pm.running),
                Item("Restart", self._tray_restart, enabled=lambda item: self.pm.running),
                pystray.Menu.SEPARATOR,
                Item("Quit", self._tray_quit),
            ),
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    @staticmethod
    def _make_icon_image():
        # Use the real app icon if present, else fall back to a generated dot.
        try:
            if ICON_PATH.exists():
                return Image.open(str(ICON_PATH)).convert("RGBA")
        except Exception:
            pass
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=(181, 222, 113, 255))
        d.ellipse((20, 20, 44, 44), fill=(30, 31, 34, 255))
        return img

    def _tray_open(self, icon=None, item=None):
        self.root.after(0, self.show_from_tray)

    def _tray_start(self, icon=None, item=None):
        self.root.after(0, self.on_start)

    def _tray_stop(self, icon=None, item=None):
        self.root.after(0, self.on_stop)

    def _tray_restart(self, icon=None, item=None):
        self.root.after(0, self.on_restart)

    def _tray_quit(self, icon=None, item=None):
        self.root.after(0, self.quit_app)

    # -------------------- window show/hide --------------------
    def hide_to_tray(self):
        self.root.withdraw()

    def show_from_tray(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_minimize(self, event):
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.after(10, self.hide_to_tray)

    # -------------------- actions --------------------
    def on_start(self):
        if self.pm.running:
            return
        self._append_system_line("Starting server + ngrok...")
        threading.Thread(target=self._start_worker, daemon=True).start()

    def _start_worker(self):
        self.pm.start_all()

    def on_stop(self):
        if not self.pm.running:
            return
        self._append_system_line("Stopping server + ngrok...")
        self._set_running_ui(False)
        threading.Thread(target=self.pm.stop_all, daemon=True).start()

    def on_restart(self):
        self._append_system_line("Restarting server + ngrok...")
        threading.Thread(target=self.pm.restart_all, daemon=True).start()

    def on_toggle_password(self):
        mode = "password" if self.password_required.get() else "token"
        try:
            self.auth_setting.parent.mkdir(parents=True, exist_ok=True)
            self.auth_setting.write_text(mode, encoding="utf-8")
        except OSError as error:
            self._append_system_line(f"Could not save authentication mode: {error}")
            self.password_required.set(self.pm.auth_mode == "password")
            return
        self.pm.auth_mode = mode

    def copy_token(self):
        token = self._read_credential("token")
        if token:
            self.root.clipboard_clear()
            self.root.clipboard_append(token)

    def on_toggle_autostart(self):
        try:
            set_autostart(self.autostart_var.get())
        except Exception as e:
            self._append_system_line(f"Could not update startup setting: {e}")
            self.autostart_var.set(is_autostart_enabled())

    def copy_url(self):
        url = self.ngrok_url_text.get().replace("ngrok URL: ", "")
        if url and url != "—":
            self.root.clipboard_clear()
            self.root.clipboard_append(url)

    def _read_credential(self, name):
        env = os.environ.get(f"CODY_AUTH_{name.upper()}")
        if env:
            return env
        try:
            data = json.loads((app_paths.data_dir() / "auth_token.json").read_text(encoding="utf-8"))
            return data.get(name) or ""
        except (OSError, ValueError):
            return ""

    def copy_password(self):
        password = self.password_text.get()
        if password and password != "—":
            self.root.clipboard_clear()
            self.root.clipboard_append(password)

    def quit_app(self):
        self._append_system_line("Shutting down...")
        threading.Thread(target=self._quit_worker, daemon=True).start()

    def _quit_worker(self):
        self.pm.shutdown()
        if self.tray_icon:
            self.tray_icon.stop()
        self.root.after(0, self.root.destroy)

    # -------------------- log handling --------------------
    def _on_log_line(self, stream_name, line):
        self.log_queue.put((stream_name, line))

    def _on_logs_cleared(self):
        # called from a worker thread; queue a sentinel handled on the Tk main thread
        self.log_queue.put(("__clear__", None))

    def _append_system_line(self, text):
        self.log_queue.put(("server" if self.current_stream.get() == "server" else "ngrok", f"* {text}"))

    def _poll_log_queue(self):
        try:
            while True:
                stream_name, line = self.log_queue.get_nowait()
                if stream_name == "__clear__":
                    self._clear_all_logs()
                    continue
                buf = self.log_buffers[stream_name]
                buf.append(line)
                if len(buf) > 20000:
                    del buf[: len(buf) - 20000]
                if self.current_stream.get() == stream_name:
                    self._append_log_line(line)
        except Empty:
            pass
        self.root.after(150, self._poll_log_queue)

    def _clear_all_logs(self):
        self.log_buffers["server"].clear()
        self.log_buffers["ngrok"].clear()
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self._reset_blocks()

        self.log_text.configure(state="disabled")

    def _segments(self, line):
        if line.startswith("  | "):
            return [("  \u258f ", "gutter"), (line[4:], "code")]
        if line.startswith("[auth]"):
            return [(" AUTH ", "auth_badge"), ("  ", None), (line[7:], "auth_text")]
        if line.startswith("[payload]"):

            return [("  \u25c6 payload", "payload_head"), (line[9:], "payload_meta")]
        if line.startswith("[run] "):
            body = line[6:]
            match = _RUN_RE.match(body)
            label = _VERB_LABELS.get(match.group("verb").lower(), "RUN") if match else "RUN"
            segs = [(f" {label.center(5)} ", "run_badge"), ("  ", None)]
            if match:
                segs.append((match.group("ws") or "", "ws"))
                segs.append((match.group("verb"), "verb"))
                segs.append((match.group("rest"), "args"))
            else:
                segs.append((body, "args"))
            return segs
        match = _ACCESS_RE.match(line)
        if match:
            status = int(match.group("status"))
            status_tag = "ok" if status < 400 else ("warn" if status < 500 else "err")
            return [
                ("INFO ", "ok"),
                (match.group("ip") + "  ", "dim"),
                (match.group("method") + " ", "method"),
                (match.group("path") + "  ", "args"),
                (match.group("status"), status_tag),
                (match.group("tail"), "dim"),
            ]
        stripped = line.rstrip()
        if len(stripped) > 4 and stripped[0] in "+\u256d\u250c\u2570\u2514" and stripped[-1] in "+\u256e\u2510\u256f\u2518":
            return [(stripped, "box")]
        if len(stripped) > 1 and stripped[0] in "|\u2502\u2503" and stripped[-1] in "|\u2502\u2503":
            inner = stripped[1:-1]

            if not inner.strip():
                return [(stripped, "box")]
            if any(ch in inner for ch in "\u2580\u2584\u2588"):
                tag = "banner"
            elif "FastMCP" in inner or "Cody MCP" in inner:
                tag = "verb"
            elif "Update available" in inner or "pip install" in inner:
                tag = "warn"
            elif "http" in inner:
                tag = "method"
            else:
                tag = "args"
            return [(stripped[0], "box"), (inner, tag), (stripped[-1], "box")]
        if line.startswith("---"):
            return [(line, "dim")]

        if line.startswith("*"):
            return [(line, "accent")]
        upper = line.lstrip().upper()
        if upper.startswith(("ERROR", "ERR ", "TRACEBACK", "CRITICAL", "EXCEPTION")) or "Traceback" in line:
            return [(line, "err")]
        if upper.startswith(("WARNING", "WARN")):
            return [(line, "warn")]
        if upper.startswith("INFO"):
            head, _, rest = line.partition(":")
            return [(head + ":", "ok"), (rest, "dim")]
        if upper.startswith("DEBUG"):
            return [(line, "dim")]
        return [(line, None)]

    def _reset_blocks(self):
        for n in range(1, self._block_count + 1):
            for prefix in ("blk", "hdr", "arr"):
                self.log_text.tag_delete(f"{prefix}{n}")
        self._block_count = 0
        self._open_block = None

    def _toggle_block(self, event):
        widget = self.log_text
        n = next((int(t[3:]) for t in widget.tag_names("current") if t.startswith("hdr")), None)
        if n is None:
            return "break"
        tag = f"blk{n}"
        hidden = str(widget.tag_cget(tag, "elide")).lower() in ("1", "true")
        widget.tag_configure(tag, elide=not hidden)
        ranges = widget.tag_ranges(f"arr{n}")
        if ranges:
            start, end = ranges[0], ranges[1]
            tags = tuple(widget.tag_names(start))
            widget.configure(state="normal")
            widget.delete(start, end)
            widget.insert(start, "  \u25bc " if hidden else "  \u25b6 ", tags)
            widget.configure(state="disabled")
        return "break"

    def _insert_line(self, line):
        widget = self.log_text
        if _ACCESS_RE.match(line) and widget.index("end-1c") != "1.0":
            widget.insert("end", "\n")
        if line.startswith("[payload]"):
            self._block_count += 1
            n = self._block_count
            self._open_block = n
            widget.tag_configure(f"blk{n}", elide=True)
            head = ("payload_head", "toggle", f"hdr{n}")
            widget.insert("end", "  \u25b6 ", head + (f"arr{n}",))
            widget.insert("end", "payload", head)
            widget.insert("end", line[9:] + "  (click to show)", ("payload_meta", "toggle", f"hdr{n}"))
            widget.insert("end", "\n")
            return
        block_tag = None
        if line.startswith("  | ") and self._open_block:
            block_tag = f"blk{self._open_block}"
        else:
            self._open_block = None
        for text, tag in self._segments(line):
            if text:
                tags = ((tag,) if tag else ()) + ((block_tag,) if block_tag else ())
                widget.insert("end", text, tags)
        widget.insert("end", "\n", (block_tag,) if block_tag else ())

    def _append_log_line(self, line):
        self.log_text.configure(state="normal")
        self._insert_line(line)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _refresh_log_view(self):
        stream = self.current_stream.get()
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self._reset_blocks()
        for line in self.log_buffers[stream]:

            self._insert_line(line)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # -------------------- status polling --------------------
    def _poll_status(self):
        running = self.pm.running
        self._set_running_ui(running)

        current = self.ngrok_url_text.get()
        already_have_url = running and current.startswith("ngrok URL: http")

        if running and not already_have_url:
            url = self.pm.get_ngrok_url()
            self.ngrok_url_text.set(f"ngrok URL: {url}" if url else "ngrok URL: waiting for tunnel...")
        elif not running:
            self.ngrok_url_text.set("ngrok URL: —")

        # once we have the URL, poll rarely (just to notice a stop/crash);
        # otherwise poll frequently while waiting for the tunnel to come up
        self.password_text.set((self._read_credential("password") or "—") if running else "—")

        next_delay = 15000 if already_have_url else 2000
        self.root.after(next_delay, self._poll_status)

    def _set_running_ui(self, running):
        if running:
            self.status_text.set("Running")
            self._draw_dot(ACCENT)
            self.start_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
            self.restart_btn.configure(state="normal")
        else:
            self.status_text.set("Stopped")
            self._draw_dot(RED)
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.restart_btn.configure(state="disabled")

    def run(self):
        self.root.mainloop()


def main():
    app = App()
    # auto-start the server when the GUI itself launches (--no-autostart skips it,
    # e.g. for a quick smoke test of a fresh build)
    if "--no-autostart" not in sys.argv[1:]:
        app.on_start()
    app.run()


if __name__ == "__main__":
    main()
