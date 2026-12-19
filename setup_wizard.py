import os
import re
import sys
import json
import glob
import shutil
import zipfile
import threading
import subprocess
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import studio_config

IS_FROZEN = getattr(sys, "frozen", False)
RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
PAYLOAD_ZIP = os.path.join(RESOURCE_DIR, "pipe_payload.zip")
HAS_PAYLOAD = os.path.isfile(PAYLOAD_ZIP)

APP_NAME = "Jarvis VFX Pipeline"
APP_VERSION = "1.0.0"
APP_PUBLISHER = "Jarvis Pipe"
UNINSTALL_REG_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\JarvisVFXPipeline"

APP_SPECS = [
    ("Houdini", [r"C:\Program Files\Side Effects Software\Houdini*\bin\houdini.exe"]),
    ("Nuke",    [r"C:\Program Files\Nuke*\Nuke*.exe"]),
    ("Blender", [r"C:\Program Files\Blender Foundation\Blender*\blender.exe"]),
]

NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Dark Theme Palette (matches Jarvis VFX Launcher + Jarvis Logo Amber/Gold accent)
BG_MAIN = "#0f141e"
BG_PANEL = "#161c28"
BG_INPUT = "#0b0f17"
BG_BAR = "#121722"
BORDER_SUBTLE = "#263042"
TEXT_PRIMARY = "#f8fafc"
TEXT_BODY = "#cbd5e1"
TEXT_MUTED = "#94a3b8"
ACCENT_AMBER = "#f59e0b"
ACCENT_AMBER_HOVER = "#d97706"
BTN_SEC_BG = "#1f2937"
BTN_SEC_HOVER = "#2d3a4d"


def _enable_dark_title_bar(window):
    """Enables Windows 10/11 immersive dark title bar on Tkinter window."""
    if os.name != "nt":
        return
    try:
        import ctypes
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        val = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


def _version_sort_key(path_str):
    """Natural numeric sort key so Nuke15.0 > Nuke9.0 and Houdini 20.5 > Houdini 19.5."""
    nums = [int(n) for n in re.findall(r"\d+", path_str)]
    return (nums, path_str.lower())


def _is_valid_app_exe(app_name, filepath):
    if not filepath or not os.path.isfile(filepath):
        return False
    fname = os.path.basename(filepath).lower()
    if any(bad in fname for bad in ("uninstall", "crash", "feedback", "helper", "updater")):
        return False
    app_low = app_name.lower()
    if app_low == "nuke":
        return bool(re.match(r"^nuke\d+(?:\.\d+)*\.exe$", fname))
    if app_low == "houdini":
        return fname in ("houdini.exe", "houdinifx.exe", "houdinicore.exe", "hindie.exe")
    if app_low == "blender":
        return fname == "blender.exe"
    return True


def get_default_install_dir():
    """Returns C:\\Program Files\\Jarvis VFX Pipeline on Windows."""
    if os.name == "nt":
        prog_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
        return os.path.join(prog_files, APP_NAME)
    return os.path.join(os.path.expanduser("~"), APP_NAME)


def find_system_python():
    """Finds a real system Python 3 (python.exe, pythonw.exe), ignoring frozen exe and Store stubs."""
    if not IS_FROZEN and os.path.isfile(sys.executable):
        py = sys.executable
        pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
        return py, (pyw if os.path.isfile(pyw) else py)

    candidates = []
    if os.name == "nt":
        try:
            res = subprocess.run(["where", "python"], capture_output=True, text=True, creationflags=NO_WINDOW)
            for line in (res.stdout or "").splitlines():
                p = line.strip()
                if p and os.path.isfile(p) and "windowsapps" not in p.lower():
                    candidates.append(p)
        except Exception:
            pass

    local_app = os.environ.get("LOCALAPPDATA", "")
    search_globs = [
        os.path.join(local_app, "Programs", "Python", "Python*", "python.exe"),
        r"C:\Python*\python.exe",
        r"C:\Program Files\Python*\python.exe",
    ]
    for pat in search_globs:
        for p in sorted(glob.glob(pat), key=_version_sort_key, reverse=True):
            if os.path.isfile(p) and p not in candidates:
                candidates.append(p)

    for py in candidates:
        pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
        return py, (pyw if os.path.isfile(pyw) else py)

    return None, None


def load_json_safe(path, default):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def detect_existing_username(install_dir):
    pdata = load_json_safe(os.path.join(install_dir, "projects_data.json"), [])
    for item in pdata:
        if isinstance(item, dict) and item.get("_type") == "user_config":
            name = (item.get("username") or "").strip()
            if name:
                return name
    return os.environ.get("USERNAME") or os.environ.get("USER") or "artist"


def detect_app_path(install_dir, app_name, patterns):
    ddata = load_json_safe(os.path.join(install_dir, "launcher_data.json"), [])
    for item in ddata:
        if isinstance(item, dict) and item.get("name", "").lower() == app_name.lower():
            p = (item.get("path") or "").strip()
            if _is_valid_app_exe(app_name, p):
                return os.path.normpath(p)

    matches = []
    for pat in patterns:
        for found in glob.glob(pat):
            if _is_valid_app_exe(app_name, found):
                matches.append(os.path.normpath(found))

    if matches:
        matches.sort(key=_version_sort_key)
        return matches[-1]
    return ""


def _find_resource(rel_path):
    for base in (RESOURCE_DIR, os.path.dirname(os.path.abspath(__file__))):
        p = os.path.join(base, rel_path)
        if os.path.isfile(p):
            return p
    return ""


class JarvisSetupWizard(tk.Tk):
    """Modern Dark-Theme Windows Setup Wizard for Jarvis VFX Pipeline."""

    WIN_W = 560
    WIN_H = 400
    SIDEBAR_W = 186

    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} Setup")
        self.configure(bg=BG_MAIN)
        self.resizable(False, False)

        # Window icon
        for ico_dir in (os.path.join(RESOURCE_DIR, "icon"), RESOURCE_DIR):
            icos = glob.glob(os.path.join(ico_dir, "*.ico"))
            if icos:
                try:
                    self.iconbitmap(icos[0])
                    break
                except Exception:
                    pass

        self.installing = False
        self.install_done = False
        self.final_install_dir = ""
        self.detected_apps_summary = []
        self._banner_photo = None

        # Standard user options only
        self.install_dir_var = tk.StringVar(value=get_default_install_dir())
        self.opt_desktop = tk.BooleanVar(value=True)
        self.opt_cli = tk.BooleanVar(value=True)
        self.opt_launch = tk.BooleanVar(value=True)

        self._load_banner_image()
        self._setup_styles()
        self._build_shell()
        self._build_pages()
        self._show_page("welcome")
        self._center_window()
        _enable_dark_title_bar(self)

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

    def _load_banner_image(self):
        """Loads icon/installer_banner.png (pre-sized to sidebar dimensions) via native Tk PhotoImage."""
        banner_path = _find_resource(os.path.join("icon", "installer_banner.png"))
        if not banner_path:
            return
        try:
            img = tk.PhotoImage(file=banner_path)
            # If the image is significantly larger than sidebar, integer-subsample cleanly
            w = img.width()
            if w > self.SIDEBAR_W * 2:
                factor = max(1, round(w / self.SIDEBAR_W))
                img = img.subsample(factor, factor)
            self._banner_photo = img
        except Exception:
            self._banner_photo = None

    def _setup_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(
            "Dark.Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT_AMBER,
            bordercolor=BORDER_SUBTLE,
            lightcolor="#fbbf24",
            darkcolor=ACCENT_AMBER_HOVER,
            thickness=10,
        )

    def _center_window(self):
        self.update_idletasks()
        scr_w = self.winfo_screenwidth()
        scr_h = self.winfo_screenheight()
        x = max(0, (scr_w - self.WIN_W) // 2)
        y = max(0, (scr_h - self.WIN_H) // 2)
        self.geometry(f"{self.WIN_W}x{self.WIN_H}+{x}+{y}")

    def _make_btn(self, parent, text, cmd, primary=False, width=10):
        bg = ACCENT_AMBER if primary else BTN_SEC_BG
        fg = "#0b0f17" if primary else TEXT_PRIMARY
        abg = ACCENT_AMBER_HOVER if primary else BTN_SEC_HOVER
        afg = "#0b0f17" if primary else "#ffffff"
        font = ("Segoe UI", 9, "bold") if primary else ("Segoe UI", 9)
        return tk.Button(
            parent, text=text, command=cmd, width=width,
            bg=bg, fg=fg, activebackground=abg, activeforeground=afg,
            disabledforeground="#64748b",
            relief="flat", bd=0, padx=10, pady=5, font=font, cursor="hand2",
            highlightbackground=BORDER_SUBTLE, highlightthickness=0 if primary else 1,
        )

    def _build_shell(self):
        # Bottom action bar (dark slate with subtle top divider)
        self.bottom_wrap = tk.Frame(self, bg=BG_BAR)
        self.bottom_wrap.pack(side="bottom", fill="x")

        tk.Frame(self.bottom_wrap, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        btn_bar = tk.Frame(self.bottom_wrap, bg=BG_BAR, padx=16, pady=11)
        btn_bar.pack(fill="x")

        self.btn_cancel = self._make_btn(btn_bar, "Cancel", self._on_cancel, primary=False, width=10)
        self.btn_cancel.pack(side="right", padx=(8, 0))

        self.btn_next = self._make_btn(btn_bar, "Next >", self._on_next, primary=True, width=10)
        self.btn_next.pack(side="right", padx=(8, 0))

        self.btn_back = self._make_btn(btn_bar, "< Back", self._on_back, primary=False, width=10)
        self.btn_back.pack(side="right")

        # Main page host
        self.page_host = tk.Frame(self, bg=BG_MAIN)
        self.page_host.pack(side="top", fill="both", expand=True)

    def _draw_side_graphic(self, parent):
        """Renders the vertical sidebar artwork (PNG banner if present, else dark obsidian/amber theme)."""
        w = self.SIDEBAR_W
        h = self.WIN_H - 52
        c = tk.Canvas(parent, width=w, height=h, highlightthickness=0, bd=0, bg="#0b0d14")
        c.pack(side="left", fill="y")

        if self._banner_photo is not None:
            c.create_image(w // 2, h // 2, image=self._banner_photo, anchor="center")
        else:
            # Clean dark obsidian -> deep espresso gradient fallback matching Jarvis logo
            steps = 56
            band_h = max(1, h // steps + 1)
            top_rgb = (13, 17, 25)
            bot_rgb = (38, 12, 16)
            for i in range(steps):
                t = i / max(1, steps - 1)
                r = int(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)
                g = int(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)
                b = int(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)
                y0 = int(t * h)
                c.create_rectangle(0, y0, w, y0 + band_h + 2, fill=f"#{r:02x}{g:02x}{b:02x}", outline="")
            c.create_oval(w // 2 - 48, h // 2 - 68, w // 2 + 48, h // 2 + 28, outline=ACCENT_AMBER, width=2)
            c.create_arc(w // 2 - 28, h // 2 - 48, w // 2 + 28, h // 2 + 8, start=205, extent=130, style="arc", outline="#fbbf24", width=4)
            c.create_text(w // 2, h - 32, text="JARVIS", fill="#ffffff", font=("Segoe UI", 12, "bold"))
            c.create_text(w // 2, h - 15, text="V F X   P I P E", fill=ACCENT_AMBER, font=("Segoe UI", 7, "bold"))

        # Subtle vertical divider on right edge
        c.create_line(w - 1, 0, w - 1, h, fill=BORDER_SUBTLE)

    def _build_top_header(self, parent, title, subtitle):
        """Sleek dark top banner for middle wizard pages."""
        hdr = tk.Frame(parent, bg=BG_PANEL, height=62)
        hdr.pack(side="top", fill="x")
        hdr.pack_propagate(False)

        left = tk.Frame(hdr, bg=BG_PANEL, padx=22, pady=10)
        left.pack(side="left", fill="both", expand=True)
        tk.Label(
            left, text=title, bg=BG_PANEL, fg=TEXT_PRIMARY,
            font=("Segoe UI", 11, "bold"), anchor="w"
        ).pack(fill="x")
        tk.Label(
            left, text=subtitle, bg=BG_PANEL, fg=TEXT_MUTED,
            font=("Segoe UI", 8), anchor="w"
        ).pack(fill="x", pady=(2, 0))

        badge_box = tk.Frame(hdr, bg=BG_PANEL, padx=18)
        badge_box.pack(side="right", fill="y")
        emblem = tk.Canvas(badge_box, width=36, height=36, bg=BG_PANEL, highlightthickness=0)
        emblem.pack(pady=13)
        emblem.create_oval(2, 2, 34, 34, fill="#2b090c", outline=ACCENT_AMBER, width=2)
        emblem.create_text(18, 18, text="JP", fill=ACCENT_AMBER, font=("Segoe UI", 10, "bold"))

        tk.Frame(parent, bg=BORDER_SUBTLE, height=1).pack(side="top", fill="x")

    def _build_pages(self):
        self.pages = {}

        # ---------------- PAGE 1: WELCOME ----------------
        p_welcome = tk.Frame(self.page_host, bg=BG_MAIN)
        self._draw_side_graphic(p_welcome)

        w_right = tk.Frame(p_welcome, bg=BG_MAIN, padx=26, pady=26)
        w_right.pack(side="left", fill="both", expand=True)

        tk.Label(
            w_right, text=f"Welcome to {APP_NAME} Setup",
            bg=BG_MAIN, fg=TEXT_PRIMARY, font=("Segoe UI", 12, "bold"),
            anchor="w", justify="left", wraplength=320
        ).pack(fill="x", pady=(0, 16))

        tk.Label(
            w_right,
            text=(
                f"This will install {APP_NAME} {APP_VERSION} on your computer.\n\n"
                "Houdini, Nuke, and Blender will be detected automatically. "
                "You can connect to a Studio or customize apps anytime inside the Launcher.\n\n"
                "Click Next to continue, or Cancel to exit Setup."
            ),
            bg=BG_MAIN, fg=TEXT_BODY, font=("Segoe UI", 9),
            anchor="w", justify="left", wraplength=320
        ).pack(fill="x")

        tk.Label(
            w_right, text="Open Source VFX Pipeline  •  Jarvis Pipe",
            bg=BG_MAIN, fg=TEXT_MUTED, font=("Segoe UI", 8), anchor="w"
        ).pack(side="bottom", fill="x")

        self.pages["welcome"] = p_welcome

        # ---------------- PAGE 2: OPTIONS ----------------
        p_opts = tk.Frame(self.page_host, bg=BG_MAIN)
        self._build_top_header(
            p_opts,
            "Choose Install Location",
            f"Choose the folder in which to install {APP_NAME}."
        )

        opt_body = tk.Frame(p_opts, bg=BG_MAIN, padx=24, pady=18)
        opt_body.pack(fill="both", expand=True)

        tk.Label(
            opt_body,
            text=f"Setup will install {APP_NAME} in the following folder. To install elsewhere, click Browse.",
            bg=BG_MAIN, fg=TEXT_BODY, font=("Segoe UI", 9),
            anchor="w", justify="left", wraplength=500
        ).pack(fill="x", pady=(0, 12))

        dest_card = tk.Frame(
            opt_body, bg=BG_PANEL, padx=14, pady=12,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        dest_card.pack(fill="x", pady=(0, 14))

        tk.Label(
            dest_card, text="Destination Folder", bg=BG_PANEL, fg=ACCENT_AMBER,
            font=("Segoe UI", 8, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 6))

        dir_row = tk.Frame(dest_card, bg=BG_PANEL)
        dir_row.pack(fill="x")
        tk.Entry(
            dir_row, textvariable=self.install_dir_var,
            bg=BG_INPUT, fg=TEXT_PRIMARY, insertbackground=ACCENT_AMBER,
            relief="flat", font=("Consolas", 9),
            highlightbackground=BORDER_SUBTLE, highlightcolor=ACCENT_AMBER, highlightthickness=1
        ).pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))

        self._make_btn(dir_row, "Browse...", self._browse_install_dir, primary=False, width=9).pack(side="left")

        tk.Label(
            dest_card,
            text="Existing projects, studio config, and app settings will be preserved.",
            bg=BG_PANEL, fg=TEXT_MUTED, font=("Segoe UI", 8), anchor="w"
        ).pack(fill="x", pady=(6, 0))

        tasks_card = tk.Frame(
            opt_body, bg=BG_PANEL, padx=14, pady=12,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1
        )
        tasks_card.pack(fill="x")

        tk.Label(
            tasks_card, text="Standard Options", bg=BG_PANEL, fg=ACCENT_AMBER,
            font=("Segoe UI", 8, "bold"), anchor="w"
        ).pack(fill="x", pady=(0, 6))

        tk.Checkbutton(
            tasks_card, text="Create a Desktop shortcut",
            variable=self.opt_desktop,
            bg=BG_PANEL, fg=TEXT_PRIMARY, selectcolor=BG_INPUT,
            activebackground=BG_PANEL, activeforeground="#ffffff",
            font=("Segoe UI", 9), anchor="w", cursor="hand2"
        ).pack(anchor="w", pady=(0, 4))

        tk.Checkbutton(
            tasks_card, text="Add 'pipe' command to Windows terminal (PowerShell / CMD)",
            variable=self.opt_cli,
            bg=BG_PANEL, fg=TEXT_PRIMARY, selectcolor=BG_INPUT,
            activebackground=BG_PANEL, activeforeground="#ffffff",
            font=("Segoe UI", 9), anchor="w", cursor="hand2"
        ).pack(anchor="w")

        self.pages["options"] = p_opts

        # ---------------- PAGE 3: INSTALLING ----------------
        p_inst = tk.Frame(self.page_host, bg=BG_MAIN)
        self._build_top_header(
            p_inst,
            "Installing",
            f"Please wait while {APP_NAME} is being installed."
        )

        inst_body = tk.Frame(p_inst, bg=BG_MAIN, padx=26, pady=34)
        inst_body.pack(fill="both", expand=True)

        self.inst_status_lbl = tk.Label(
            inst_body, text="Preparing installation...",
            bg=BG_MAIN, fg=TEXT_PRIMARY, font=("Segoe UI", 9, "bold"), anchor="w"
        )
        self.inst_status_lbl.pack(fill="x", pady=(0, 10))

        self.progress = ttk.Progressbar(
            inst_body, style="Dark.Horizontal.TProgressbar", mode="determinate", maximum=100
        )
        self.progress.pack(fill="x", pady=(0, 10))

        self.inst_detail_lbl = tk.Label(
            inst_body, text="", bg=BG_MAIN, fg=TEXT_MUTED,
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=500
        )
        self.inst_detail_lbl.pack(fill="x")

        self.pages["installing"] = p_inst

        # ---------------- PAGE 4: FINISH ----------------
        p_finish = tk.Frame(self.page_host, bg=BG_MAIN)
        self._draw_side_graphic(p_finish)

        f_right = tk.Frame(p_finish, bg=BG_MAIN, padx=26, pady=26)
        f_right.pack(side="left", fill="both", expand=True)

        tk.Label(
            f_right, text=f"Completing {APP_NAME} Setup",
            bg=BG_MAIN, fg=TEXT_PRIMARY, font=("Segoe UI", 12, "bold"),
            anchor="w", justify="left", wraplength=320
        ).pack(fill="x", pady=(0, 16))

        self.finish_msg_lbl = tk.Label(
            f_right,
            text=(
                f"{APP_NAME} has been installed on your computer.\n\n"
                "Click Finish to close Setup."
            ),
            bg=BG_MAIN, fg=TEXT_BODY, font=("Segoe UI", 9),
            anchor="w", justify="left", wraplength=320
        ).pack(fill="x", pady=(0, 14))

        self.finish_apps_lbl = tk.Label(
            f_right, text="", bg=BG_MAIN, fg=ACCENT_AMBER,
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=320
        )
        self.finish_apps_lbl.pack(fill="x", pady=(0, 18))

        tk.Checkbutton(
            f_right, text=f"Launch {APP_NAME}",
            variable=self.opt_launch,
            bg=BG_MAIN, fg=TEXT_PRIMARY, selectcolor=BG_INPUT,
            activebackground=BG_MAIN, activeforeground="#ffffff",
            font=("Segoe UI", 9), anchor="w", cursor="hand2"
        ).pack(anchor="w")

        self.pages["finish"] = p_finish

    def _show_page(self, name):
        self.current_page = name
        for frame in self.pages.values():
            frame.pack_forget()
        self.pages[name].pack(fill="both", expand=True)

        if name == "welcome":
            self.btn_back.pack_forget()
            self.btn_next.config(text="Next >", state="normal")
            self.btn_cancel.config(text="Cancel", state="normal")
            self.btn_next.focus_set()
        elif name == "options":
            self.btn_back.pack(side="right")
            self.btn_back.config(state="normal")
            self.btn_next.config(text="Install", state="normal")
            self.btn_cancel.config(text="Cancel", state="normal")
            self.btn_next.focus_set()
        elif name == "installing":
            self.btn_back.pack(side="right")
            self.btn_back.config(state="disabled")
            self.btn_next.config(text="Next >", state="disabled")
            self.btn_cancel.config(state="disabled")
        elif name == "finish":
            self.btn_back.pack_forget()
            self.btn_cancel.pack_forget()
            self.btn_next.config(text="Finish", state="normal")
            self.btn_next.focus_set()

    def _on_back(self):
        if self.installing:
            return
        if self.current_page == "options":
            self._show_page("welcome")

    def _on_next(self):
        if self.current_page == "welcome":
            self._show_page("options")
        elif self.current_page == "options":
            install_dir = self.install_dir_var.get().strip().strip('"')
            if not install_dir:
                messagebox.showwarning("Install Folder Required", "Please choose a destination folder.")
                return
            self._start_install(os.path.normpath(install_dir))
        elif self.current_page == "finish":
            if self.opt_launch.get():
                self.launch_pipeline()
            else:
                self.destroy()

    def _on_cancel(self):
        if self.installing:
            return
        if self.install_done:
            self.destroy()
            return
        if messagebox.askyesno("Exit Setup", f"Are you sure you want to cancel {APP_NAME} Setup?"):
            self.destroy()

    def _browse_install_dir(self):
        cur = self.install_dir_var.get().strip()
        init_dir = cur if os.path.isdir(cur) else os.path.dirname(cur)
        if not os.path.isdir(init_dir):
            init_dir = os.path.expanduser("~")
        chosen = filedialog.askdirectory(title="Select Installation Folder", initialdir=init_dir)
        if chosen:
            norm = os.path.normpath(chosen)
            if os.path.basename(norm).lower() not in (APP_NAME.lower(), "pipe"):
                norm = os.path.join(norm, APP_NAME)
            self.install_dir_var.set(norm)

    def _set_progress(self, val, status_msg, detail_msg=""):
        def _upd():
            self.progress["value"] = val
            self.inst_status_lbl.config(text=status_msg)
            if detail_msg is not None:
                self.inst_detail_lbl.config(text=detail_msg)
        self.after(0, _upd)

    def _start_install(self, install_dir):
        if self.installing:
            return
        opts = {
            "opt_desktop": bool(self.opt_desktop.get()),
            "opt_cli": bool(self.opt_cli.get()),
        }
        self.installing = True
        self._show_page("installing")
        threading.Thread(target=self._run_install, args=(install_dir, opts), daemon=True).start()

    def _ensure_cloudflared_installed(self, install_dir):
        """Ensures cloudflared.exe is available under <install_dir>/cloudflared and added to User PATH."""
        cf_dir = os.path.join(install_dir, "cloudflared")
        cf_exe = os.path.join(cf_dir, "cloudflared.exe")
        os.makedirs(cf_dir, exist_ok=True)

        if not os.path.isfile(cf_exe):
            candidates = [
                os.path.join(install_dir, "cloudflared.exe"),
                shutil.which("cloudflared") or "",
                r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
                r"C:\Program Files\cloudflared\cloudflared.exe",
            ]
            for src in candidates:
                if src and os.path.isfile(src):
                    try:
                        shutil.copy2(src, cf_exe)
                        break
                    except Exception:
                        pass

        if os.name == "nt" and os.path.isdir(cf_dir):
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                    try:
                        cur_path, reg_type = winreg.QueryValueEx(key, "Path")
                    except FileNotFoundError:
                        cur_path, reg_type = "", winreg.REG_EXPAND_SZ
                    parts = [p.strip() for p in cur_path.split(";") if p.strip()]
                    norm_cf = os.path.normpath(cf_dir).lower()
                    if not any(os.path.normpath(p).lower() == norm_cf for p in parts):
                        parts.append(cf_dir)
                        winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(parts))
            except Exception:
                pass

    def _run_install(self, install_dir, opts):
        try:
            self._set_progress(5, "Preparing installation...", install_dir)
            os.makedirs(install_dir, exist_ok=True)
            self.final_install_dir = install_dir

            # 1. Extract bundled payload (when running from compiled Setup .exe)
            if HAS_PAYLOAD:
                self._set_progress(10, "Extracting files...", "Unpacking Jarvis VFX Pipeline...")
                preserve_if_exists = {
                    "projects_data.json",
                    "launcher_data.json",
                    "launcher_settings.json",
                    "blade_config.json",
                    "studio_config.json",
                }
                abs_install = os.path.abspath(install_dir)
                with zipfile.ZipFile(PAYLOAD_ZIP, "r") as zf:
                    members = zf.infolist()
                    total = max(1, len(members))
                    for idx, member in enumerate(members, start=1):
                        rel = member.filename.replace("\\", "/").lstrip("/")
                        if not rel:
                            continue
                        dest_path = os.path.abspath(os.path.join(abs_install, rel))
                        if os.path.commonpath([abs_install, dest_path]) != abs_install:
                            continue
                        if os.path.basename(rel).lower() in preserve_if_exists and os.path.isfile(dest_path):
                            continue
                        if member.is_dir():
                            os.makedirs(dest_path, exist_ok=True)
                        else:
                            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                            with zf.open(member, "r") as src, open(dest_path, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                        if idx % 20 == 0 or idx == total:
                            pct = 10 + int((idx / total) * 45)
                            self._set_progress(pct, f"Extracting files ({idx}/{total})...", rel)

            # 2. Initialize standalone config if no studio_config.json exists yet
            username = detect_existing_username(install_dir)
            os.environ["VFX_USER"] = username
            studio_cfg_path = os.path.join(install_dir, "studio_config.json")
            if not os.path.isfile(studio_cfg_path):
                studio_config.save_studio_config({
                    "configured": False,
                    "mode": "standalone",
                    "username": username,
                    "session_valid": True,
                }, base_dir=install_dir)

            # 3. Configure cloudflared if bundled/present
            self._set_progress(60, "Configuring network tools...", "Checking cloudflared...")
            self._ensure_cloudflared_installed(install_dir)

            launcher_exe = os.path.join(install_dir, "JarvisPipe.exe")
            use_exe = os.path.isfile(launcher_exe)
            main_script = os.path.join(install_dir, "main.py")
            data_file = os.path.join(install_dir, "launcher_data.json")
            projects_file = os.path.join(install_dir, "projects_data.json")
            blade_config = os.path.join(install_dir, "blade_config.json")

            # 4. Ensure Python GUI library only when running without JarvisPipe.exe
            sys_py, sys_pyw = (None, None)
            if not use_exe:
                self._set_progress(68, "Checking Python environment...", "")
                sys_py, sys_pyw = find_system_python()
                if sys_py:
                    check_res = subprocess.run(
                        [sys_py, "-c", "import importlib.util as u; exit(0 if (u.find_spec('PySide6') or u.find_spec('PyQt6')) else 1)"],
                        capture_output=True, text=True, creationflags=NO_WINDOW
                    )
                    if check_res.returncode != 0:
                        self._set_progress(70, "Installing GUI runtime...", "Installing PySide6...")
                        res = subprocess.run(
                            [sys_py, "-m", "pip", "install", "PySide6"],
                            capture_output=True, text=True, creationflags=NO_WINDOW
                        )
                        if res.returncode != 0:
                            subprocess.run(
                                [sys_py, "-m", "pip", "install", "PyQt6"],
                                capture_output=True, text=True, creationflags=NO_WINDOW
                            )

            # 5. Auto-detect Houdini, Nuke, Blender & save user profile
            self._set_progress(78, "Detecting installed VFX applications...", "Scanning Houdini, Nuke, Blender...")
            pdata = load_json_safe(projects_file, [])
            if not any(isinstance(x, dict) and x.get("_type") == "user_config" for x in pdata):
                pdata.insert(0, {"_type": "user_config", "username": username})
                with open(projects_file, "w", encoding="utf-8") as f:
                    json.dump(pdata, f, indent=4)

            ddata = load_json_safe(data_file, [])
            found_apps = []
            for app_name, patterns in APP_SPECS:
                detected = detect_app_path(install_dir, app_name, patterns)
                if detected:
                    found_apps.append(app_name)
                existing = next((a for a in ddata if isinstance(a, dict) and a.get("name", "").lower() == app_name.lower()), None)
                if existing is not None:
                    if detected and not _is_valid_app_exe(app_name, existing.get("path", "")):
                        existing["path"] = detected
                else:
                    ddata.append({"name": app_name, "path": detected or "", "icon": ""})
            with open(data_file, "w", encoding="utf-8") as f:
                json.dump(ddata, f, indent=4)
            self.detected_apps_summary = found_apps

            # 6. Register 'pipe' CLI command
            pyw_cmd = sys_pyw or "pythonw"
            if opts["opt_cli"] and os.name == "nt":
                self._set_progress(86, "Registering terminal command...", "Creating 'pipe' shortcut...")
                user_bin = os.path.join(os.environ.get("USERPROFILE", ""), "AppData", "Local", "Microsoft", "WindowsApps")
                os.makedirs(user_bin, exist_ok=True)
                pipe_bat = os.path.join(user_bin, "pipe.bat")
                with open(pipe_bat, "w", encoding="utf-8") as f:
                    if use_exe:
                        f.write(f'@echo off\nstart "" "{launcher_exe}"\n')
                    else:
                        f.write(f'@echo off\nstart "" "{pyw_cmd}" "{main_script}"\n')

            # 7. Create Desktop Shortcut
            if opts["opt_desktop"] and os.name == "nt":
                self._set_progress(92, "Creating Desktop shortcut...", "Jarvis VFX Pipeline.lnk")
                ico_files = glob.glob(os.path.join(install_dir, "icon", "*.ico"))
                safe_ico = ico_files[0].replace("'", "''") if ico_files else ""
                ico_line = f"$lnk.IconLocation = '{safe_ico}';" if safe_ico else ""
                target_path = (launcher_exe if use_exe else pyw_cmd).replace("'", "''")
                safe_main = main_script.replace("'", "''")
                safe_dir = install_dir.replace("'", "''")
                args_line = "" if use_exe else f"$lnk.Arguments = '\"{safe_main}\"';"

                ps_cmd = (
                    "$ws = New-Object -ComObject WScript.Shell; "
                    "$desk = [Environment]::GetFolderPath('Desktop'); "
                    "$lnk = $ws.CreateShortcut((Join-Path $desk 'Jarvis VFX Pipeline.lnk')); "
                    f"$lnk.TargetPath = '{target_path}'; "
                    f"{args_line} "
                    f"$lnk.WorkingDirectory = '{safe_dir}'; "
                    "$lnk.Description = 'Jarvis VFX Launcher'; "
                    f"{ico_line} "
                    "$lnk.Save();"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                    capture_output=True, text=True, creationflags=NO_WINDOW
                )

            # 8. Initialize / update blade_config.json with auto-detected DCCs so Render Groups enable them by default
            self._set_progress(95, "Finalizing setup...", "Setting folder permissions & shortcuts...")
            detected_dccs = [a.lower() for a in found_apps if a.lower() in ("houdini", "nuke", "blender")]
            bcfg = load_json_safe(blade_config, {"mode": "all", "enabled": True})
            if not isinstance(bcfg, dict):
                bcfg = {"mode": "all", "enabled": True}
            bcfg["detected_dccs"] = detected_dccs
            with open(blade_config, "w", encoding="utf-8") as f:
                json.dump(bcfg, f, indent=4)

            # 9. Grant standard Users modify permissions inside Program Files so runtime JSON configs save cleanly
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["icacls", install_dir, "/grant", "*S-1-5-32-545:(OI)(CI)M", "/T", "/C", "/Q"],
                        capture_output=True, text=True, creationflags=NO_WINDOW, timeout=30
                    )
                except Exception:
                    pass

                # 10. Create Start Menu shortcuts (App + Uninstall) & register in Windows Installed Apps
                self._set_progress(98, "Registering in Windows Installed Apps...", "")
                self._create_start_menu_shortcuts(install_dir, use_exe, launcher_exe, pyw_cmd, main_script)
                self._register_windows_uninstaller(install_dir, use_exe, launcher_exe, pyw_cmd)

            self._set_progress(100, "Installation complete.", "")
            self.install_done = True

            def _go_finish():
                if self.detected_apps_summary:
                    self.finish_apps_lbl.config(
                        text=f"Auto-detected apps: {', '.join(self.detected_apps_summary)}"
                    )
                else:
                    self.finish_apps_lbl.config(
                        text="You can configure Houdini, Nuke, or Blender anytime in the Launcher."
                    )
                self._show_page("finish")

            self.after(250, _go_finish)
        except Exception as e:
            err_msg = str(e)

            def _on_err():
                messagebox.showerror("Installation Error", err_msg)
                self._show_page("options")

            self.after(0, _on_err)
        finally:
            self.installing = False

    def _create_start_menu_shortcuts(self, install_dir, use_exe, launcher_exe, pyw_cmd, main_script):
        try:
            sm_root = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "Microsoft", "Windows", "Start Menu", "Programs")
            if not os.access(sm_root, os.W_OK):
                sm_root = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs")
            sm_dir = os.path.join(sm_root, APP_NAME)
            os.makedirs(sm_dir, exist_ok=True)

            ico_files = glob.glob(os.path.join(install_dir, "icon", "*.ico"))
            safe_ico = ico_files[0].replace("'", "''") if ico_files else ""
            ico_line = f"$lnk.IconLocation = '{safe_ico}';" if safe_ico else ""
            safe_dir = install_dir.replace("'", "''")
            target_path = (launcher_exe if use_exe else pyw_cmd).replace("'", "''")
            safe_main = main_script.replace("'", "''")
            args_line = "" if use_exe else f"$lnk.Arguments = '\"{safe_main}\"';"

            uninst_exe = os.path.join(install_dir, "Uninstall.exe")
            uninst_py = os.path.join(install_dir, "uninstall_wizard.py")
            if os.path.isfile(uninst_exe):
                u_target = uninst_exe.replace("'", "''")
                u_args = ""
            else:
                u_target = pyw_cmd.replace("'", "''")
                u_args = f"$ulnk.Arguments = '\"{uninst_py.replace(chr(39), chr(39)*2)}\"';"

            sm_app_lnk = os.path.join(sm_dir, f"{APP_NAME}.lnk").replace("'", "''")
            sm_un_lnk = os.path.join(sm_dir, f"Uninstall {APP_NAME}.lnk").replace("'", "''")

            ps_cmd = (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$lnk = $ws.CreateShortcut('{sm_app_lnk}'); "
                f"$lnk.TargetPath = '{target_path}'; {args_line} "
                f"$lnk.WorkingDirectory = '{safe_dir}'; $lnk.Description = '{APP_NAME}'; {ico_line} $lnk.Save(); "
                f"$ulnk = $ws.CreateShortcut('{sm_un_lnk}'); "
                f"$ulnk.TargetPath = '{u_target}'; {u_args} "
                f"$ulnk.WorkingDirectory = '{safe_dir}'; $ulnk.Description = 'Uninstall {APP_NAME}'; {ico_line} $ulnk.Save();"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                capture_output=True, text=True, creationflags=NO_WINDOW, timeout=15
            )
        except Exception:
            pass

    def _register_windows_uninstaller(self, install_dir, use_exe, launcher_exe, pyw_cmd):
        """Registers Jarvis VFX Pipeline in Windows Settings -> Apps -> Installed apps."""
        if os.name != "nt":
            return
        try:
            import winreg
            import datetime

            total_bytes = 0
            for root, _, files in os.walk(install_dir):
                for fn in files:
                    try:
                        total_bytes += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
            size_kb = max(1, total_bytes // 1024)

            ico_files = glob.glob(os.path.join(install_dir, "icon", "*.ico"))
            display_icon = ico_files[0] if ico_files else (f"{launcher_exe},0" if use_exe else "")

            uninst_exe = os.path.join(install_dir, "Uninstall.exe")
            uninst_py = os.path.join(install_dir, "uninstall_wizard.py")
            if os.path.isfile(uninst_exe):
                uninst_cmd = f'"{uninst_exe}"'
                quiet_cmd = f'"{uninst_exe}" --quiet'
            else:
                uninst_cmd = f'"{pyw_cmd}" "{uninst_py}"'
                quiet_cmd = f'"{pyw_cmd}" "{uninst_py}" --quiet'

            install_date = datetime.datetime.now().strftime("%Y%m%d")

            # Write to HKLM (all users) when elevated; fall back to HKCU (current user) otherwise
            reg_key = None
            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    reg_key = winreg.CreateKeyEx(root, UNINSTALL_REG_SUBKEY, 0, winreg.KEY_SET_VALUE)
                    break
                except PermissionError:
                    continue
            if reg_key is None:
                return

            with reg_key:
                winreg.SetValueEx(reg_key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
                winreg.SetValueEx(reg_key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
                winreg.SetValueEx(reg_key, "Publisher", 0, winreg.REG_SZ, APP_PUBLISHER)
                if display_icon:
                    winreg.SetValueEx(reg_key, "DisplayIcon", 0, winreg.REG_SZ, display_icon)
                winreg.SetValueEx(reg_key, "InstallLocation", 0, winreg.REG_SZ, install_dir)
                winreg.SetValueEx(reg_key, "InstallDate", 0, winreg.REG_SZ, install_date)
                winreg.SetValueEx(reg_key, "EstimatedSize", 0, winreg.REG_DWORD, int(size_kb))
                winreg.SetValueEx(reg_key, "UninstallString", 0, winreg.REG_SZ, uninst_cmd)
                winreg.SetValueEx(reg_key, "QuietUninstallString", 0, winreg.REG_SZ, quiet_cmd)
                winreg.SetValueEx(reg_key, "NoModify", 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(reg_key, "NoRepair", 0, winreg.REG_DWORD, 1)
        except Exception:
            pass

    def launch_pipeline(self):
        launcher_exe = os.path.join(self.final_install_dir, "JarvisPipe.exe")
        if os.path.isfile(launcher_exe):
            subprocess.Popen([launcher_exe], cwd=self.final_install_dir)
            self.destroy()
            return

        main_script = os.path.join(self.final_install_dir, "main.py")
        sys_py, sys_pyw = find_system_python()
        runner = sys_pyw or sys_py
        if not runner:
            messagebox.showwarning(
                "Python Required",
                "Python 3 was not found on this machine.\nInstall Python 3 first, then double-click the Desktop shortcut."
            )
            return
        subprocess.Popen([runner, main_script], cwd=self.final_install_dir)
        self.destroy()


if __name__ == "__main__":
    app = JarvisSetupWizard()
    app.mainloop()
