"""
ShrinkZip - the desktop app around shrinkzip.py.

Open it with a double-click, or (after "Install") right-click in Explorer:
    a .zip/.rar  ->  ShrinkZip: Extract here / Extract to... /
                     Extract here and delete the archive (saves space)
    a folder     ->  ShrinkZip: Compress to .zip / Compress to .zip, keep the originals

Extracting keeps the archive unless "Save space" is switched on (in the window, remembered)
or the "delete the archive" entry is used. In the window, "Keep the originals" does the
same for compressing.

Unfinished jobs continue by themselves the next time Windows starts.

Command line (what the right-click menu runs):
    ShrinkZip.exe [PATH ...]            .zip -> extract here, folder -> compress
    ShrinkZip.exe --unzip-to PATH       ask where to extract
    ShrinkZip.exe --unzip-save PATH     extract, using up the archive (saves space)
    ShrinkZip.exe --zip-keep PATH       compress, keep the originals
    ShrinkZip.exe --resume              continue unfinished jobs (used at Windows start)
    ShrinkZip.exe --install | --uninstall
"""
import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import winreg
except ImportError:          # not Windows: the window works, Windows integration doesn't
    winreg = None

import shrinkrar
import shrinkzip as core

APP = "ShrinkZip"
EXE_NAME = "ShrinkZip.exe"
FROZEN = getattr(sys, "frozen", False)

# --- where things live (a sandbox can be set for tests) ---------------------------
SANDBOX = os.environ.get("SHRINKZIP_TEST_SANDBOX")
_LOCAL = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
HOME = os.path.join(SANDBOX, "home") if SANDBOX else os.path.join(_LOCAL, APP)
INSTALL_DIR = (os.path.join(SANDBOX, "install") if SANDBOX
               else os.path.join(_LOCAL, "Programs", APP))
START_MENU = (os.path.join(SANDBOX, "startmenu") if SANDBOX else
              os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"))
REG_PREFIX = "Software\\ShrinkZipTest\\" if SANDBOX else ""
JOBS_FILE = os.path.join(HOME, "jobs.json")
SETTINGS_FILE = os.path.join(HOME, "settings.json")
INBOX = os.path.join(HOME, "inbox")
APP_LOCK = os.path.join(HOME, "app.lock")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ShrinkZip"
ZIP_SHELL = r"Software\Classes\SystemFileAssociations\.zip\shell"
RAR_SHELL = r"Software\Classes\SystemFileAssociations\.rar\shell"
DIR_SHELL = r"Software\Classes\Directory\shell"
MENU = [  # (shell key, verb, label, flag)
    (ZIP_SHELL, "ShrinkZip.1here", "ShrinkZip: Extract here", "--unzip"),
    (ZIP_SHELL, "ShrinkZip.2to", "ShrinkZip: Extract to...", "--unzip-to"),
    (ZIP_SHELL, "ShrinkZip.3save", "ShrinkZip: Extract here and delete the zip (saves space)",
     "--unzip-save"),
    (RAR_SHELL, "ShrinkZip.1here", "ShrinkZip: Extract here", "--unzip"),
    (RAR_SHELL, "ShrinkZip.2to", "ShrinkZip: Extract to...", "--unzip-to"),
    (RAR_SHELL, "ShrinkZip.3save", "ShrinkZip: Extract here and delete the archive (saves space)",
     "--unzip-save"),
    (DIR_SHELL, "ShrinkZip.zip", "ShrinkZip: Compress to .zip (saves space)", "--zip"),
    (DIR_SHELL, "ShrinkZip.zipkeep", "ShrinkZip: Compress to .zip, keep the originals",
     "--zip-keep"),
]
RETIRED_MENU = [(ZIP_SHELL, "ShrinkZip.3keep"), (RAR_SHELL, "ShrinkZip.3keep")]  # older versions

LEVELS = {6: "Normal compression", 0: "No compression (fastest, for videos/photos)"}

TEST_AUTO = os.environ.get("SHRINKZIP_TEST_AUTO") == "1"     # tests: say yes, close when idle
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def resource(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


# --- small persistent files ----------------------------------------------------------

_files_lock = threading.Lock()


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    core.write_atomic(path, json.dumps(obj, indent=1, ensure_ascii=False))


def settings():
    s = {"auto_resume": True, "extract_mode": "beside", "extract_folder": "",
         "extract_save_space": False, "compress_keep": False}
    s.update(read_json(SETTINGS_FILE, {}))
    return s


def save_setting(key, value):
    s = settings()
    s[key] = value
    write_json(SETTINGS_FILE, s)


# --- the list of unfinished jobs (for auto-resume) -------------------------------------

def sidecars(job):
    """The progress files whose existence means the job isn't finished."""
    a = job["archive"]
    if job["kind"] == "zip":
        return [a + core.ZIP_JOURNAL_SUFFIX]
    return [a + core.UNZIP_STATE_SUFFIX, a + shrinkrar.STATE_SUFFIX]


def is_unfinished(job):
    return any(os.path.exists(p) for p in sidecars(job))


def load_jobs():
    return [j for j in read_json(JOBS_FILE, []) if isinstance(j, dict) and "archive" in j]


def remember_job(kind, archive):
    with _files_lock:
        jobs = load_jobs()
        if not any(j["kind"] == kind and core.norm(j["archive"]) == core.norm(archive)
                   for j in jobs):
            jobs.append({"kind": kind, "archive": archive})
            write_json(JOBS_FILE, jobs)
    update_autostart()


def prune_jobs():
    """Forget jobs that are finished. A job whose drive is not connected is kept."""
    with _files_lock:
        jobs = load_jobs()
        keep = [j for j in jobs if is_unfinished(j)
                or not os.path.isdir(os.path.dirname(j["archive"]))]
        if keep != jobs:
            write_json(JOBS_FILE, keep)
    update_autostart()


def unfinished_jobs():
    return [j for j in load_jobs() if is_unfinished(j)]


# --- Windows integration (registry, Start menu) ---------------------------------------

def reg_set(path, values):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, REG_PREFIX + path, 0,
                            winreg.KEY_SET_VALUE) as k:
        for name, val in values.items():
            kind = winreg.REG_DWORD if isinstance(val, int) else winreg.REG_SZ
            winreg.SetValueEx(k, name, 0, kind, val)


def reg_get(path, name=""):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PREFIX + path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def reg_delete_value(path, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PREFIX + path, 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


def reg_delete_tree(path):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PREFIX + path, 0,
                            winreg.KEY_READ) as k:
            subs = []
            while True:
                try:
                    subs.append(winreg.EnumKey(k, len(subs)))
                except OSError:
                    break
        for sub in subs:
            reg_delete_tree(path + "\\" + sub)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_PREFIX + path)
    except OSError:
        pass


def app_command():
    """(program, leading args) that start this app; the installed copy if there is one."""
    installed = os.path.join(INSTALL_DIR, EXE_NAME)
    if os.path.exists(installed):
        return installed, ""
    if FROZEN:
        return sys.executable, ""
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return (pyw if os.path.exists(pyw) else sys.executable), f'"{os.path.abspath(__file__)}"'


def command_line(*extra):
    prog, args = app_command()
    return " ".join(p for p in (f'"{prog}"', args, *extra) if p)


def update_autostart():
    if winreg is None:
        return
    if settings()["auto_resume"] and load_jobs():
        reg_set(RUN_KEY, {APP: command_line("--resume")})
    else:
        reg_delete_value(RUN_KEY, APP)


def is_installed():
    return winreg is not None and reg_get(f"{ZIP_SHELL}\\{MENU[0][1]}\\command") is not None


def shell_changed():
    try:
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)   # assoc. changed
    except Exception:
        pass


def install():
    if winreg is None:
        raise core.Abort("Installing is only available on Windows.")
    os.makedirs(INSTALL_DIR, exist_ok=True)
    if FROZEN:
        target = os.path.join(INSTALL_DIR, EXE_NAME)
        if core.norm(sys.executable) != core.norm(target):
            shutil.copy2(sys.executable, target)
            # an UnRAR.exe shipped next to ShrinkZip.exe (for PCs without WinRAR) comes too
            unrar = os.path.join(os.path.dirname(sys.executable), "UnRAR.exe")
            if os.path.isfile(unrar):
                shutil.copy2(unrar, os.path.join(INSTALL_DIR, "UnRAR.exe"))
        icon = target
    else:
        icon = ""
    for shell, verb in RETIRED_MENU:
        reg_delete_tree(f"{shell}\\{verb}")
    for shell, verb, label, flag in MENU:
        reg_set(f"{shell}\\{verb}", {"MUIVerb": label, "Icon": icon})
        reg_set(f"{shell}\\{verb}\\command", {"": command_line(flag, '"%1"')})
    prog, args = app_command()
    reg_set(UNINSTALL_KEY, {
        "DisplayName": APP, "DisplayVersion": core.VERSION, "Publisher": APP,
        "DisplayIcon": icon or prog, "InstallLocation": INSTALL_DIR,
        "UninstallString": command_line("--uninstall"), "NoModify": 1, "NoRepair": 1,
        "EstimatedSize": int(os.path.getsize(prog) // 1024) if FROZEN else 100,
    })
    os.makedirs(START_MENU, exist_ok=True)
    make_shortcut(os.path.join(START_MENU, f"{APP}.lnk"), prog, args)
    shell_changed()
    update_autostart()


def make_shortcut(lnk, target, args=""):
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:SZ_LNK);"
          "$s.TargetPath=$env:SZ_TARGET;$s.Arguments=$env:SZ_ARGS;"
          "$s.WorkingDirectory=$env:SZ_DIR;$s.Description='ShrinkZip';$s.Save()")
    env = dict(os.environ, SZ_LNK=lnk, SZ_TARGET=target, SZ_ARGS=args,
               SZ_DIR=os.path.dirname(target))
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                   creationflags=NO_WINDOW, check=True, timeout=60, capture_output=True)


def uninstall():
    """Remove menu entries, autostart, shortcut and the installed copy.
    Returns True if the installed copy is deleted only after this app exits."""
    if winreg is None:
        return False
    for shell, verb in [m[:2] for m in MENU] + RETIRED_MENU:
        reg_delete_tree(f"{shell}\\{verb}")
    reg_delete_tree(UNINSTALL_KEY)
    reg_delete_value(RUN_KEY, APP)
    try:
        os.remove(os.path.join(START_MENU, f"{APP}.lnk"))
    except OSError:
        pass
    shell_changed()
    later = False
    if os.path.isdir(INSTALL_DIR):
        if FROZEN and core.norm(sys.executable).startswith(core.norm(INSTALL_DIR)):
            subprocess.Popen(f'cmd /c ping 127.0.0.1 -n 3 >nul & rmdir /s /q "{INSTALL_DIR}"',
                             creationflags=NO_WINDOW | 0x00000008)     # DETACHED_PROCESS
            later = True
        else:
            shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    if not unfinished_jobs():             # nothing to resume: remove settings too
        shutil.rmtree(HOME, ignore_errors=True)
    return later


# --- one window at a time ------------------------------------------------------------
#  The first copy holds an OS lock. Later copies (e.g. right-clicking several zips)
#  drop their jobs into an inbox folder for the first copy and exit.

class AppLock:
    def __init__(self):
        self.fh = None

    def acquire(self):
        os.makedirs(HOME, exist_ok=True)
        fh = open(APP_LOCK, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self.fh = fh
        return True


def post_to_inbox(request):
    os.makedirs(INBOX, exist_ok=True)
    name = f"{time.time():.6f}-{os.getpid()}.json"
    write_json(os.path.join(INBOX, name), request)


def take_inbox():
    out = []
    try:
        names = sorted(os.listdir(INBOX))
    except OSError:
        return out
    for name in names:
        path = os.path.join(INBOX, name)
        if not name.endswith(".json"):
            continue
        req = read_json(path, None)
        try:
            age = time.time() - os.path.getmtime(path)
            os.remove(path)
        except OSError:
            continue
        if req is not None and age < 120:           # ignore stale requests
            out.append(req)
    return out


# --- jobs ----------------------------------------------------------------------------

def jobs_for_paths(paths, mode="auto", into=None, level=6):
    jobs = []
    for p in paths:
        p = os.path.abspath(p)
        if mode in ("zip", "zip-keep") or (mode == "auto" and os.path.isdir(p)):
            archive = os.path.normpath(p) + ".zip"
            jobs.append({"kind": "zip", "archive": archive, "sources": [p], "level": level,
                         "keep": mode == "zip-keep"})
        elif mode == "auto" and os.path.exists(p + core.ZIP_JOURNAL_SUFFIX):
            jobs.append({"kind": "zip", "archive": p, "sources": []})
        else:                                   # .zip or .rar (any part of a split RAR)
            # the archive is kept, unless asked to use it up to save space
            jobs.append({"kind": "unzip", "archive": shrinkrar.canonical(p), "into": into,
                         "keep": mode != "unzip-save"})
    return jobs


def run_job(job):
    kind, archive = job["kind"], job["archive"]
    ns = argparse.Namespace
    if kind == "restore":
        with core.JobLock(archive):
            return core.cmd_restore(ns(archive=archive))
    remember_job(kind, archive)
    with core.JobLock(archive):
        if kind == "unzip":
            return core.cmd_unzip(ns(archive=archive, dest=None, into=job.get("into"),
                                     keep=job.get("keep", False), overwrite=False,
                                     yes=job.get("yes", False), force=False))
        return core.cmd_zip(ns(archive=archive, sources=job.get("sources", []),
                               keep=job.get("keep", False), level=job.get("level", 6),
                               yes=job.get("yes", False), force=False))


def describe(job):
    name = os.path.basename(job["archive"])
    if job["kind"] == "zip":
        return f"Zipping into {name}"
    if job["kind"] == "restore":
        return f"Restoring {name}"
    return f"Extracting {name}"


def shorten(text, n):
    return text if len(text) <= n else "..." + text[-(n - 3):]


# --- look & feel ---------------------------------------------------------------------

try:
    import sv_ttk                 # Windows 11 "Sun Valley" theme for ttk
except ImportError:
    sv_ttk = None

TEST_DIALOGS = os.environ.get("SHRINKZIP_TEST_DIALOGS", "")   # tests: screenshot dialogs here


def windows_dark():
    forced = os.environ.get("SHRINKZIP_TEST_THEME")
    if forced:
        return forced == "dark"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def work_area(win):
    """(top, bottom) of the window's monitor, without the taskbar."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class MonitorInfo(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                            ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
            u32 = ctypes.windll.user32
            u32.MonitorFromWindow.restype = wintypes.HANDLE
            mon = u32.MonitorFromWindow(wintypes.HWND(u32.GetParent(win.winfo_id())), 2)
            info = MonitorInfo(ctypes.sizeof(MonitorInfo))
            if mon and u32.GetMonitorInfoW(wintypes.HANDLE(mon), ctypes.byref(info)):
                return info.rcWork.top, info.rcWork.bottom   # 2 = the nearest monitor
        except Exception:
            pass
    return 0, win.winfo_screenheight()


def dark_title_bar(win, dark):
    """Match the window's title bar to the theme (Windows 10 2004+ / 11)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                break
    except Exception:
        pass


class Theme:
    def __init__(self, root):
        self.dark = windows_dark()
        if sv_ttk is not None:
            sv_ttk.set_theme("dark" if self.dark else "light")
        d = self.dark
        st = ttk.Style()
        # the window uses the theme's own background, so everything else matches it
        self.bg = st.lookup(".", "background") or ("#1c1c1c" if d else "#fafafa")
        self.card = "#2b2b2b" if d else "#ffffff"
        self.border = "#3a3a3a" if d else "#e5e5e5"
        self.text = "#ffffff" if d else "#1a1a1a"
        self.muted = "#a8a8a8" if d else "#616161"
        self.accent = "#4cc2ff" if d else "#005fb8"
        self.success = "#6ccb5f" if d else "#0f7b0f"
        self.warning = "#fce100" if d else "#9d5d00"
        self.error = "#ff99a4" if d else "#c42b1c"
        self.warn_bg = "#433519" if d else "#fff4ce"
        f = "Segoe UI"
        self.f_title = (f + " Semibold", 20)
        self.f_sub = (f + " Semibold", 13)
        self.f_body = (f, 10)
        self.f_strong = (f + " Semibold", 10)
        self.f_small = (f, 9)
        self.f_big = (f + " Semibold", 26)
        root.configure(background=self.bg)
        st.configure("TLabel", font=self.f_body)
        st.configure("Panel.TFrame", background=self.card)
        for name in ("Panel.TLabel", "Panel.TRadiobutton", "Panel.TCheckbutton",
                     "Panel.Switch.TCheckbutton"):
            st.configure(name, background=self.card, foreground=self.text, font=self.f_body)
        st.configure("Title.TLabel", font=self.f_title)
        st.configure("Muted.TLabel", foreground=self.muted)
        st.configure("PanelTitle.TLabel", background=self.card, font=self.f_sub)
        st.configure("PanelMuted.TLabel", background=self.card, foreground=self.muted,
                     font=self.f_small)
        st.configure("PanelStrong.TLabel", background=self.card, font=self.f_strong)
        st.configure("Big.TLabel", background=self.card, font=self.f_big,
                     foreground=self.accent)
        st.configure("Section.TLabel", font=self.f_strong, foreground=self.muted)
        st.configure("TButton", font=self.f_body)
        st.configure("Accent.TButton", font=self.f_strong)
        st.configure("Link.TLabel", foreground=self.accent, font=self.f_small)


def paint_panel_labels(widget, theme):
    """Sun Valley ignores a ttk label's style background, but honours one set on the
    label itself: give every label inside a panel the panel colour."""
    for w in widget.winfo_children():
        if isinstance(w, ttk.Label) and str(w.cget("style")).startswith(("Panel", "Big")):
            w.configure(background=theme.card)
            if str(w.cget("style")).startswith("Big"):
                w.configure(foreground=theme.accent)
        paint_panel_labels(w, theme)


def card(parent, theme, **pack):
    """A white (or dark grey) panel with a thin border, like Windows 11 Settings."""
    outer = tk.Frame(parent, background=theme.border, highlightthickness=0, bd=0)
    outer.pack(fill="x", **pack)
    inner = ttk.Frame(outer, style="Panel.TFrame", padding=(18, 12))
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    return outer, inner


def detail_rows(parent, theme, rows, warnings, width, compact=False):
    """'Label  value' rows, then each warning in a yellow box, packed into `parent`.
    Compact (in the main window, where height is scarce) packs them tighter."""
    if rows:
        grid = ttk.Frame(parent, style="Panel.TFrame")
        grid.pack(fill="x", pady=(8 if compact else 14, 0))
        for r, (label, value) in enumerate(rows):
            ttk.Label(grid, text=label, style="PanelMuted.TLabel").grid(
                row=r, column=0, sticky="nw", padx=(0, 14), pady=1 if compact else 3)
            ttk.Label(grid, text=value, style="Panel.TLabel", wraplength=width - 120,
                      justify="left").grid(row=r, column=1, sticky="w", pady=1 if compact else 3)
    for w in warnings:
        box = tk.Frame(parent, background=theme.warn_bg)
        box.pack(fill="x", pady=(8 if compact else 12, 0))
        tk.Label(box, text=w, background=theme.warn_bg, foreground=theme.text,
                 font=theme.f_small, wraplength=width - 20, justify="left", padx=12,
                 pady=10).pack(anchor="w")


class Dialog:
    """A themed, modal message box: icon, title, text or rows, buttons."""
    ICONS = {"success": ("\u2713", "success"), "error": ("\u2715", "error"),
             "warning": ("!", "warning"), "info": ("i", "accent"), "question": ("?", "accent")}

    def __init__(self, app, kind, title, message="", rows=(), warnings=(), buttons=(("OK", True),),
                 width=520):
        self.app, self.value = app, None
        th = app.theme
        self.top = top = tk.Toplevel(app.root)
        top.withdraw()
        top.title(APP)
        top.configure(background=th.card)
        top.resizable(False, False)
        top.transient(app.root)
        try:
            top.iconbitmap(resource("shrinkzip.ico"))
        except tk.TclError:
            pass
        body = ttk.Frame(top, style="Panel.TFrame", padding=(24, 22, 24, 10))
        body.pack(fill="both", expand=True)
        head = ttk.Frame(body, style="Panel.TFrame")
        head.pack(fill="x")
        sym, color = self.ICONS.get(kind, self.ICONS["info"])
        cv = tk.Canvas(head, width=40, height=40, background=th.card, highlightthickness=0)
        cv.create_oval(2, 2, 38, 38, fill=getattr(th, color), outline="")
        cv.create_text(20, 20, text=sym, fill=th.card, font=("Segoe UI Semibold", 16))
        cv.pack(side="left")
        ttk.Label(head, text=title, style="PanelTitle.TLabel", wraplength=width - 90,
                  justify="left").pack(side="left", padx=(14, 0))
        if message:
            ttk.Label(body, text=friendly(message), style="Panel.TLabel", wraplength=width - 50,
                      justify="left").pack(anchor="w", pady=(14, 0))
        detail_rows(body, th, rows, warnings, width - 50)
        foot = tk.Frame(top, background=th.bg)
        foot.pack(fill="x")
        bar = ttk.Frame(foot, padding=(24, 14))
        bar.pack(fill="x")
        self.default = None
        for label, value in reversed(buttons):
            accent = value is True or (self.default is None and value == buttons[-1][1])
            b = ttk.Button(bar, text=label, style="Accent.TButton" if accent else "TButton",
                           command=lambda v=value: self.choose(v), width=max(10, len(label) + 2))
            b.pack(side="right", padx=(8, 0))
            if accent and self.default is None:
                self.default = value
                b.focus_set()
        paint_panel_labels(top, th)
        top.bind("<Return>", lambda e: self.choose(self.default))
        top.bind("<Escape>", lambda e: self.choose(buttons[0][1] if len(buttons) > 1 else
                                                   self.default))
        top.protocol("WM_DELETE_WINDOW", lambda: self.choose(
            buttons[0][1] if len(buttons) > 1 else self.default))
        top.update_idletasks()
        w = max(width, top.winfo_reqwidth())
        h = top.winfo_reqheight()
        rx, ry = app.root.winfo_rootx(), app.root.winfo_rooty()
        rw, rh = app.root.winfo_width(), app.root.winfo_height()
        if rw < 50:                              # main window not shown yet
            rx, ry = top.winfo_screenwidth() // 2 - w // 2, top.winfo_screenheight() // 3
            rw = rh = 0
        top.geometry(f"{w}x{h}+{max(0, rx + (rw - w) // 2)}+{max(0, ry + (rh - h) // 3)}")
        top.deiconify()
        dark_title_bar(top, th.dark)
        top.lift()
        top.grab_set()
        if TEST_DIALOGS:                         # tests: screenshot, then press the default
            top.after(1200, lambda: (app.grab(top, kind), self.choose(self.default)))
        app.root.wait_window(top)

    def choose(self, value):
        self.value = value
        try:
            self.top.grab_release()
        except tk.TclError:
            pass
        self.top.destroy()


def short_path(p, n=58):
    """C:\\Users\\me\\...\\Games\\Onimusha  - keep the start and the end of long paths."""
    if len(p) <= n:
        return p
    drive, rest = os.path.splitdrive(p)
    parts = [x for x in rest.split(os.sep) if x]
    tail = parts[-2:] if len(parts) >= 2 else parts
    head = parts[:2] if len(parts) > 4 else parts[:1]
    out = os.sep.join([drive] + head + ["\u2026"] + tail)
    return out if len(out) < len(p) else p


_PATH = re.compile(r"[A-Za-z]:\\[^'\"\n]*?(?=\s{2}\(|'|\"|$|\.\s|\.$|,\s)")


def friendly(text):
    """Shorten long paths and soften the engine's capitals for the window."""
    text = _PATH.sub(lambda m: short_path(m.group(0)), text)
    return (text.replace("CUT DOWN as files come out", "used up as files come out")
                .replace("each ORIGINAL FILE IS DELETED", "each original file is deleted"))


def split_rows(lines):
    """Engine lines like 'Archive : ...' -> (rows, warnings)."""
    rows, warnings = [], []
    for line in lines:
        label, sep, value = line.partition(" : ")
        label = label.strip()
        if label.upper() == "WARNING":
            warnings.append(friendly(value.strip()))
        elif sep and len(label) <= 10:
            value = friendly(value.strip())
            rows.append((label, value[:1].upper() + value[1:]))
        else:
            rows.append(("", friendly(line.strip())))
    return rows, warnings


class Replan(BaseException):
    """An option was changed while a job waited for Start: run `job` instead.
    Raised before the engine has written anything, so nothing needs undoing."""

    def __init__(self, job):
        super().__init__(job)
        self.job = job


class GuiUI:
    """Connects the shrinkzip engine (running in a worker thread) to the window."""
    progress_interval = 0.15
    confirm_keep = True          # the window shows every new job and waits for Start

    def __init__(self, app):
        self.app = app

    def message(self, text):
        self.app.q.put(("log", text))

    def confirm(self, lines, question):
        """Show the plan in the window and wait for Start or Cancel."""
        for line in lines:
            self.message(line)
        if TEST_AUTO and not TEST_DIALOGS:
            return True
        box, ev = {}, threading.Event()
        self.app.q.put(("confirm", lines, question, box, ev))
        ev.wait()
        if "replan" in box:
            raise Replan(box["replan"])
        return box.get("ok", False)

    def progress(self, p):
        self.app.q.put(("progress", {"pct": p.percent, "done": p.done, "files": p.files,
                                     "rate": p.rate, "note": p.note, "name": p.name}))

    def progress_done(self):
        pass

    def should_stop(self):
        return self.app.stop_flag.is_set()

    def critical(self, on):
        self.app.q.put(("critical", on))


# --- the window ----------------------------------------------------------------------

class App:
    def __init__(self, root, jobs, resume):
        self.root = root
        self.q = queue.Queue()
        self.stop_flag = threading.Event()
        self.worker = None
        self.pending = []
        self.closing = False
        self.dead = False
        self.critical = False          # a huge file is being unpacked in one go
        self.errors = 0
        self.result = None
        self.unfinished = []
        self.current_job = None
        self.review = None             # the job waiting for Start: {"job", "box", "ev"}
        self.replanning = False        # an option changed; its new plan is on the way
        self.reset_run()
        core.ui = GuiUI(self)
        self.theme = Theme(root)
        self.build()
        self.refresh()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.poll)
        if jobs:
            root.after(200, lambda: self.start(jobs))
        elif (resume or self.unfinished) and not os.environ.get("SHRINKZIP_TEST_NO_RESUME"):
            root.after(200, self.resume_all)
        self.screenshots()
        if TEST_AUTO and not jobs and not (resume or self.unfinished) and not self.shots_left:
            root.after(1500, lambda: None if self.busy() else self.close_now())

    def reset_run(self):
        self.run_done, self.run_errors, self.run_cancelled, self.run_paused = [], 0, 0, False

    def close_now(self):
        if not self.dead:
            self.dead = True
            self.root.destroy()

    # ---- layout ----
    def build(self):
        r, th = self.root, None
        r.title(APP)
        try:
            r.iconbitmap(default=resource("shrinkzip.ico"))
        except tk.TclError:
            pass
        th = self.theme
        outer = ttk.Frame(r, padding=(22, 16, 22, 12))
        outer.pack(fill="both", expand=True)

        # header
        head = ttk.Frame(outer)
        head.pack(fill="x")
        try:
            self.logo = tk.PhotoImage(file=resource("shrinkzip.png"))
            if r.tk.call("tk", "scaling") < 1.5:
                self.logo = self.logo.subsample(1)
            tk.Label(head, image=self.logo, background=th.bg).pack(side="left", padx=(0, 14))
        except tk.TclError:
            pass
        titles = ttk.Frame(head)
        titles.pack(side="left", fill="x")
        ttk.Label(titles, text=APP, style="Title.TLabel").pack(anchor="w")
        ttk.Label(titles, text="Extract and create archives without needing double the disk "
                               "space. Stop any time, it picks up where it left off.",
                  style="Muted.TLabel", wraplength=560).pack(anchor="w")

        # two big actions
        acts = ttk.Frame(outer)
        acts.pack(fill="x", pady=(16, 0))
        acts.columnconfigure(0, weight=1, uniform="a")
        acts.columnconfigure(1, weight=1, uniform="a")
        s0 = settings()
        self.save_space = tk.BooleanVar(value=s0["extract_save_space"])
        self.keep_originals = tk.BooleanVar(value=s0["compress_keep"])
        self.btn_unzip = self.action(
            acts, 0, "Extract",
            ("A .zip or .rar file. The archive is kept. Low on disk space, or don't need "
             "the archive afterwards? Turn on Save space.",
             "A .zip or .rar file. Save space is on: the archive shrinks while your files "
             "come out and is deleted at the end."),
            "Choose archive...", self.pick_zip, self.save_space, "Save space",
            "extract_save_space", accent=True, switch=True)
        self.btn_zip = self.action(
            acts, 1, "Compress",
            ("A folder into a .zip. Each original is removed once it's safely inside.",
             "A folder into a .zip. The originals are kept, so this needs the full space."),
            "Choose folder...", self.pick_folder, self.keep_originals, "Keep the originals",
            "compress_keep")

        # progress (when idle with unfinished jobs, it lists them instead)
        ttk.Label(outer, text="Progress", style="Section.TLabel").pack(anchor="w", pady=(14, 5))
        _, box = card(outer, th)
        top = ttk.Frame(box, style="Panel.TFrame")
        top.pack(fill="x")
        left = ttk.Frame(top, style="Panel.TFrame")
        left.pack(side="left", fill="x", expand=True)
        self.job_title = tk.StringVar(value="Ready")
        ttk.Label(left, textvariable=self.job_title, style="PanelTitle.TLabel").pack(anchor="w")
        self.detail = tk.StringVar(value="Choose an archive or a folder above.")
        ttk.Label(left, textvariable=self.detail, style="PanelMuted.TLabel").pack(anchor="w",
                                                                                pady=(2, 0))
        self.pct = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.pct, style="Big.TLabel").pack(side="right")
        self.running_area = ttk.Frame(box, style="Panel.TFrame")
        self.running_area.pack(fill="x")
        self.bar = ttk.Progressbar(self.running_area, mode="determinate", maximum=100)
        self.bar.pack(fill="x", pady=(10, 6))
        self.current = tk.StringVar(value="")
        ttk.Label(self.running_area, textvariable=self.current,
                  style="PanelMuted.TLabel").pack(anchor="w")
        self.review_area = ttk.Frame(box, style="Panel.TFrame")   # filled by show_review()
        self.jobs_area = ttk.Frame(box, style="Panel.TFrame")
        self.tree = ttk.Treeview(self.jobs_area, columns=("what", "where"), show="headings",
                                 height=2, selectmode="browse")
        self.tree.heading("what", text="Job")
        self.tree.heading("where", text="Folder")
        self.tree.column("what", width=250, stretch=False)
        self.tree.column("where", width=380)
        self.tree.pack(fill="x", pady=(10, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())
        btns = ttk.Frame(box, style="Panel.TFrame")
        btns.pack(fill="x", pady=(10, 0))
        self.btn_open = ttk.Button(btns, text="Open folder", command=self.open_result,
                                   state="disabled")
        self.btn_pause = ttk.Button(btns, text="Pause", command=self.pause, state="disabled")
        self.btn_resume = ttk.Button(btns, text="Resume all", style="Accent.TButton",
                                     command=self.resume_all)
        self.btn_restore = ttk.Button(btns, text="Stop and restore the archive...",
                                      command=self.restore_selected)
        self.btn_start = ttk.Button(btns, text="Start", style="Accent.TButton", width=10,
                                    command=self.review_start)
        self.btn_cancel = ttk.Button(btns, text="Cancel", width=10, command=self.review_cancel)

        # settings
        ttk.Label(outer, text="Settings", style="Section.TLabel").pack(anchor="w", pady=(14, 5))
        _, opts = card(outer, th)
        opts.columnconfigure(1, weight=1)
        s = settings()
        ttk.Label(opts, text="Extract to", style="PanelStrong.TLabel").grid(
            row=0, column=0, sticky="nw", padx=(0, 18))
        self.dest_mode = tk.StringVar(value=s["extract_mode"])
        ttk.Radiobutton(opts, text="Same folder as the archive", variable=self.dest_mode,
                        value="beside", command=self.dest_changed, style="Panel.TRadiobutton"
                        ).grid(row=0, column=1, columnspan=2, sticky="w")
        row = ttk.Frame(opts, style="Panel.TFrame")
        row.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Radiobutton(row, text="This folder:", variable=self.dest_mode, value="folder",
                        command=self.dest_changed, style="Panel.TRadiobutton").pack(side="left")
        self.dest_folder = tk.StringVar(value=s["extract_folder"])
        self.dest_entry = ttk.Entry(row, textvariable=self.dest_folder)
        self.dest_entry.pack(side="left", fill="x", expand=True, padx=(8, 8))
        self.dest_entry.bind("<FocusIn>", lambda e: self.dest_mode.set("folder"))
        self.dest_entry.bind("<FocusOut>", lambda e: self.dest_changed())
        self.dest_entry.bind("<Return>", lambda e: self.dest_changed())
        ttk.Button(row, text="Browse...",
                   command=lambda: (self.browse_dest(), self.options_changed())).pack(side="left")
        ttk.Label(opts, text="Tip: a folder on the same drive as the archive saves the most "
                             "space.", style="PanelMuted.TLabel").grid(
            row=2, column=1, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Separator(opts).grid(row=3, column=0, columnspan=3, sticky="ew", pady=9)
        ttk.Label(opts, text="Compression", style="PanelStrong.TLabel").grid(
            row=4, column=0, sticky="w", padx=(0, 18))
        self.level = tk.StringVar(value=LEVELS[6])
        levels = ttk.Combobox(opts, textvariable=self.level, state="readonly", width=42,
                              values=(LEVELS[6], LEVELS[0]))
        levels.grid(row=4, column=1, columnspan=2, sticky="w")
        levels.bind("<<ComboboxSelected>>", lambda e: self.options_changed())
        ttk.Separator(opts).grid(row=5, column=0, columnspan=3, sticky="ew", pady=9)
        self.auto = tk.BooleanVar(value=settings()["auto_resume"])
        ttk.Checkbutton(opts, text="Continue unfinished jobs automatically when Windows starts",
                        variable=self.auto, command=self.toggle_auto,
                        style="Panel.Switch.TCheckbutton" if sv_ttk else "Panel.TCheckbutton").grid(
            row=6, column=0, columnspan=3, sticky="w")
        self.menu_on = tk.BooleanVar(value=is_installed())
        self.menu_switch = ttk.Checkbutton(
            opts, text="Show ShrinkZip in the right-click menu (installs it for you)",
            variable=self.menu_on, command=self.toggle_install,
            style="Panel.Switch.TCheckbutton" if sv_ttk else "Panel.TCheckbutton")
        self.menu_switch.grid(row=7, column=0, columnspan=3, sticky="w", pady=(8, 0))

        # details (log), hidden until asked for
        foot = ttk.Frame(outer)
        foot.pack(fill="x", pady=(10, 0))
        self.details_btn = ttk.Label(foot, text="Show details \u25be", style="Link.TLabel",
                                     cursor="hand2")
        self.details_btn.pack(side="left")
        self.details_btn.bind("<Button-1>", lambda e: self.toggle_details())
        lic = ttk.Label(foot, text="Licences", style="Link.TLabel", cursor="hand2")
        lic.pack(side="right")
        lic.bind("<Button-1>", lambda e: self.open_licences())
        ttk.Label(foot, text=f"Version {core.VERSION}  ·  MIT licence  · ",
                  style="Muted.TLabel", font=th.f_small).pack(side="right")
        self.logf = ttk.Frame(outer)
        self.log = tk.Text(self.logf, height=7, wrap="word", relief="flat", font=("Consolas", 9),
                           background=th.card, foreground=th.muted, insertbackground=th.text,
                           highlightthickness=1, highlightbackground=th.border, padx=8, pady=6,
                           state="disabled")
        sb = ttk.Scrollbar(self.logf, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

        paint_panel_labels(r, th)
        r.update_idletasks()
        w = max(760, r.winfo_reqwidth())
        h = r.winfo_reqheight()
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        r.minsize(w, 0)
        r.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2 - 40)}")
        dark_title_bar(r, th.dark)

    def action(self, parent, col, title, texts, button, command, var, label, setting,
               accent=False, switch=False):
        """An action card: title, a description that follows the option, the button and
        the option (a checkbox or a switch, remembered between runs)."""
        outer = tk.Frame(parent, background=self.theme.border)
        outer.grid(row=0, column=col, sticky="nsew", padx=(0, 8) if col == 0 else (8, 0))
        inner = ttk.Frame(outer, style="Panel.TFrame", padding=(18, 14))
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        ttk.Label(inner, text=title, style="PanelTitle.TLabel").pack(anchor="w")
        desc = tk.StringVar()

        def changed(*_):
            desc.set(texts[1] if var.get() else texts[0])
        changed()
        var.trace_add("write", changed)               # also when a job sets it (sync_options)
        ttk.Label(inner, textvariable=desc, style="PanelMuted.TLabel", wraplength=300,
                  justify="left").pack(anchor="w", pady=(4, 14), fill="x")
        row = ttk.Frame(inner, style="Panel.TFrame")
        row.pack(fill="x")
        b = ttk.Button(row, text=button, command=command,
                       style="Accent.TButton" if accent else "TButton")
        b.pack(side="left")
        ttk.Checkbutton(
            row, text=label, variable=var,
            style="Panel.Switch.TCheckbutton" if switch and sv_ttk else "Panel.TCheckbutton",
            command=lambda: (save_setting(setting, bool(var.get())), self.options_changed())
        ).pack(side="left", padx=(14, 0))
        return b

    def open_licences(self):
        """ShrinkZip's MIT licence and the licences of everything bundled with it."""
        path = resource("THIRD-PARTY-NOTICES.txt")
        if os.path.exists(path):
            os.startfile(path)
        else:
            self.info("The licence texts are in THIRD-PARTY-NOTICES.txt next to the program "
                      "and in the source code on GitHub.", title="Licences")

    def toggle_details(self):
        if self.logf.winfo_ismapped():
            self.logf.pack_forget()
            self.details_btn.configure(text="Show details \u25be")
        else:
            self.logf.pack(fill="both", expand=True, pady=(8, 0))
            self.details_btn.configure(text="Hide details \u25b4")
        self.fit_height()

    # ---- state ----
    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def refresh(self):
        self.unfinished = unfinished_jobs()
        self.tree.delete(*self.tree.get_children())
        for i, j in enumerate(self.unfinished):
            what = ("Extract " if j["kind"] == "unzip" else "Compress into ") + \
                os.path.basename(j["archive"])
            self.tree.insert("", "end", iid=str(i),
                             values=(what, short_path(os.path.dirname(j["archive"]), 50)))
        self.menu_on.set(is_installed())
        self.update_buttons()

    def update_buttons(self):
        b = self.busy()
        idle = "disabled" if b else "normal"
        # while a job waits for Start, choosing another archive or folder replaces it
        pick = "normal" if self.review or not b else "disabled"
        self.btn_unzip.configure(state=pick)
        self.btn_zip.configure(state=pick)
        self.menu_switch.configure(state=idle if winreg is not None else "disabled")
        self.btn_pause.configure(state="normal" if b and not self.stop_flag.is_set()
                                 and not self.critical else "disabled")
        self.btn_resume.configure(state="normal" if self.unfinished and not b else "disabled")
        sel = self.selected_job()
        self.btn_restore.configure(state="normal" if sel and sel["kind"] == "unzip" and not b
                                   else "disabled")
        self.btn_open.configure(state="normal" if self.result else "disabled")
        for w in (self.btn_start, self.btn_cancel):
            w.configure(state="normal" if self.review else "disabled")
        self.arrange(b)

    def arrange(self, busy):
        """The progress card shows the job waiting for Start, the running job, or
        (when idle) unfinished jobs."""
        show_jobs = bool(self.unfinished) and not busy
        for w in (self.btn_open, self.btn_pause, self.btn_resume, self.btn_restore,
                  self.btn_start, self.btn_cancel, self.review_area, self.running_area,
                  self.jobs_area):
            w.pack_forget()
        if self.review or self.replanning:
            self.review_area.pack(fill="x", before=self.btn_open.master)
            self.btn_start.pack(side="right")
            self.btn_cancel.pack(side="right", padx=(0, 8))
        elif show_jobs:
            self.jobs_area.pack(fill="x", before=self.btn_open.master)
            self.btn_resume.pack(side="left")
            self.btn_restore.pack(side="left", padx=(8, 0))
            if self.result:
                self.btn_open.pack(side="right")
            if not (self.run_paused or self.run_errors):
                n = len(self.unfinished)
                self.job_title.set(f"{n} unfinished job{'s' if n > 1 else ''}")
                self.detail.set("They continue exactly where they stopped.")
                self.pct.set("")
        else:
            self.running_area.pack(fill="x", before=self.btn_open.master)
            self.btn_open.pack(side="right")
            self.btn_pause.pack(side="right", padx=(0, 8))
        if self.root.winfo_ismapped():
            self.fit_height()

    def fit_height(self):
        """Make the window as tall as its content. If that runs it off the bottom of the
        screen (behind the taskbar), move it up."""
        r = self.root
        r.update_idletasks()
        h = r.winfo_reqheight()
        x, y = (int(v) for v in r.geometry().split("+")[1:3])   # the frame's corner
        title = max(0, r.winfo_rooty() - y)
        top, bottom = work_area(r)
        if y + title + h > bottom:
            y = max(top, bottom - title - h)
        r.geometry(f"{r.winfo_width()}x{h}+{x}+{y}")

    def selected_job(self):
        sel = self.tree.selection()
        if sel and int(sel[0]) < len(self.unfinished):
            return self.unfinished[int(sel[0])]
        return None

    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    # ---- dialogs ----
    def show_error(self, text, title="Something went wrong"):
        self.write_log("ERROR: " + text)
        if not TEST_AUTO or TEST_DIALOGS:
            Dialog(self, "error", title, text)

    def info(self, text, title="Done"):
        self.write_log(text.replace("\n\n", " "))
        if not TEST_AUTO or TEST_DIALOGS:
            Dialog(self, "info", title, text)

    def ask(self, kind, title, text, yes="Yes", no="No"):
        if TEST_AUTO and not TEST_DIALOGS:
            return True
        return Dialog(self, kind, title, text, buttons=((no, False), (yes, True))).value is True

    # ---- actions ----
    def level_value(self):
        return 0 if self.level.get() == LEVELS[0] else 6

    def save_dest(self):
        save_setting("extract_mode", self.dest_mode.get())
        save_setting("extract_folder", self.dest_folder.get().strip())

    def browse_dest(self):
        start = self.dest_folder.get().strip()
        path = filedialog.askdirectory(parent=self.root, title="Extract into which folder?",
                                       initialdir=start if os.path.isdir(start) else None)
        if path:
            self.dest_folder.set(os.path.normpath(path))
            self.dest_mode.set("folder")
            self.save_dest()

    def chosen_into(self):
        """The folder to extract into, None for 'same folder as the archive',
        or False if the user still has to pick one."""
        if self.dest_mode.get() != "folder":
            return None
        folder = self.dest_folder.get().strip().strip('"')
        if not folder:
            self.browse_dest()
            folder = self.dest_folder.get().strip()
            if not folder:
                return False
        if not os.path.isabs(folder):
            self.show_error(f"\"{folder}\" is not a full folder path, for example E:\\Extracted. "
                            f"Use Browse... to pick one.", title="Please choose a full folder path")
            return False
        self.save_dest()
        return os.path.normpath(folder)

    def pick_zip(self):
        into = self.chosen_into()
        if into is False:
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="Choose a .zip or .rar file (for a split RAR: any part)",
            filetypes=[("Zip and RAR archives", "*.zip;*.rar"), ("All files", "*.*")])
        if path:
            mode = "unzip-save" if self.save_space.get() else "unzip"
            self.load(jobs_for_paths([path], mode, into=into)[0])

    def pick_folder(self):
        path = filedialog.askdirectory(parent=self.root, title="Choose a folder to compress")
        if path:
            mode = "zip-keep" if self.keep_originals.get() else "zip"
            self.load(jobs_for_paths([path], mode, level=self.level_value())[0])

    def load(self, job):
        """A job chosen in the window. One already waiting for Start is replaced by it."""
        if self.review:
            self.answer(replan=job)
        else:
            self.start([job])

    # ---- the job waiting for Start ----
    #  The engine plans a job, then asks before it changes anything. The plan is shown
    #  in the progress card, and the rest of the window stays usable: changing an option
    #  plans the job again with it, and nothing happens until Start.

    def show_review(self, lines, question, box, ev):
        job = self.current_job
        self.review = {"job": job, "box": box, "ev": ev}
        for w in self.review_area.winfo_children():
            w.destroy()
        rows, warnings = split_rows(lines)
        width = max(500, self.review_area.master.winfo_width())     # the card's inside
        detail_rows(self.review_area, self.theme, rows, warnings, width, compact=True)
        paint_panel_labels(self.review_area, self.theme)
        if question == "Continue?":
            name = shorten(os.path.basename(job["archive"]), 50)
            self.job_title.set(("Ready to zip into " if job["kind"] == "zip"
                                else "Ready to extract ") + name)
            self.detail.set("Check the details below and change any option if you like, "
                            "then press Start.")
            self.btn_start.configure(text="Start")
        else:                                    # e.g. files with the same names exist
            self.job_title.set(question)
            self.detail.set("Or choose another folder under Settings.")
            self.btn_start.configure(text="Yes")
        self.pct.set("")
        self.sync_options(job)
        self.update_buttons()
        if TEST_DIALOGS:                         # tests: screenshot, then press Start
            self.root.after(1200, lambda: (self.grab(self.root, "review"),
                                           self.review_start()))

    def sync_options(self, job):
        """Show the job's own options (a right-click entry chooses them itself)."""
        if job["kind"] == "unzip":
            self.save_space.set(not job.get("keep", True))
            if job.get("into"):
                self.dest_folder.set(job["into"])
            self.dest_mode.set("folder" if job.get("into") else "beside")
        elif job["kind"] == "zip":
            self.keep_originals.set(bool(job.get("keep")))
            self.level.set(LEVELS[0] if job.get("level", 6) == 0 else LEVELS[6])

    def answer(self, **reply):
        """Reply to the engine: ok=True/False, or replan=job to plan that job instead."""
        r, self.review = self.review, None
        if r is None:
            return
        if reply.get("ok"):
            self.job_title.set(describe(r["job"]))
            self.pct.set("0%")
            self.detail.set("Preparing...")
        elif "replan" in reply:
            self.replanning = True               # keep the card as it is until then
            self.detail.set("Checking again with the new options...")
        r["box"].update(reply)
        r["ev"].set()
        self.update_buttons()

    def options_changed(self):
        """An option changed. If a job waits for Start, plan it again with the new
        option. Returns True if it did."""
        if not self.review:
            return False
        job = self.review["job"]
        if job["kind"] == "unzip":
            into = None
            if self.dest_mode.get() == "folder":
                into = self.dest_folder.get().strip().strip('"')
                if not os.path.isabs(into):
                    return False                 # not usable (yet); Start asks for one
                into = os.path.normpath(into)
            new = dict(job, keep=not self.save_space.get(), into=into)
        elif job["kind"] == "zip":
            new = dict(job, keep=bool(self.keep_originals.get()), level=self.level_value())
        else:
            return False
        if new == job:
            return False
        self.write_log("Options changed, planning again...")
        self.answer(replan=new)
        return True

    def dest_changed(self):
        self.save_dest()
        self.options_changed()

    def review_start(self):
        if not self.review:
            return
        if self.review["job"]["kind"] == "unzip" and self.chosen_into() is False:
            return                               # "This folder" has no usable folder yet
        if not self.options_changed():           # if it changed, the new plan shows first
            self.answer(ok=True)

    def review_cancel(self):
        self.answer(ok=False)

    def resume_all(self):
        jobs = [dict(j, yes=True) for j in unfinished_jobs()]
        if jobs:
            self.write_log(f"Continuing {len(jobs)} unfinished job(s)...")
            self.start(jobs)

    def restore_selected(self):
        job = self.selected_job()
        if job and self.ask("question", "Stop and restore the archive?",
                            f"Stop extracting {os.path.basename(job['archive'])} and turn the "
                            f"files that are still inside back into a normal archive?\n\nFiles "
                            f"already extracted stay where they are.", yes="Restore",
                            no="Cancel"):
            self.start([{"kind": "restore", "archive": job["archive"]}])

    def pause(self):
        self.stop_flag.set()
        self.job_title.set("Pausing...")
        self.update_buttons()

    def open_result(self):
        if not self.result:
            return
        if os.path.isdir(self.result):
            os.startfile(self.result)
        elif os.path.exists(self.result):
            subprocess.Popen(f'explorer /select,"{self.result}"')

    def toggle_auto(self):
        save_setting("auto_resume", bool(self.auto.get()))
        update_autostart()

    def toggle_install(self):
        want = bool(self.menu_on.get())
        try:
            if not want and is_installed():
                later = uninstall()
                self.info("ShrinkZip was removed from the right-click menu and the Start menu"
                          + (". It will be deleted when you close it." if later else "."),
                          title="Removed")
            elif want and not is_installed():
                install()
                self.info("Right-click any .zip or .rar file and choose \"ShrinkZip: Extract "
                          "here\", or right-click a folder and choose \"ShrinkZip: Compress to "
                          ".zip\".\n\nOn Windows 11 these are under \"Show more options\". "
                          "ShrinkZip is also in the Start menu.", title="Installed")
        except Exception as ex:
            self.show_error(f"Could not change the installation:\n{ex}")
        self.refresh()

    # ---- running jobs ----
    def start(self, jobs):
        if self.busy():
            self.pending.extend(jobs)
            self.write_log(f"Queued {len(jobs)} job(s).")
            return
        if not self.pending:
            self.reset_run()
        self.stop_flag.clear()
        self.worker = threading.Thread(target=self.work, args=(list(jobs),), daemon=True)
        self.worker.start()
        self.update_buttons()

    def work(self, jobs):
        jobs = list(jobs)
        while jobs and not self.stop_flag.is_set():
            job = jobs.pop(0)
            self.q.put(("start", job))
            try:
                self.q.put(("done", job, run_job(job)))
            except Replan as again:              # changed before Start: plan it again
                jobs.insert(0, again.job)
            except core.Stopped:
                self.q.put(("paused", job))
                break
            except core.Abort as ex:
                self.q.put(("error", job, str(ex)))
            except OSError as ex:
                self.q.put(("error", job, f"{ex}\n\nNothing that was finished is lost. Fix "
                                          f"the problem, then press \"Resume all\"."))
            except Exception:
                self.q.put(("error", job, traceback.format_exc()))
            finally:
                prune_jobs()
        self.q.put(("idle",))

    def poll(self):
        try:
            while not self.dead:
                self.handle(self.q.get_nowait())
        except queue.Empty:
            pass
        if self.dead:
            return
        for req in take_inbox():
            if req.get("show"):
                self.root.deiconify()
                self.root.lift()
                self.root.focus_force()
            if req.get("jobs"):
                self.start(req["jobs"])
        self.root.after(100 if self.busy() else 400, self.poll)

    def handle(self, msg):
        kind = msg[0]
        if self.replanning and kind not in ("log", "start", "confirm"):
            self.replanning = False              # it went another way (error, resumed job)
            self.job_title.set(describe(self.current_job))
            self.update_buttons()
        if kind == "log":
            self.write_log(msg[1])
        elif kind == "progress":
            s = msg[1]
            self.bar["value"] = s["pct"]
            self.pct.set(f"{s['pct']:.0f}%")
            parts = [f"{s['done']:,} of {s['files']:,} files", f"{core.human(s['rate'])}/s"]
            if s["note"]:
                parts.append(s["note"])
            self.detail.set("   \u00b7   ".join(parts))
            self.current.set(shorten(s["name"], 100))
        elif kind == "critical":
            self.critical = msg[1]
            if msg[1]:
                self.write_log("A huge file is being unpacked in one go. Pause is off until "
                               "it's done.")
            self.update_buttons()
        elif kind == "confirm":
            _, lines, question, box, ev = msg
            self.replanning = False
            if self.closing:                     # the window is closing: don't start it
                box["ok"] = False
                ev.set()
            else:
                self.show_review(lines, question, box, ev)
        elif kind == "start":
            self.current_job = msg[1]
            self.result = None
            self.bar["value"] = 0
            self.current.set("")
            if not self.replanning:              # else the card waits for the new plan
                self.job_title.set(describe(msg[1]))
                self.pct.set("0%")
                self.detail.set("Preparing...")
                self.update_buttons()
        elif kind == "done":
            job, result = msg[1], msg[2]
            if result is None:
                self.run_cancelled += 1
                self.job_title.set("Cancelled - nothing was changed")
                self.pct.set("")
                self.detail.set("Choose an archive or a folder above.")
            else:
                self.run_done.append((job, result))
                self.result = result
                self.bar["value"] = 100
                self.pct.set("100%")
                self.job_title.set(describe(job).replace("Extracting", "Extracted")
                                   .replace("Zipping", "Zipped").replace("Restoring", "Restored")
                                   + " - done")
            self.current.set("")
            self.update_buttons()
        elif kind == "paused":
            self.run_paused = True
            self.job_title.set("Paused")
            self.detail.set("Press \"Resume all\" to continue"
                            + (" (it also continues when Windows starts)."
                               if self.auto.get() else "."))
            self.write_log("Paused. Everything finished so far is kept.")
        elif kind == "error":
            self.errors += 1
            self.run_errors += 1
            self.job_title.set(describe(msg[1]) + " - stopped")
            self.pct.set("")
            self.show_error(msg[2], title=describe(msg[1]).replace("Extracting", "Couldn't "
                            "extract").replace("Zipping into", "Couldn't zip into")
                            .replace("Restoring", "Couldn't restore"))
        elif kind == "idle":
            self.worker = None
            if self.pending and not self.stop_flag.is_set() and not self.closing:
                jobs, self.pending = self.pending, []
                self.start(jobs)
                return
            self.pending = []
            self.refresh()
            if self.closing or (TEST_AUTO and not self.shots_left and not TEST_DIALOGS):
                self.close_now()
            elif self.run_errors or self.run_paused:
                if TEST_AUTO:                    # tests only; a real user reads the message
                    self.close_now()             # and stays in the window
            elif self.run_done:
                self.finished()

    def finished(self):
        """Everything worked: say so, then close."""
        kinds = {job["kind"] for job, _ in self.run_done}
        title = ("Unzipping complete" if kinds == {"unzip"} else
                 "Zipping complete" if kinds == {"zip"} else
                 "Restore complete" if kinds == {"restore"} else "All done")
        rows = []
        for job, result in self.run_done[:6]:
            name = os.path.basename(job["archive"])
            if job["kind"] == "unzip":
                rows.append((name, f"Extracted into {result}. "
                             + ("The archive was kept." if job.get("keep")
                                else "The archive was used up.")))
            elif job["kind"] == "zip":
                rows.append((name, f"Created in {os.path.dirname(result)}. "
                             + ("The originals were kept." if job.get("keep")
                                else "The originals were removed.")))
            else:
                rows.append((name, "Back to a normal archive"))
        if len(self.run_done) > 6:
            rows.append(("", f"... and {len(self.run_done) - 6} more"))
        if TEST_AUTO and not TEST_DIALOGS:
            return self.close_now()
        d = Dialog(self, "success", title, rows=rows, width=560,
                   buttons=(("Open folder", "open"), ("OK", True)))
        if d.value == "open":
            self.open_result()
        self.close_now()

    def on_close(self):
        if not self.busy():
            self.close_now()
            return
        if self.review or self.replanning:       # nothing has started yet: just cancel it
            self.closing = True
            self.stop_flag.set()
            self.answer(ok=False)
            return
        if self.critical and not TEST_AUTO:
            Dialog(self, "warning", "Please wait a moment",
                   "A huge file is being unpacked in one go right now, and parts of the archive "
                   "it came from are already freed. Closing now would lose that file.\n\nPlease "
                   "wait until it's done (you can see the progress), then close.")
            return
        if self.ask("question", "Pause and close?",
                    "A job is running. Nothing is lost: it continues the next time you open "
                    "ShrinkZip" + (" or start Windows." if self.auto.get() else "."),
                    yes="Pause and close", no="Keep going"):
            self.closing = True
            self.pause()
            self.root.after(15000, self.close_now)       # in case a step takes long

    # ---- test hooks ----
    @staticmethod
    def render(win, path):
        """Have Windows draw the window into an image (works even when the window is
        covered or the screen is locked). Tests only; needs Pillow."""
        import ctypes
        from ctypes import wintypes
        from PIL import Image
        win.update()
        u32, g32 = ctypes.windll.user32, ctypes.windll.gdi32
        hwnd = u32.GetParent(win.winfo_id())
        rect = wintypes.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        hdc = u32.GetWindowDC(hwnd)
        mdc = g32.CreateCompatibleDC(hdc)
        bmp = g32.CreateCompatibleBitmap(hdc, w, h)
        g32.SelectObject(mdc, bmp)
        u32.PrintWindow(hwnd, mdc, 2)                     # PW_RENDERFULLCONTENT

        class BIH(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                        ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("a", ctypes.c_long),
                        ("b", ctypes.c_long), ("c", wintypes.DWORD), ("d", wintypes.DWORD)]
        bih = BIH(ctypes.sizeof(BIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bih), 0)
        Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB").save(path)
        g32.DeleteObject(bmp)
        g32.DeleteDC(mdc)
        u32.ReleaseDC(hwnd, hdc)

    def grab(self, win, name):
        """Screenshot a dialog into SHRINKZIP_TEST_DIALOGS (folder)."""
        try:
            self.render(win, os.path.join(TEST_DIALOGS,
                                          f"dialog_{name}_{int(time.time() * 1000)}.png"))
        except Exception:
            pass

    def screenshots(self):
        """SHRINKZIP_TEST_SCREENSHOT="2|C:\\a.png;6|C:\\b.png" """
        spec = os.environ.get("SHRINKZIP_TEST_SCREENSHOT", "")
        shots = [s.split("|", 1) for s in spec.split(";") if "|" in s]
        self.shots_left = len(shots)

        def take(path):
            self.render(self.root, path)
            self.shots_left -= 1
            if TEST_AUTO and not self.shots_left and not self.busy():
                self.close_now()

        for secs, path in shots:
            self.root.after(int(float(secs) * 1000), lambda p=path: take(p))


def main(argv=None):
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    p = argparse.ArgumentParser(prog=APP)
    p.add_argument("paths", nargs="*")
    g = p.add_mutually_exclusive_group()
    for flag in ("--unzip", "--unzip-to", "--unzip-save", "--unzip-keep", "--zip", "--zip-keep"):
        g.add_argument(flag, dest="mode", action="store_const", const=flag[2:])
    g.add_argument("--resume", action="store_true")
    g.add_argument("--install", action="store_true")
    g.add_argument("--uninstall", action="store_true")
    p.add_argument("--into", metavar="FOLDER", help="extract into this folder")
    args = p.parse_args(argv)

    if args.install or args.uninstall:        # from Apps & features, or scripts
        try:
            later = uninstall() if args.uninstall else install()
        except Exception as ex:
            if not TEST_AUTO:
                messagebox.showerror(APP, str(ex))
            return 1
        if not TEST_AUTO:
            messagebox.showinfo(APP, "ShrinkZip was removed." if args.uninstall else
                                "ShrinkZip is installed. Right-click a .zip/.rar file or a folder "
                                "to use it.")
        return 0

    mode = args.mode or "auto"
    into = os.path.abspath(args.into) if args.into else None
    if mode == "unzip-to" and args.paths and not into:
        root = tk.Tk()
        root.withdraw()
        s = settings()
        start = s["extract_folder"] if os.path.isdir(s["extract_folder"]) else \
            os.path.dirname(os.path.abspath(args.paths[0]))
        into = filedialog.askdirectory(title="Extract into which folder?", initialdir=start)
        root.destroy()
        if not into:
            return 0
        into = os.path.normpath(into)
        save_setting("extract_folder", into)          # offered first next time
    jobs = jobs_for_paths(args.paths, mode.replace("unzip-to", "unzip"), into) \
        if args.paths else []

    lock = AppLock()
    if not lock.acquire():                    # a ShrinkZip window is already open
        post_to_inbox({"jobs": jobs, "show": True})
        return 0
    root = tk.Tk()
    app = App(root, jobs, args.resume)
    root.mainloop()
    return 1 if app.errors else 0


if __name__ == "__main__":
    sys.exit(main())
