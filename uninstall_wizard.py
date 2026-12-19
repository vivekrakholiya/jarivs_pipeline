import os
import sys
import glob
import shutil
import threading
import subprocess
import tkinter as tk
from tkinter import ttk, messagebox

APP_NAME = "Jarvis VFX Pipeline"
UNINSTALL_REG_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\JarvisVFXPipeline"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

IS_FROZEN = getattr(sys, "frozen", False)
INSTALL_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if IS_FROZEN
    else os.path.dirname(os.path.abspath(__file__))
)

BG_MAIN = "#0f141e"
BG_PANEL = "#161c28"
BG_BAR = "#121722"
BORDER_SUBTLE = "#263042"
TEXT_PRIMARY = "#f8fafc"
TEXT_BODY = "#cbd5e1"
TEXT_MUTED = "#94a3b8"
ACCENT_RED = "#dc2626"
ACCENT_RED_HOVER = "#b91c1c"
BTN_SEC_BG = "#1f2937"
BTN_SEC_HOVER = "#2d3a4d"


def _enable_dark_title_bar(window):
    if os.name != "nt":
        return
    try:
        import ctypes
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        val = ctypes.c_int(1)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


def _is_safe_uninstall_dir(path):
    """Safety guard: never allow deleting a drive root, Program Files root, Windows dir, or home dir."""
    if not path or not os.path.isdir(path):
        return False
    abs_p = os.path.normcase(os.path.abspath(path).rstrip("\\/"))
    blocked = {
        os.path.normcase(os.path.splitdrive(abs_p)[0]),
        os.path.normcase(os.path.expanduser("~").rstrip("\\/")),
        os.path.normcase(os.environ.get("ProgramFiles", r"C:\Program Files").rstrip("\\/")),
        os.path.normcase(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)").rstrip("\\/")),
        os.path.normcase(os.environ.get("SystemRoot", r"C:\Windows").rstrip("\\/")),
    }
    if abs_p in blocked:
        return False
    # Must contain at least one known Jarvis Pipe marker file
    markers = ("JarvisPipe.exe", "main.py", "studio_config.py", "Uninstall.exe", "uninstall_wizard.py")
    return any(os.path.isfile(os.path.join(path, m)) for m in markers)


def perform_uninstall(install_dir, progress_cb=None):
    """Performs full clean uninstallation of Jarvis VFX Pipeline."""
    def _prog(pct, msg):
        if progress_cb:
            progress_cb(pct, msg)

    _prog(10, "Stopping running Jarvis VFX Pipeline processes...")
    if os.name == "nt":
        for img in ("JarvisPipe.exe",):
            try:
                subprocess.run(
                    ["taskkill", "/F", "/IM", img],
                    capture_output=True, text=True, creationflags=NO_WINDOW, timeout=8
                )
            except Exception:
                pass

    _prog(30, "Removing Desktop & Start Menu shortcuts...")
    if os.name == "nt":
        # Desktop shortcut (current user + public)
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True, text=True, creationflags=NO_WINDOW, timeout=5
            )
            desk = (res.stdout or "").strip()
            if desk:
                lnk = os.path.join(desk, "Jarvis VFX Pipeline.lnk")
                if os.path.isfile(lnk):
                    os.remove(lnk)
        except Exception:
            pass

        # Start Menu folder (user + All Users)
        start_candidates = [
            os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME),
            os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "Microsoft", "Windows", "Start Menu", "Programs", APP_NAME),
        ]
        for sm in start_candidates:
            if sm and os.path.isdir(sm):
                shutil.rmtree(sm, ignore_errors=True)

        # Startup VBS fallback
        startup_vbs = os.path.join(
            os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "JarvisVFXLauncher.vbs"
        )
        if os.path.isfile(startup_vbs):
            try:
                os.remove(startup_vbs)
            except Exception:
                pass

    _prog(50, "Removing 'pipe' command and Windows Startup entries...")
    if os.name == "nt":
        pipe_bat = os.path.join(os.environ.get("USERPROFILE", ""), "AppData", "Local", "Microsoft", "WindowsApps", "pipe.bat")
        if os.path.isfile(pipe_bat):
            try:
                os.remove(pipe_bat)
            except Exception:
                pass

        import winreg
        # Remove HKCU Run entry
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as k:
                try:
                    winreg.DeleteValue(k, "JarvisVFXLauncher")
                except FileNotFoundError:
                    pass
        except Exception:
            pass

        # Remove <install_dir>\cloudflared from User PATH
        cf_norm = os.path.normcase(os.path.normpath(os.path.join(install_dir, "cloudflared")))
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                cur_path, reg_type = winreg.QueryValueEx(k, "Path")
                parts = [p.strip() for p in cur_path.split(";") if p.strip()]
                new_parts = [p for p in parts if os.path.normcase(os.path.normpath(p)) != cf_norm]
                if len(new_parts) != len(parts):
                    winreg.SetValueEx(k, "Path", 0, reg_type, ";".join(new_parts))
        except Exception:
            pass

    _prog(70, "Removing Installed Apps registry entry...")
    if os.name == "nt":
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                winreg.DeleteKey(root, UNINSTALL_REG_SUBKEY)
            except Exception:
                pass

    _prog(88, "Removing application files...")
    if _is_safe_uninstall_dir(install_dir):
        my_exe = os.path.normcase(os.path.abspath(sys.executable)) if IS_FROZEN else ""
        # Delete everything we can right now (skipping running Uninstall.exe itself)
        for entry in os.listdir(install_dir):
            full = os.path.join(install_dir, entry)
            if my_exe and os.path.normcase(os.path.abspath(full)) == my_exe:
                continue
            try:
                if os.path.isdir(full):
                    shutil.rmtree(full, ignore_errors=True)
                else:
                    os.remove(full)
            except Exception:
                pass

        # Schedule self-removal of Uninstall.exe and the empty install folder after exit
        if os.name == "nt":
            safe_dir = os.path.abspath(install_dir).replace('"', "")
            subprocess.Popen(
                ["cmd", "/c", f'ping 127.0.0.1 -n 3 >nul & rd /s /q "{safe_dir}"'],
                creationflags=NO_WINDOW,
                cwd=os.environ.get("TEMP", r"C:\Windows\Temp"),
            )

    _prog(100, f"{APP_NAME} has been uninstalled.")


class JarvisUninstallWizard(tk.Tk):
    WIN_W = 480
    WIN_H = 290

    def __init__(self):
        super().__init__()
        self.title(f"Uninstall {APP_NAME}")
        self.configure(bg=BG_MAIN)
        self.resizable(False, False)

        for ico_dir in (os.path.join(INSTALL_DIR, "icon"), INSTALL_DIR):
            icos = glob.glob(os.path.join(ico_dir, "*.ico"))
            if icos:
                try:
                    self.iconbitmap(icos[0])
                    break
                except Exception:
                    pass

        self.uninstalling = False
        self.done = False

        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(
            "Red.Horizontal.TProgressbar",
            troughcolor="#0b0f17",
            background=ACCENT_RED,
            bordercolor=BORDER_SUBTLE,
            lightcolor="#ef4444",
            darkcolor=ACCENT_RED_HOVER,
            thickness=10,
        )

        self._build_ui()
        self._center()
        _enable_dark_title_bar(self)

    def _center(self):
        self.update_idletasks()
        x = max(0, (self.winfo_screenwidth() - self.WIN_W) // 2)
        y = max(0, (self.winfo_screenheight() - self.WIN_H) // 2)
        self.geometry(f"{self.WIN_W}x{self.WIN_H}+{x}+{y}")

    def _build_ui(self):
        hdr = tk.Frame(self, bg=BG_PANEL, height=58)
        hdr.pack(side="top", fill="x")
        hdr.pack_propagate(False)
        tk.Label(
            hdr, text=f"Uninstall {APP_NAME}", bg=BG_PANEL, fg=TEXT_PRIMARY,
            font=("Segoe UI", 11, "bold"), anchor="w", padx=20
        ).pack(fill="x", pady=(10, 0))
        tk.Label(
            hdr, text="Remove Jarvis VFX Pipeline from your computer.", bg=BG_PANEL, fg=TEXT_MUTED,
            font=("Segoe UI", 8), anchor="w", padx=20
        ).pack(fill="x")
        tk.Frame(self, bg=BORDER_SUBTLE, height=1).pack(side="top", fill="x")

        # Bottom bar
        bar_wrap = tk.Frame(self, bg=BG_BAR)
        bar_wrap.pack(side="bottom", fill="x")
        tk.Frame(bar_wrap, bg=BORDER_SUBTLE, height=1).pack(fill="x")
        bar = tk.Frame(bar_wrap, bg=BG_BAR, padx=16, pady=10)
        bar.pack(fill="x")

        self.btn_cancel = tk.Button(
            bar, text="Cancel", width=10, command=self._on_cancel,
            bg=BTN_SEC_BG, fg=TEXT_PRIMARY, activebackground=BTN_SEC_HOVER, activeforeground="#ffffff",
            relief="flat", bd=0, padx=10, pady=5, font=("Segoe UI", 9), cursor="hand2"
        )
        self.btn_cancel.pack(side="right", padx=(8, 0))

        self.btn_action = tk.Button(
            bar, text="Uninstall", width=11, command=self._on_uninstall,
            bg=ACCENT_RED, fg="#ffffff", activebackground=ACCENT_RED_HOVER, activeforeground="#ffffff",
            relief="flat", bd=0, padx=10, pady=5, font=("Segoe UI", 9, "bold"), cursor="hand2"
        )
        self.btn_action.pack(side="right")

        # Body
        body = tk.Frame(self, bg=BG_MAIN, padx=22, pady=20)
        body.pack(fill="both", expand=True)

        self.lbl_msg = tk.Label(
            body,
            text=(
                f"Are you sure you want to completely remove {APP_NAME} and its shortcuts?\n\n"
                f"Install Folder:\n{INSTALL_DIR}\n\n"
                "Your VFX project folders (on D:\\, etc.) will NOT be touched."
            ),
            bg=BG_MAIN, fg=TEXT_BODY, font=("Segoe UI", 9),
            anchor="w", justify="left", wraplength=430
        )
        self.lbl_msg.pack(fill="x", pady=(0, 14))

        self.progress = ttk.Progressbar(body, style="Red.Horizontal.TProgressbar", mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(4, 6))

        self.lbl_status = tk.Label(body, text="Ready to uninstall.", bg=BG_MAIN, fg=TEXT_MUTED, font=("Segoe UI", 8), anchor="w")
        self.lbl_status.pack(fill="x")

    def _on_cancel(self):
        if not self.uninstalling:
            self.destroy()

    def _on_uninstall(self):
        if self.done:
            self.destroy()
            return
        if self.uninstalling:
            return
        self.uninstalling = True
        self.btn_action.config(state="disabled", text="Removing...")
        self.btn_cancel.config(state="disabled")

        def _cb(pct, msg):
            self.after(0, lambda p=pct, m=msg: (
                self.progress.configure(value=p),
                self.lbl_status.config(text=m),
            ))

        def _work():
            try:
                perform_uninstall(INSTALL_DIR, progress_cb=_cb)
                self.done = True
                self.after(0, lambda: (
                    self.lbl_msg.config(text=f"{APP_NAME} has been successfully removed from your computer.\n\nClick Close to finish."),
                    self.btn_action.config(state="normal", text="Close", bg="#0284c7", activebackground="#0369a1"),
                ))
            except Exception as e:
                err = str(e)
                self.after(0, lambda: (
                    messagebox.showerror("Uninstall Error", err),
                    self.btn_action.config(state="normal", text="Retry"),
                    self.btn_cancel.config(state="normal"),
                ))
            finally:
                self.uninstalling = False

        threading.Thread(target=_work, daemon=True).start()


if __name__ == "__main__":
    if "--quiet" in sys.argv or "/S" in sys.argv:
        perform_uninstall(INSTALL_DIR)
    else:
        app = JarvisUninstallWizard()
        app.mainloop()
