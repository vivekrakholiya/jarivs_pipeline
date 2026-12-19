import sys
import os
import json
import subprocess
import re
import threading
import webbrowser
import datetime

try:
    from PyQt6.QtWidgets import (
        QApplication, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
        QPushButton, QToolButton, QLabel, QMessageBox, QFileDialog, QListWidget,
        QListWidgetItem, QAbstractItemView, QScrollArea, QDialog,
        QLineEdit, QFormLayout, QComboBox, QFrame, QCompleter, QMenu,
        QInputDialog, QTabWidget, QCheckBox, QTextBrowser,
        QStackedWidget, QButtonGroup, QSizePolicy, QSystemTrayIcon
    )
    from PyQt6.QtCore import Qt, QSize, QTimer, QEvent, QRectF, QPointF
    from PyQt6.QtGui import QFont, QIcon, QPixmap, QPainter, QColor, QPen, QPainterPath
    from PyQt6.QtNetwork import QLocalServer, QLocalSocket
except ImportError:
    from PySide6.QtWidgets import (
        QApplication, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
        QPushButton, QToolButton, QLabel, QMessageBox, QFileDialog, QListWidget,
        QListWidgetItem, QAbstractItemView, QScrollArea, QDialog,
        QLineEdit, QFormLayout, QComboBox, QFrame, QCompleter, QMenu,
        QInputDialog, QTabWidget, QCheckBox, QTextBrowser,
        QStackedWidget, QButtonGroup, QSizePolicy, QSystemTrayIcon
    )
    from PySide6.QtCore import Qt, QSize, QTimer, QEvent, QRectF, QPointF
    from PySide6.QtGui import QFont, QIcon, QPixmap, QPainter, QColor, QPen, QPainterPath
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

import studio_config

BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
DATA_FILE = os.path.join(BASE_DIR, 'launcher_data.json')
PROJECTS_FILE = os.path.join(BASE_DIR, 'projects_data.json')
SETTINGS_FILE = os.path.join(BASE_DIR, 'launcher_settings.json')
ICONS_DIR = os.path.join(BASE_DIR, 'icon')
NUKE_TOOLS_DIR = os.path.join(BASE_DIR, 'nuke_tools')
HOUDINI_TOOLS_DIR = os.path.join(BASE_DIR, 'houdini_tools')
BLENDER_TOOLS_DIR = os.path.join(BASE_DIR, 'blender_tools')


def _get_windows_startup_cmd():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    py_dir = os.path.dirname(os.path.abspath(sys.executable))
    pyw = os.path.join(py_dir, "pythonw.exe")
    exe = pyw if os.path.isfile(pyw) else sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}" --background'


def _get_startup_vbs_path():
    appdata = os.environ.get("APPDATA") or ""
    if not appdata:
        return ""
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "JarvisVFXPipeline.vbs")


def _is_windows_startup_enabled():
    if os.name != "nt":
        return False
    vbs = _get_startup_vbs_path()
    if vbs and os.path.isfile(vbs):
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, "JarvisVFXPipeline")
            return bool(val)
    except Exception:
        return False


def _set_windows_startup(enabled):
    if os.name != "nt":
        return False
    ok = False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, "JarvisVFXPipeline", 0, winreg.REG_SZ, _get_windows_startup_cmd())
            else:
                try:
                    winreg.DeleteValue(k, "JarvisVFXPipeline")
                except FileNotFoundError:
                    pass
        ok = True
    except Exception:
        pass

    vbs = _get_startup_vbs_path()
    if vbs:
        try:
            if enabled and not ok:
                os.makedirs(os.path.dirname(vbs), exist_ok=True)
                cmd = _get_windows_startup_cmd().replace('"', '""')
                with open(vbs, "w", encoding="utf-8") as f:
                    f.write(f'CreateObject("WScript.Shell").Run "{cmd}", 0, False\n')
                ok = True
            elif not enabled and os.path.isfile(vbs):
                os.remove(vbs)
                ok = True
        except Exception:
            pass
    return ok

DEFAULT_DATA = [
    {"name": "Nuke", "path": r"C:\Program Files\Nuke14.0v5\Nuke14.0.exe", "icon": ""},
    {"name": "Houdini", "path": r"C:\Program Files\Side Effects Software\Houdini 19.5.640\bin\houdini.exe", "icon": ""},
    {"name": "Blender", "path": r"C:\Program Files\Blender Foundation\Blender 4.0\blender.exe", "icon": ""}
]


class StudioLoginDialog(QDialog):
    """Studio authentication dialog shown when session is logged out or user was removed."""

    def __init__(self, studio_cfg, reason="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Jarvis Studio — Sign In")
        self.setFixedWidth(430)
        self.studio_cfg = dict(studio_cfg or {})
        self.authenticated_user = None

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(20, 18, 20, 18)

        sname = self.studio_cfg.get("studio_name") or "Jarvis Studio"
        sid = self.studio_cfg.get("studio_id") or ""
        title = QLabel(f"🏢 {sname}  ({sid})")
        title.setStyleSheet("font-size: 14px; font-weight: bold; color: #38bdf8;")
        layout.addWidget(title)

        if reason:
            err_lbl = QLabel(reason)
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet("background-color: #3f1d24; color: #fca5a5; padding: 8px; border-radius: 4px; font-size: 11px;")
            layout.addWidget(err_lbl)

        form = QFormLayout()
        self.user_edit = QLineEdit()
        self.user_edit.setMinimumHeight(30)
        self.user_edit.setText(self.studio_cfg.get("username", ""))
        self.pin_edit = QLineEdit()
        self.pin_edit.setMinimumHeight(30)
        self.pin_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pin_edit.setPlaceholderText("Enter your Studio Password / PIN...")
        form.addRow("Username:", self.user_edit)
        form.addRow("Password / PIN:", self.pin_edit)
        layout.addLayout(form)
        if self.user_edit.text().strip():
            self.pin_edit.setFocus()

        self.status_lbl = QLabel("")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("font-size: 11px; color: #94a3b8;")
        layout.addWidget(self.status_lbl)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.login_btn = QPushButton("Sign In")
        self.login_btn.setStyleSheet("background-color: #16a34a; color: white; font-weight: bold; padding: 7px 16px; border-radius: 4px;")
        self.login_btn.clicked.connect(self.on_login)
        btn_row.addWidget(self.login_btn)

        exit_btn = QPushButton("Exit")
        exit_btn.setStyleSheet("padding: 7px 14px; border-radius: 4px;")
        exit_btn.clicked.connect(self.reject)
        btn_row.addWidget(exit_btn)
        layout.addLayout(btn_row)

    def on_login(self):
        uname = self.user_edit.text().strip()
        pin = self.pin_edit.text().strip()
        if not uname:
            self.status_lbl.setText("Username is required.")
            self.status_lbl.setStyleSheet("color: #f87171;")
            return
        self.login_btn.setEnabled(False)
        is_local = studio_config.is_local_studio(self.studio_cfg)
        self.status_lbl.setText("Verifying against Local Studio..." if is_local else "Verifying against Studio on Google Drive...")
        self.status_lbl.setStyleSheet("color: #fbbf24;")
        QApplication.processEvents()
        try:
            remote = studio_config.fetch_remote_studio_config(
                webapp_url=self.studio_cfg.get("webapp_url"),
                folder_id=self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link"),
                timeout=20,
            )
            ok, err, rec = studio_config.verify_studio_user_credentials(uname, pin, remote)
            if not ok:
                self.status_lbl.setText(err)
                self.status_lbl.setStyleSheet("color: #f87171;")
                return
            self.studio_cfg["configured"] = True
            self.studio_cfg["mode"] = "studio"
            if is_local:
                self.studio_cfg["studio_mode"] = "local"
            self.studio_cfg["username"] = rec["username"]
            self.studio_cfg["role"] = "admin" if rec.get("is_admin") else "artist"
            self.studio_cfg["studio_name"] = remote.get("studio_name") or self.studio_cfg.get("studio_name", "")
            if remote.get("relay_url"):
                self.studio_cfg["relay_url"] = str(remote.get("relay_url")).strip().rstrip("/")
            self.studio_cfg["session_valid"] = True
            studio_config.save_studio_config(self.studio_cfg)
            self.authenticated_user = rec["username"]
            self.accept()
        except Exception as e:
            self.status_lbl.setText(f"Could not connect to Studio: {e}")
            self.status_lbl.setStyleSheet("color: #f87171;")
        finally:
            self.login_btn.setEnabled(True)


class StudioConnectDialog(QDialog):
    """Allows Standalone or Studio users to log in to a Studio (Cloud or Local LAN) OR configure a Studio directly (Admin)."""

    def __init__(self, current_cfg=None, default_user="", license_key="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Jarvis Studio — Connect or Configure")
        self.setMinimumWidth(520)
        self.result_cfg = None
        self.license_key = license_key or ""
        cfg = current_cfg or {}
        cur_is_local = studio_config.is_local_studio(cfg)
        cur_local_path = studio_config.get_local_studio_path(cfg) if cur_is_local else ""

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        is_admin_or_standalone = (not cfg.get("configured")) or (cfg.get("role") == "admin")

        # Tab 1: Studio User Login
        tab_login = QWidget()
        l_lay = QVBoxLayout(tab_login)
        l_form = QFormLayout()

        self.login_mode_combo = QComboBox()
        self.login_mode_combo.addItem("☁️ Cloud Studio (Google Drive)", "cloud")
        self.login_mode_combo.addItem("🏢 Local Studio (LAN / Shared Folder)", "local")
        self.login_mode_combo.setCurrentIndex(1 if cur_is_local else 0)
        l_form.addRow("Studio Mode:", self.login_mode_combo)

        # Never pre-fill Cloud Studio Key for non-admin artists (contains Drive/Script URLs)
        prefill_key = (cfg.get("studio_key", "") if (is_admin_or_standalone and not cur_is_local) else "")
        self.key_edit = QLineEdit(prefill_key)
        self.key_edit.setPlaceholderText("Paste JSTUDIO-... key shared by your Admin")
        self.key_row_lbl = QLabel("Studio Login Key:")
        l_form.addRow(self.key_row_lbl, self.key_edit)

        self.login_local_path_row = QWidget()
        ll_h = QHBoxLayout(self.login_local_path_row)
        ll_h.setContentsMargins(0, 0, 0, 0)
        ll_h.setSpacing(6)
        self.login_local_path_edit = QLineEdit(cur_local_path)
        self.login_local_path_edit.setPlaceholderText(r"Shared LAN folder (e.g. \\SERVER\JarvisStudio or Z:\Studio)")
        self.login_local_browse_btn = QPushButton("Browse...")
        self.login_local_browse_btn.setFixedWidth(82)
        self.login_local_browse_btn.clicked.connect(lambda: self._browse_local_folder(self.login_local_path_edit))
        ll_h.addWidget(self.login_local_path_edit, stretch=1)
        ll_h.addWidget(self.login_local_browse_btn)
        self.login_local_lbl = QLabel("Local Studio Folder:")
        l_form.addRow(self.login_local_lbl, self.login_local_path_row)

        self.login_user_edit = QLineEdit(cfg.get("username") or default_user)
        self.login_pin_edit = QLineEdit()
        self.login_pin_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.login_pin_edit.setPlaceholderText("Password / PIN assigned by Admin")

        l_form.addRow("Username:", self.login_user_edit)
        l_form.addRow("Password / PIN:", self.login_pin_edit)
        l_lay.addLayout(l_form)

        self.login_status = QLabel("Enter your Admin's Studio Key and credentials to join the Studio.")
        self.login_status.setWordWrap(True)
        self.login_status.setStyleSheet("color: #94a3b8; font-size: 11px;")
        l_lay.addWidget(self.login_status)

        l_btn_row = QHBoxLayout()
        l_btn_row.addStretch()
        self.btn_do_login = QPushButton("Sign In to Studio")
        self.btn_do_login.setStyleSheet("background-color: #16a34a; color: white; font-weight: bold; padding: 7px 16px; border-radius: 4px;")
        self.btn_do_login.clicked.connect(self.on_studio_login)
        l_btn_row.addWidget(self.btn_do_login)
        l_lay.addLayout(l_btn_row)
        tabs.addTab(tab_login, "🔑 Login to Studio User")

        self.login_mode_combo.currentIndexChanged.connect(self._update_login_mode_ui)
        self._update_login_mode_ui()

        # Tab 2: Configure Studio Directly (Admin)
        tab_admin = QWidget()
        a_lay = QVBoxLayout(tab_admin)
        a_form = QFormLayout()

        self.adm_mode_combo = QComboBox()
        self.adm_mode_combo.addItem("☁️ Cloud Studio (Google Drive)", "cloud")
        self.adm_mode_combo.addItem("🏢 Local Studio (LAN / Shared Folder)", "local")
        self.adm_mode_combo.setCurrentIndex(1 if cur_is_local else 0)
        a_form.addRow("Studio Mode:", self.adm_mode_combo)

        self.adm_sname = QLineEdit(cfg.get("studio_name", ""))
        self.adm_sname.setPlaceholderText("e.g. Jarvis VFX Studio")
        self.adm_sid = QLineEdit(cfg.get("studio_id") or studio_config.generate_studio_id(self.license_key))
        self.adm_sid.setReadOnly(True)
        self.adm_sid.setStyleSheet("background-color: #26282a; color: #94a3b8;")

        self.adm_local_row = QWidget()
        al_h = QHBoxLayout(self.adm_local_row)
        al_h.setContentsMargins(0, 0, 0, 0)
        al_h.setSpacing(6)
        self.adm_local_path = QLineEdit(cur_local_path)
        self.adm_local_path.setPlaceholderText(r"Shared LAN folder (e.g. \\SERVER\JarvisStudio or Z:\Studio)")
        self.adm_local_browse_btn = QPushButton("Browse...")
        self.adm_local_browse_btn.setFixedWidth(82)
        self.adm_local_browse_btn.clicked.connect(lambda: self._browse_local_folder(self.adm_local_path))
        al_h.addWidget(self.adm_local_path, stretch=1)
        al_h.addWidget(self.adm_local_browse_btn)
        self.adm_local_lbl = QLabel("Local Studio Folder:")

        self.adm_gfolder = QLineEdit("" if cur_is_local else cfg.get("gdrive_folder_link", ""))
        self.adm_gfolder.setPlaceholderText("Google Drive Shared Studio Folder URL or ID")
        self.adm_gfolder_lbl = QLabel("Google Drive Folder:")
        self.adm_wurl = QLineEdit("" if cur_is_local else cfg.get("webapp_url", ""))
        self.adm_wurl.setPlaceholderText("https://script.google.com/macros/s/.../exec")
        self.adm_wurl_lbl = QLabel("Google Script URL:")
        self.adm_relay_url = QLineEdit(cfg.get("relay_url", ""))
        self.adm_relay_url.setPlaceholderText("(Optional) https://....trycloudflare.com or custom Relay URL")
        self.adm_relay_lbl = QLabel("Cloudflare Relay URL:")
        self.adm_user = QLineEdit(cfg.get("username") or default_user or "admin")
        self.adm_pin = QLineEdit()
        self.adm_pin.setEchoMode(QLineEdit.EchoMode.Password)
        self.adm_pin.setPlaceholderText("Admin Password / PIN")

        a_form.addRow("Studio Name:", self.adm_sname)
        a_form.addRow("Unique Studio ID:", self.adm_sid)
        a_form.addRow(self.adm_local_lbl, self.adm_local_row)
        a_form.addRow(self.adm_gfolder_lbl, self.adm_gfolder)
        a_form.addRow(self.adm_wurl_lbl, self.adm_wurl)
        a_form.addRow(self.adm_relay_lbl, self.adm_relay_url)
        a_form.addRow("Admin Username:", self.adm_user)
        a_form.addRow("Admin Password/PIN:", self.adm_pin)
        a_lay.addLayout(a_form)

        self.adm_status = QLabel("Initializes Studio on Google Drive and generates your shareable Studio Key.")
        self.adm_status.setWordWrap(True)
        self.adm_status.setStyleSheet("color: #94a3b8; font-size: 11px;")
        a_lay.addWidget(self.adm_status)

        a_btn_row = QHBoxLayout()
        a_btn_row.addStretch()
        self.btn_do_admin = QPushButton("🚀 Configure && Connect Studio")
        self.btn_do_admin.setStyleSheet("background-color: #0ea5e9; color: white; font-weight: bold; padding: 7px 16px; border-radius: 4px;")
        self.btn_do_admin.clicked.connect(self.on_admin_configure)
        a_btn_row.addWidget(self.btn_do_admin)
        a_lay.addLayout(a_btn_row)
        if is_admin_or_standalone:
            tabs.addTab(tab_admin, "🏢 Configure Studio Directly (Admin)")

        self.adm_mode_combo.currentIndexChanged.connect(self._update_admin_mode_ui)
        self._update_admin_mode_ui()

        layout.addWidget(tabs)

    def _browse_local_folder(self, target_edit):
        start_dir = target_edit.text().strip() or os.path.expanduser("~")
        if not os.path.isdir(start_dir):
            start_dir = ""
        folder = QFileDialog.getExistingDirectory(self, "Select Shared Local / Network Studio Folder", start_dir)
        if folder:
            target_edit.setText(folder)

    def _update_login_mode_ui(self):
        is_local = (self.login_mode_combo.currentData() == "local")
        self.key_row_lbl.setVisible(not is_local)
        self.key_edit.setVisible(not is_local)
        self.login_local_lbl.setVisible(is_local)
        self.login_local_path_row.setVisible(is_local)
        if is_local:
            self.login_status.setText("Select your Studio's shared network folder (or paste a Local Studio Key), then sign in with your Username & Password.")
        else:
            self.login_status.setText("Enter your Admin's Studio Key and credentials to join the Studio.")
        self.login_status.setStyleSheet("color: #94a3b8; font-size: 11px;")

    def _update_admin_mode_ui(self):
        is_local = (self.adm_mode_combo.currentData() == "local")
        self.adm_local_lbl.setVisible(is_local)
        self.adm_local_row.setVisible(is_local)
        self.adm_gfolder_lbl.setVisible(not is_local)
        self.adm_gfolder.setVisible(not is_local)
        self.adm_wurl_lbl.setVisible(not is_local)
        self.adm_wurl.setVisible(not is_local)
        self.adm_relay_lbl.setVisible(not is_local)
        self.adm_relay_url.setVisible(not is_local)
        if is_local:
            self.adm_status.setText("Initializes Studio on your Local / LAN shared folder — no Google Drive required. Artists connect directly with Username & Password.")
        else:
            self.adm_status.setText("Initializes Studio on Google Drive and generates your shareable Studio Key.")
        self.adm_status.setStyleSheet("color: #94a3b8; font-size: 11px;")

    def on_studio_login(self):
        is_local_tab = (self.login_mode_combo.currentData() == "local")
        uname = self.login_user_edit.text().strip()
        pin = self.login_pin_edit.text().strip()

        if is_local_tab:
            raw_loc = self.login_local_path_edit.text().strip()
            if not raw_loc or not uname:
                self.login_status.setText("Local Studio Folder and Username are required.")
                self.login_status.setStyleSheet("color: #f87171;")
                return
            self.btn_do_login.setEnabled(False)
            self.login_status.setText("Connecting to Local Studio...")
            self.login_status.setStyleSheet("color: #fbbf24;")
            QApplication.processEvents()
            try:
                expected_sid = ""
                if raw_loc.startswith("JSTUDIO-") or raw_loc.startswith("JPIPE-"):
                    decoded = studio_config.decode_studio_key(raw_loc)
                    local_path = decoded.get("local_studio_path") or decoded.get("folder_id") or ""
                    expected_sid = decoded.get("studio_id") or ""
                else:
                    local_path = studio_config._normalize_local_path(raw_loc)
                if not local_path or not os.path.isdir(os.path.normpath(local_path)):
                    raise RuntimeError(f"Local Studio folder not found or unreachable: {local_path}")
                wurl = studio_config.make_local_studio_url(local_path)
                remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=local_path, timeout=15)
                if not remote or not remote.get("studio_id"):
                    raise RuntimeError("Studio config (_Studio_Config/_studio_config.json) not found in that folder. Ask your Admin to initialize it first.")
                if expected_sid and remote["studio_id"] != expected_sid:
                    raise RuntimeError("Studio ID mismatch between Studio Key and Local Studio folder.")
                ok, err, rec = studio_config.verify_studio_user_credentials(uname, pin, remote)
                if not ok:
                    raise RuntimeError(err)

                skey = studio_config.encode_studio_key(
                    remote["studio_id"],
                    remote.get("studio_name") or "Local Studio",
                    wurl,
                    local_path,
                    studio_mode="local",
                )
                self.result_cfg = {
                    "configured": True,
                    "studio_mode": "local",
                    "local_studio_path": local_path,
                    "role": "admin" if rec.get("is_admin") else "artist",
                    "studio_id": remote["studio_id"],
                    "studio_name": remote.get("studio_name") or "Local Studio",
                    "webapp_url": wurl,
                    "gdrive_folder_link": local_path,
                    "gdrive_folder_id": local_path,
                    "relay_url": (remote.get("relay_url") or "").strip().rstrip("/"),
                    "studio_key": skey,
                    "username": rec["username"],
                    "session_valid": True,
                }
                studio_config.save_studio_config(self.result_cfg)
                self.accept()
            except Exception as e:
                self.login_status.setText(str(e))
                self.login_status.setStyleSheet("color: #f87171;")
            finally:
                self.btn_do_login.setEnabled(True)
            return

        raw_key = self.key_edit.text().strip()
        if not raw_key or not uname:
            self.login_status.setText("Studio Key and Username are required.")
            self.login_status.setStyleSheet("color: #f87171;")
            return
        self.btn_do_login.setEnabled(False)
        self.login_status.setText("Connecting to Studio...")
        self.login_status.setStyleSheet("color: #fbbf24;")
        QApplication.processEvents()
        try:
            decoded = studio_config.decode_studio_key(raw_key)
            is_dec_local = (decoded.get("studio_mode") == "local")
            remote = studio_config.fetch_remote_studio_config(
                webapp_url=decoded["webapp_url"], folder_id=decoded["folder_id"], timeout=20
            )
            if not remote or not remote.get("studio_id"):
                raise RuntimeError("Studio config not found in " + ("Local Studio folder." if is_dec_local else "Google Drive folder."))
            if decoded.get("studio_id") and remote["studio_id"] != decoded["studio_id"]:
                raise RuntimeError("Studio ID mismatch between Studio Key and Studio config.")
            ok, err, rec = studio_config.verify_studio_user_credentials(uname, pin, remote)
            if not ok:
                raise RuntimeError(err)

            self.result_cfg = {
                "configured": True,
                "studio_mode": "local" if is_dec_local else "cloud",
                "local_studio_path": decoded.get("local_studio_path", "") if is_dec_local else "",
                "role": "admin" if rec.get("is_admin") else "artist",
                "studio_id": remote["studio_id"],
                "studio_name": remote.get("studio_name") or decoded.get("studio_name", "Studio"),
                "webapp_url": decoded["webapp_url"],
                "gdrive_folder_link": remote.get("gdrive_folder_link") or decoded["folder_id"],
                "gdrive_folder_id": decoded["folder_id"],
                "relay_url": (remote.get("relay_url") or decoded.get("relay_url") or "").strip().rstrip("/"),
                "studio_key": raw_key,
                "username": rec["username"],
                "session_valid": True,
            }
            studio_config.save_studio_config(self.result_cfg)
            self.accept()
        except Exception as e:
            self.login_status.setText(str(e))
            self.login_status.setStyleSheet("color: #f87171;")
        finally:
            self.btn_do_login.setEnabled(True)

    def on_admin_configure(self):
        is_local = (self.adm_mode_combo.currentData() == "local")
        sname = self.adm_sname.text().strip()
        sid = self.adm_sid.text().strip()
        uname = self.adm_user.text().strip()
        pin = self.adm_pin.text().strip()

        if is_local:
            raw_local = self.adm_local_path.text().strip()
            if not sname or not raw_local or not uname:
                self.adm_status.setText("Studio Name, Local Studio Folder, and Admin Username are required.")
                self.adm_status.setStyleSheet("color: #f87171;")
                return
            local_path = studio_config._normalize_local_path(raw_local)
            wurl = studio_config.make_local_studio_url(local_path)
            self.btn_do_admin.setEnabled(False)
            self.adm_status.setText("Initializing Local Studio on shared network folder...")
            self.adm_status.setStyleSheet("color: #fbbf24;")
            QApplication.processEvents()
            try:
                studio_config.studio_cloud_request("ping", webapp_url=wurl, folder_id=local_path, timeout=15)
                drive_layout = studio_config.ensure_studio_drive_layout(webapp_url=wurl, folder_id=local_path, timeout=15)
                remote = {}
                try:
                    remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=local_path, timeout=15)
                except Exception:
                    remote = {}
                final_sid = (remote.get("studio_id") or "").strip() or sid
                users = dict(remote.get("users") or {}) if isinstance(remote.get("users"), dict) else {}
                existing_adm = users.get(uname) if isinstance(users.get(uname), dict) else {}
                pin_hash = studio_config.hash_pin(pin) if pin else (existing_adm.get("pin_hash") or studio_config.hash_pin("1234"))
                users[uname] = {
                    "is_admin": True,
                    "can_sync": True,
                    "pin_hash": pin_hash,
                    "assigned_shots": list(existing_adm.get("assigned_shots") or []),
                    "sync_folders": list(existing_adm.get("sync_folders") or []),
                    "sync_keywords": list(existing_adm.get("sync_keywords") or []),
                    "removed": False,
                }
                remote_payload = {
                    "studio_mode": "local",
                    "local_studio_path": local_path,
                    "studio_id": final_sid,
                    "studio_name": sname,
                    "webapp_url": wurl,
                    "gdrive_folder_link": local_path,
                    "gdrive_folder_id": local_path,
                    "gdrive_config_folder_id": drive_layout.get("config_folder_id") or "",
                    "gdrive_projects_folder_id": drive_layout.get("projects_folder_id") or "",
                    "relay_url": "",
                    "users": users,
                    "projects": dict(remote.get("projects") or {}) if isinstance(remote.get("projects"), dict) else {},
                }
                studio_config.push_remote_studio_config(remote_payload, webapp_url=wurl, folder_id=local_path, timeout=15)
                skey = studio_config.encode_studio_key(final_sid, sname, wurl, local_path, studio_mode="local")
                self.result_cfg = {
                    "configured": True,
                    "studio_mode": "local",
                    "local_studio_path": local_path,
                    "role": "admin",
                    "studio_id": final_sid,
                    "studio_name": sname,
                    "webapp_url": wurl,
                    "gdrive_folder_link": local_path,
                    "gdrive_folder_id": local_path,
                    "relay_url": "",
                    "studio_key": skey,
                    "username": uname,
                    "session_valid": True,
                }
                studio_config.save_studio_config(self.result_cfg)
                self.accept()
            except Exception as e:
                self.adm_status.setText(str(e))
                self.adm_status.setStyleSheet("color: #f87171;")
            finally:
                self.btn_do_admin.setEnabled(True)
            return

        gfolder = self.adm_gfolder.text().strip()
        wurl = self.adm_wurl.text().strip()
        if not sname or not gfolder or not wurl or not uname:
            self.adm_status.setText("Studio Name, Google Drive Folder, Google Script URL, and Admin Username are required.")
            self.adm_status.setStyleSheet("color: #f87171;")
            return
        if not wurl.lower().startswith("https://"):
            self.adm_status.setText("Google Script URL must start with https://")
            self.adm_status.setStyleSheet("color: #f87171;")
            return
        self.btn_do_admin.setEnabled(False)
        self.adm_status.setText("Connecting to Google Drive & initializing Studio...")
        self.adm_status.setStyleSheet("color: #fbbf24;")
        QApplication.processEvents()
        try:
            fid = studio_config.extract_gdrive_folder_id(gfolder)
            studio_config.studio_cloud_request("ping", webapp_url=wurl, folder_id=fid, timeout=20)
            drive_layout = studio_config.ensure_studio_drive_layout(webapp_url=wurl, folder_id=fid, timeout=20)
            remote = {}
            try:
                remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            except Exception:
                remote = {}
            final_sid = (remote.get("studio_id") or "").strip() or sid
            final_relay = (self.adm_relay_url.text().strip().rstrip("/") or (remote.get("relay_url") or "").strip().rstrip("/"))
            users = dict(remote.get("users") or {}) if isinstance(remote.get("users"), dict) else {}
            existing_adm = users.get(uname) if isinstance(users.get(uname), dict) else {}
            pin_hash = studio_config.hash_pin(pin) if pin else (existing_adm.get("pin_hash") or studio_config.hash_pin("1234"))
            users[uname] = {
                "is_admin": True,
                "can_sync": True,
                "pin_hash": pin_hash,
                "assigned_shots": list(existing_adm.get("assigned_shots") or []),
                "sync_folders": list(existing_adm.get("sync_folders") or []),
                "sync_keywords": list(existing_adm.get("sync_keywords") or []),
                "removed": False,
            }
            remote_payload = {
                "studio_mode": "cloud",
                "studio_id": final_sid,
                "studio_name": sname,
                "webapp_url": wurl,
                "gdrive_folder_link": gfolder,
                "gdrive_folder_id": fid,
                "gdrive_config_folder_id": drive_layout.get("config_folder_id") or "",
                "gdrive_projects_folder_id": drive_layout.get("projects_folder_id") or "",
                "relay_url": final_relay,
                "users": users,
                "projects": dict(remote.get("projects") or {}) if isinstance(remote.get("projects"), dict) else {},
            }
            studio_config.push_remote_studio_config(remote_payload, webapp_url=wurl, folder_id=fid, timeout=20)
            skey = studio_config.encode_studio_key(final_sid, sname, wurl, gfolder, relay_url=final_relay)
            self.result_cfg = {
                "configured": True,
                "studio_mode": "cloud",
                "local_studio_path": "",
                "role": "admin",
                "studio_id": final_sid,
                "studio_name": sname,
                "webapp_url": wurl,
                "gdrive_folder_link": gfolder,
                "gdrive_folder_id": fid,
                "relay_url": final_relay,
                "studio_key": skey,
                "username": uname,
                "session_valid": True,
            }
            studio_config.save_studio_config(self.result_cfg)
            self.accept()
        except Exception as e:
            self.adm_status.setText(str(e))
            self.adm_status.setStyleSheet("color: #f87171;")
        finally:
            self.btn_do_admin.setEnabled(True)


class SetAssignedProjectsDialog(QDialog):
    """Dialog for Studio Artists to set or modify local paths for assigned Studio projects."""

    def __init__(self, launcher, parent=None):
        super().__init__(parent or launcher)
        self.launcher = launcher
        self.setWindowTitle("Set Assigned Projects")
        self.setMinimumWidth(600)
        self.setMinimumHeight(380)
        self.setStyleSheet("""
            QDialog { background-color: #1e1e1e; color: #e0e0e0; font-family: 'Segoe UI', Arial, sans-serif; }
            QLabel { color: #e0e0e0; }
            QCheckBox { color: #cbd5e1; font-size: 12px; spacing: 6px; }
            QPushButton { background-color: #333333; color: #ffffff; border: 1px solid #444444; padding: 6px 12px; border-radius: 4px; }
            QPushButton:hover { background-color: #444444; }
        """)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header = QLabel(
            "Select local folders for your assigned Studio projects one by one.\n"
            "If you already carry a project's data on a local or external drive, point directly to that folder — existing files will be preserved."
        )
        header.setWordWrap(True)
        header.setStyleSheet("color: #94a3b8; font-size: 12px;")
        layout.addWidget(header)

        self.show_set_cb = QCheckBox("Show already-set projects (to modify path)")
        self.show_set_cb.toggled.connect(self._rebuild_rows)
        layout.addWidget(self.show_set_cb)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("QScrollArea { border: 1px solid #333333; border-radius: 4px; background-color: #161616; }")
        self.rows_host = QWidget()
        self.rows_layout = QVBoxLayout(self.rows_host)
        self.rows_layout.setContentsMargins(10, 10, 10, 10)
        self.rows_layout.setSpacing(8)
        self.scroll.setWidget(self.rows_host)
        layout.addWidget(self.scroll, 1)

        footer = QHBoxLayout()
        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        footer.addWidget(self.summary_lbl)
        footer.addStretch()
        close_btn = QPushButton("Done")
        close_btn.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 6px 18px; border: none;")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        items = self._collect_assigned_projects()
        has_unset = any(not it["is_set"] for it in items)
        if items and not has_unset:
            self.show_set_cb.blockSignals(True)
            self.show_set_cb.setChecked(True)
            self.show_set_cb.blockSignals(False)
        self._rebuild_rows()

    def _collect_assigned_projects(self):
        remote = getattr(self.launcher, "studio_remote_cache", None) or {}
        remote_projects = remote.get("projects") or {}
        username = (getattr(self.launcher, "locked_username", "") or "").strip().lower()
        is_admin = bool(getattr(self.launcher, "is_studio_admin", False))

        local_by_name = {}
        for p in getattr(self.launcher, "projects_data", []) or []:
            if isinstance(p, dict) and p.get("_type") != "user_config":
                nm = (p.get("name") or "").strip()
                if nm:
                    local_by_name[nm.lower()] = p

        collected = {}
        for pname, pinfo in remote_projects.items():
            if not isinstance(pinfo, dict):
                continue
            assigned = [str(u).lower() for u in (pinfo.get("assigned_users") or [])]
            if not is_admin and assigned and username not in assigned:
                continue
            key = pname.lower()
            local_entry = local_by_name.get(key) or {}
            lp = (local_entry.get("path") or "").strip()
            collected[key] = {
                "name": pname,
                "path": lp,
                "is_set": bool(lp and os.path.isdir(lp)),
            }

        for key, p in local_by_name.items():
            if key not in collected and p.get("studio_assigned"):
                lp = (p.get("path") or "").strip()
                collected[key] = {
                    "name": p.get("name") or key,
                    "path": lp,
                    "is_set": bool(lp and os.path.isdir(lp)),
                }

        return sorted(collected.values(), key=lambda x: (x["is_set"], x["name"].lower()))

    def _rebuild_rows(self):
        while self.rows_layout.count():
            item = self.rows_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        items = self._collect_assigned_projects()
        total = len(items)
        unset_count = sum(1 for it in items if not it["is_set"])
        set_count = total - unset_count
        show_set = self.show_set_cb.isChecked()
        visible_items = [it for it in items if (not it["is_set"]) or show_set]

        self.summary_lbl.setText(f"{total} assigned • {unset_count} pending • {set_count} set")

        if total == 0:
            empty = QLabel("No Studio projects are assigned to your user yet.")
            empty.setStyleSheet("color: #888888; font-style: italic; padding: 16px;")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.rows_layout.addWidget(empty)
        elif not visible_items:
            done_lbl = QLabel("All assigned projects already have local paths set.\nCheck 'Show already-set projects (to modify path)' above to change a project's path.")
            done_lbl.setWordWrap(True)
            done_lbl.setStyleSheet("color: #4ade80; padding: 16px;")
            done_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.rows_layout.addWidget(done_lbl)
        else:
            for it in visible_items:
                self.rows_layout.addWidget(self._make_project_row(it))

        self.rows_layout.addStretch()

    def _make_project_row(self, item):
        row = QFrame()
        row.setStyleSheet("QFrame { background-color: #232323; border: 1px solid #333333; border-radius: 5px; }")
        hl = QHBoxLayout(row)
        hl.setContentsMargins(10, 8, 10, 8)
        hl.setSpacing(10)

        info_col = QVBoxLayout()
        info_col.setSpacing(2)
        title = QLabel(item["name"])
        title.setStyleSheet("font-size: 13px; font-weight: bold; color: #ffffff; border: none;")
        info_col.addWidget(title)

        if item["is_set"]:
            sub = QLabel(f"✓ {item['path']}")
            sub.setStyleSheet("font-size: 11px; color: #4ade80; border: none;")
        else:
            sub = QLabel("⚠ Local path not set")
            sub.setStyleSheet("font-size: 11px; color: #fbbf24; border: none;")
        sub.setWordWrap(True)
        info_col.addWidget(sub)
        hl.addLayout(info_col, 1)

        btn = QPushButton("Change Path..." if item["is_set"] else "Set Path...")
        btn.setStyleSheet(
            "background-color: #334155; color: #ffffff; font-weight: bold; padding: 6px 12px; border-radius: 4px; border: none;"
            if item["is_set"]
            else "background-color: #2b7a2b; color: #ffffff; font-weight: bold; padding: 6px 12px; border-radius: 4px; border: none;"
        )
        btn.clicked.connect(lambda _checked=False, pname=item["name"], cur=item["path"]: self._choose_project_path(pname, cur))
        hl.addWidget(btn)
        return row

    def _choose_project_path(self, proj_name, current_path=""):
        start_dir = current_path if (current_path and os.path.isdir(current_path)) else os.path.expanduser("~")
        chosen_dir = QFileDialog.getExistingDirectory(
            self,
            f"Select Local Folder for '{proj_name}'",
            start_dir,
        )
        if not chosen_dir:
            return

        chosen_norm = os.path.normpath(chosen_dir)
        if (
            os.path.basename(chosen_norm).lower() == proj_name.lower()
            or os.path.isdir(os.path.join(chosen_norm, ".projectconfig"))
        ):
            proj_path = chosen_norm
        else:
            proj_path = os.path.normpath(os.path.join(chosen_norm, proj_name))

        os.makedirs(proj_path, exist_ok=True)
        try:
            self.launcher._ensure_project_storage_config(proj_name, proj_path)
        except Exception:
            pass

        updated = False
        for p in self.launcher.projects_data:
            if isinstance(p, dict) and p.get("_type") != "user_config":
                if (p.get("name") or "").strip().lower() == proj_name.lower():
                    p["path"] = proj_path
                    p["studio_assigned"] = True
                    updated = True
                    break
        if not updated:
            self.launcher.projects_data.append({
                "name": proj_name,
                "path": proj_path,
                "studio_assigned": True,
            })

        self.launcher.save_json(PROJECTS_FILE, self.launcher.projects_data)
        self.launcher.refresh_projects_combo()

        if hasattr(self.launcher, "proj_combo"):
            idx = self.launcher.proj_combo.findText(proj_name)
            if idx >= 0:
                self.launcher.proj_combo.setCurrentIndex(idx)

        self._rebuild_rows()


class DocumentationDialog(QDialog):
    """Built-in guide & documentation for Jarvis VFX Launcher, Studio Setup, and Pipeline Tools."""

    SECTIONS = [
        (
            "1. Overview & Quick Start",
            """
            <h2>Jarvis VFX Launcher — Overview & Quick Start</h2>
            <p><b>Jarvis VFX Launcher</b> is the central hub for launching DCC applications (Houdini, Nuke, Blender, RV) with the correct project/sequence/shot context, managing Studio connectivity, and opening pipeline web tools.</p>
            <h3>Operating Modes</h3>
            <ul>
              <li><b>Studio Admin:</b> Full control over Studio configuration, Studio Key, Relay Tunnel, creating/modifying projects, and managing users in Shot Tracking.</li>
              <li><b>Studio Artist:</b> Connects to an existing Studio using a Studio Login Key + Username + PIN/Password. Uses <b>Set Projects</b> to map assigned projects to local folders.</li>
              <li><b>Standalone (Local):</b> Works offline on a single machine without Google Drive or Studio sync.</li>
            </ul>
            <h3>Daily Artist Workflow</h3>
            <ol>
              <li>Confirm your <b>User</b> and Studio status in the top Studio Banner.</li>
              <li>Select <b>Project</b>, <b>Sequence</b>, and <b>Shot</b> (all dropdowns support typing to search).</li>
              <li>Click any application (e.g. <b>Houdini</b>, <b>Nuke</b>, <b>Blender</b>, <b>RV</b>) to launch it with the active shot environment.</li>
              <li>Use <b>⊞ Grid / ☰ List</b> to toggle application layout, <b>+ Add App</b> to add custom tools, and <b>Edit Apps</b> to reorder or edit apps.</li>
            </ol>
            """
        ),
        (
            "2. Studio Setup & Configuration",
            """
            <h2>Studio Setup & Configuration Guide</h2>
            <h3>Option A: During Installation (Setup Wizard)</h3>
            <ul>
              <li><b>Join Existing Studio (Artist):</b> Choose Artist mode, paste the <b>Studio Login Key</b> (<code>JPIPE-...</code>) provided by your Admin, and enter your Username &amp; Password/PIN.</li>
              <li><b>Create / Connect Studio (Admin):</b> Choose Admin mode, enter a <b>Studio Name</b>, Google Drive Folder ID/Link, Google Apps Script WebApp URL, optional Relay URL, and create your Admin account.</li>
              <li><b>Standalone (Local):</b> Choose Standalone mode for local-only projects without a Studio backend.</li>
            </ul>
            <h3>Option B: Connecting or Switching Inside the Launcher</h3>
            <ol>
              <li>Click <b>🔗 Connect Studio</b> (or <b>Switch Studio</b>) in the Studio Banner.</li>
              <li><b>Artists:</b> On the <i>Login to Studio User</i> tab, enter your <b>Studio Login Key</b>, <b>Username</b>, and <b>Password / PIN</b>, then click <b>Sign In to Studio</b>.</li>
              <li><b>Admins:</b> Switch to the <i>Configure Studio Directly (Admin)</i> tab to connect or initialize a Studio with your Google Drive Folder ID/Link and WebApp URL.</li>
              <li>Click <b>Logout</b> anytime to disconnect from Studio and return to <b>Standalone Mode (Local)</b>.</li>
            </ol>
            <h3>Google Drive Backend (Admin Reference)</h3>
            <ul>
              <li><b>Google Drive Folder ID / Link:</b> Shared Drive folder where <code>studio_config.json</code> and shot tracking databases are stored.</li>
              <li><b>WebApp URL:</b> Deployed Google Apps Script endpoint used to read/write Studio state securely.</li>
              <li><b>Studio Key (🔑 Key):</b> Admin can copy/share the <code>JPIPE-...</code> Studio Login Key from the Launcher or Shot Tracking so artists can sign in quickly.</li>
            </ul>
            """
        ),
        (
            "3. Relay & Remote Connectivity",
            """
            <h2>Cloud Relay & Remote Connectivity</h2>
            <p>The <b>☁ Relay</b> allows Sync Manager and Render Manager to communicate across the internet (not just local LAN) when artists work remotely.</p>
            <h3>Relay Status Indicator</h3>
            <ul>
              <li><b style="color:#4ade80;">● Green (Relay):</b> Relay URL is configured and reachable/live.</li>
              <li><b style="color:#f87171;">● Red (Relay):</b> Relay URL is configured, but the relay server/tunnel is offline or unreachable.</li>
              <li><b style="color:#94a3b8;">● Gray (Relay):</b> No Relay URL is configured yet.</li>
            </ul>
            <h3>Setting Up Relay (Admin)</h3>
            <ol>
              <li>Click <b>☁ Relay</b> in the Studio Banner.</li>
              <li><b>Option 1 — Persistent Relay URL:</b> Paste your hosted relay URL (for example, <code>https://your-relay.onrender.com</code>) and click <b>Save &amp; Sync URL</b>.</li>
              <li><b>Option 2 — Cloudflare Tunnel:</b> Click <b>🚀 Auto-Start Cloudflare Tunnel</b> (requires <code>jarvis_relay.py</code> and <code>cloudflared</code>). Once started, the URL is automatically synced to Google Drive for all artists.</li>
            </ol>
            <h3>Manual Relay Setup (Artist)</h3>
            <p>Artists automatically receive the Studio's Relay URL from Google Drive. If needed, an artist can also click <b>☁ Relay</b>, paste the Relay URL manually, and click <b>Save &amp; Connect</b>.</p>
            """
        ),
        (
            "4. Projects & Set Projects (Artists)",
            """
            <h2>Managing Projects (Admin vs. Studio Artist)</h2>
            <h3>For Studio Admins</h3>
            <ul>
              <li><b>New Project:</b> Creates a new project folder structure, registers sequences/shots, and syncs it to the Studio.</li>
              <li><b>Modify:</b> Adds or edits sequences and shots in the active project.</li>
              <li>Assign artists to projects and shots inside <b>Shot Tracking</b>.</li>
            </ul>
            <h3>For Studio Artists — Using "Set Projects"</h3>
            <p>Only Admins can create or modify Studio projects. Studio Artists see the <b>Set Projects</b> button instead:</p>
            <ol>
              <li>Click <b>Set Projects</b> in the top bar to view all Studio projects assigned to your username.</li>
              <li>Click <b>Set Path...</b> next to each assigned project and choose its local folder on your drive.</li>
              <li>Once a project's local path is set, it hides from the pending list automatically so you only see projects still needing setup.</li>
              <li><b>Already have project files on a local/external drive?</b> Check <b>"Show already-set projects (to modify path)"</b> and click <b>Change Path...</b> (or point directly to the existing project folder). Existing files are preserved without overwriting or nesting folders.</li>
            </ol>
            <p>Use <b>🔔 Assignments</b> in the Studio Banner anytime to inspect all projects and shots assigned to you.</p>
            """
        ),
        (
            "5. Sync Manager",
            """
            <h2>Sync Manager</h2>
            <p>Click <b>Sync Manager</b> in the Applications bar to open the web-based file sync dashboard.</p>
            <h3>Key Features</h3>
            <ul>
              <li><b>Sync Modes:</b> Two-Way Sync (Pull + Push), Pull Only, or Push Only.</li>
              <li><b>Connected Artists:</b> View online artists &amp; render blades with their LAN IP / Relay status, and click <b>Select to Sync</b> to target a machine.</li>
              <li><b>Exclude Filters:</b> Skip heavy folders/extensions like Sim Caches (<code>.bgeo.sc</code>, <code>.vdb</code>), Alembic (<code>.abc</code>), USD (<code>.usd</code>, <code>.usda</code>), Renders (<code>.exr</code>, <code>.png</code>, <code>.jpg</code>), Plates, or custom keywords.</li>
              <li><b>Shot Scope:</b> Isolate sync to specific sequences or shots.</li>
              <li><b>Render Queue Sync:</b> <code>.jarvis_render_queue</code> is automatically allowed for all users so distributed render jobs sync cleanly.</li>
            </ul>
            """
        ),
        (
            "6. Shot Tracking",
            """
            <h2>Master Shot Tracker</h2>
            <p>Click <b>Shot Tracking</b> to open the production tracker for the active project.</p>
            <h3>Features</h3>
            <ul>
              <li>Track shot statuses (<i>Not Started</i>, <i>WIP</i>, <i>Pending Review</i>, <i>Approved</i>, <i>Overdue</i>), frame ranges, due dates, and notes.</li>
              <li>Filter by Sequence, Department, Artist, Status, or keyword search.</li>
              <li><b>Admins:</b> Manage Studio users, passwords/PINs, roles, and shot assignments in <b>Admin Panel</b>, and view/copy the <b>🔑 Studio Key</b>. Changes automatically sync to Google Drive.</li>
            </ul>
            """
        ),
        (
            "7. Cache Manager & PipeReview",
            """
            <h2>Cache Manager &amp; PipeReview</h2>
            <h3>Cache Manager</h3>
            <p>Click <b>Cache Manager</b> to inspect disk usage across projects, sequences, and shots, and safely clean up old simulation/render caches.</p>
            <h3>PipeReview</h3>
            <p>Click <b>PipeReview</b> to review renders, playblasts, and dailies directly in your browser with frame-accurate playback and review tools.</p>
            """
        ),
        (
            "8. Render Manager (Farm)",
            """
            <h2>Jarvis Tractor — Multi-DCC Render Manager</h2>
            <p>Click <b>Render Manager</b> to launch the local farm server (default <code>http://127.0.0.1:8084</code>) and open the Render Manager UI.</p>
            <h3>Submitting Jobs from DCCs</h3>
            <ul>
              <li>Inside <b>Houdini</b>, <b>Nuke</b>, or <b>Blender</b>, use the Jarvis Farm submitter to send jobs to the active Render Manager.</li>
              <li>Make sure <b>Render Manager</b> is running for the active project before submitting from a DCC.</li>
            </ul>
            <h3>Blade Routing &amp; Monitoring</h3>
            <ul>
              <li>Assign jobs to specific machines, <code>@username</code>, <code>@all</code>, or <code>@pending</code>.</li>
              <li>Filter jobs by <b>Status</b> (All, Active/Syncing, Completed, Failed), <b>DCC</b> (Houdini, Nuke, Blender), <b>User</b>, or <b>Keyword</b>.</li>
              <li>Select any job to inspect per-frame status, reassign blades, pause, retry failed frames, or delete the job.</li>
            </ul>
            """
        ),
        (
            "9. Troubleshooting & FAQ",
            """
            <h2>Troubleshooting &amp; FAQ</h2>
            <ul>
              <li><b>"Could not reach Jarvis Render Manager at http://127.0.0.1:8084":</b> Open <b>Render Manager</b> from the Launcher for the current project first, wait for it to open in the browser, then retry submitting from your DCC.</li>
              <li><b>Relay button stays Red:</b> Check that <code>jarvis_relay.py</code> and <code>cloudflared</code> are installed (if using Cloudflare Tunnel), or paste a live hosted Relay URL in <b>☁ Relay</b>.</li>
              <li><b>Sync Manager shows WinError 10060 / Timeout:</b> Ensure both Admin and Artist have a green <b>Relay</b> status (or are on the same local network) and Sync Manager is open on the target machine.</li>
              <li><b>Artist does not see "New Project" or "Modify":</b> This is expected — only Studio Admins create/modify projects. Artists use <b>Set Projects</b> to choose local folders for assigned projects.</li>
              <li><b>Cannot change User field:</b> The username is locked to your configured Artist/Admin account to keep shot tracking, sync, and render routing consistent.</li>
            </ul>
            """
        ),
        (
            "10. Developer & Contact Info",
            """
            <h2>Developer &amp; Contact Information</h2>
            <ul>
              <li><b>Name:</b> Vivek Rakholiya</li>
              <li><b>Role:</b> FX TD / Artist</li>
              <li><b>Email:</b> <a href="mailto:vivekrakholiya53@gmail.com">vivekrakholiya53@gmail.com</a></li>
              <li><b>LinkedIn:</b> <a href="https://www.linkedin.com/in/vivek-rakholiya-244820287/">https://www.linkedin.com/in/vivek-rakholiya-244820287/</a></li>
            </ul>
            """
        ),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Jarvis VFX Pipeline — Documentation & User Guide")
        self.setMinimumSize(820, 560)
        self.setStyleSheet("""
            QDialog { background-color: #1a1d24; color: #e2e8f0; font-family: 'Segoe UI', Arial, sans-serif; }
            QLineEdit { background-color: #252932; color: #f1f5f9; border: 1px solid #334155; border-radius: 4px; padding: 6px 8px; }
            QListWidget { background-color: #14171d; color: #cbd5e1; border: 1px solid #2d3340; border-radius: 4px; outline: none; }
            QListWidget::item { padding: 9px 10px; border-bottom: 1px solid #1f242d; }
            QListWidget::item:selected { background-color: #0284c7; color: #ffffff; font-weight: bold; }
            QListWidget::item:hover:!selected { background-color: #222733; }
            QTextBrowser { background-color: #14171d; color: #e2e8f0; border: 1px solid #2d3340; border-radius: 4px; padding: 14px; font-size: 13px; }
            QPushButton { background-color: #334155; color: #ffffff; border: none; padding: 7px 16px; border-radius: 4px; font-weight: bold; }
            QPushButton:hover { background-color: #475569; }
        """)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        top_row = QHBoxLayout()
        title_lbl = QLabel("📖 Jarvis VFX Pipeline — Complete Guide")
        title_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        top_row.addWidget(title_lbl)
        top_row.addStretch()

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search documentation (e.g. relay, render, set projects)...")
        self.search_input.setFixedWidth(300)
        self.search_input.textChanged.connect(self._filter_sections)
        top_row.addWidget(self.search_input)
        layout.addLayout(top_row)

        body = QHBoxLayout()
        body.setSpacing(10)

        self.toc_list = QListWidget()
        self.toc_list.setFixedWidth(235)
        self.toc_list.currentRowChanged.connect(self._on_section_selected)
        body.addWidget(self.toc_list)

        self.viewer = QTextBrowser()
        self.viewer.setOpenExternalLinks(True)
        body.addWidget(self.viewer, 1)

        layout.addLayout(body, 1)

        footer = QHBoxLayout()
        hint_lbl = QLabel("Available for all users (Studio Admin, Studio Artist, and Standalone).")
        hint_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        footer.addWidget(hint_lbl)
        footer.addStretch()
        close_btn = QPushButton("Close")
        close_btn.setStyleSheet("background-color: #0284c7; color: white;")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self._visible_indices = list(range(len(self.SECTIONS)))
        self._populate_toc()

    def _populate_toc(self):
        self.toc_list.clear()
        for idx in self._visible_indices:
            self.toc_list.addItem(self.SECTIONS[idx][0])
        if self.toc_list.count() > 0:
            self.toc_list.setCurrentRow(0)
        else:
            self.viewer.setHtml("<p style='color:#94a3b8;'>No documentation sections match your search.</p>")

    def _filter_sections(self, text):
        q = (text or "").strip().lower()
        if not q:
            self._visible_indices = list(range(len(self.SECTIONS)))
        else:
            self._visible_indices = [
                i for i, (title, html) in enumerate(self.SECTIONS)
                if q in title.lower() or q in html.lower()
            ]
        self._populate_toc()

    def _on_section_selected(self, row):
        if 0 <= row < len(self._visible_indices):
            sec_idx = self._visible_indices[row]
            _, html = self.SECTIONS[sec_idx]
            styled = f"""
            <html><head><style>
                body {{ font-family: 'Segoe UI', Arial, sans-serif; color: #e2e8f0; line-height: 1.5; }}
                h2 {{ color: #38bdf8; border-bottom: 1px solid #334155; padding-bottom: 6px; margin-top: 0; }}
                h3 {{ color: #a5f3fc; margin-top: 14px; margin-bottom: 6px; }}
                code {{ background-color: #252932; color: #fbbf24; padding: 2px 5px; border-radius: 3px; font-family: Consolas, monospace; }}
                li {{ margin-bottom: 5px; }}
                p {{ margin-bottom: 8px; }}
            </style></head><body>{html}</body></html>
            """
            self.viewer.setHtml(styled)


class AddAppDialog(QDialog):
    def __init__(self, parent=None, app_data=None):
        super().__init__(parent)
        self.setWindowTitle("Modify Application" if app_data else "Add New Application / Script")
        self.setMinimumWidth(450)

        layout = QVBoxLayout()
        form_layout = QFormLayout()

        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g., Nuke, Houdini, Maya...")
        form_layout.addRow("Name:", self.name_input)

        self.path_input = QLineEdit()
        path_layout = QHBoxLayout()
        path_layout.addWidget(self.path_input)
        path_btn = QPushButton("Browse")
        path_btn.setStyleSheet("padding: 5px 12px; text-align: center;")
        path_btn.clicked.connect(self.browse_path)
        path_layout.addWidget(path_btn)
        form_layout.addRow("File Path:", path_layout)

        self.icon_input = QLineEdit()
        self.icon_input.setPlaceholderText("(Optional)")
        icon_layout = QHBoxLayout()
        icon_layout.addWidget(self.icon_input)
        icon_btn = QPushButton("Browse")
        icon_btn.setStyleSheet("padding: 5px 12px; text-align: center;")
        icon_btn.clicked.connect(self.browse_icon)
        icon_layout.addWidget(icon_btn)
        form_layout.addRow("Icon Path:", icon_layout)

        layout.addLayout(form_layout)

        if app_data:
            self.name_input.setText(app_data.get("name", ""))
            self.path_input.setText(app_data.get("path", ""))
            self.icon_input.setText(app_data.get("icon", ""))

        btn_layout = QHBoxLayout()
        save_btn = QPushButton("Save Changes" if app_data else "Save")
        save_btn.setStyleSheet("background-color: #2b7a2b; color: white; padding: 6px 15px; text-align: center; font-weight: bold;")
        save_btn.clicked.connect(self.accept)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet("padding: 6px 15px; text-align: center;")
        cancel_btn.clicked.connect(self.reject)

        btn_layout.addWidget(save_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)

        self.setLayout(layout)

    def browse_path(self):
        file_path, _ = QFileDialog.getOpenFileName(self, "Select Application Executable or Script", "", "Executables/Scripts (*.exe *.bat *.py);;All Files (*)")
        if file_path:
            self.path_input.setText(os.path.normpath(file_path))

    def browse_icon(self):
        icon_path, _ = QFileDialog.getOpenFileName(self, "Select Icon Image", "", "Images (*.png *.jpg *.jpeg *.ico *.svg);;All Files (*)")
        if icon_path:
            self.icon_input.setText(os.path.normpath(icon_path))

    def get_data(self):
        return {
            "name": self.name_input.text().strip(),
            "path": self.path_input.text().strip(),
            "icon": self.icon_input.text().strip()
        }


class ManageAppsDialog(QDialog):
    def __init__(self, apps_data, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Manage Application Paths")
        self.setMinimumWidth(480)
        self.apps_data = apps_data

        layout = QVBoxLayout()
        form_layout = QFormLayout()

        self.app_selector = QComboBox()
        self.app_selector.setMinimumHeight(32)
        for app in self.apps_data:
            self.app_selector.addItem(app["name"], app)
        self.app_selector.currentIndexChanged.connect(self.on_app_selected)
        form_layout.addRow("Select App:", self.app_selector)

        self.name_input = QLineEdit()
        form_layout.addRow("App Name:", self.name_input)

        self.path_input = QLineEdit()
        path_layout = QHBoxLayout()
        path_layout.addWidget(self.path_input)
        path_btn = QPushButton("Browse")
        path_btn.setStyleSheet("padding: 5px 12px; text-align: center;")
        path_btn.clicked.connect(self.browse_path)
        path_layout.addWidget(path_btn)
        form_layout.addRow("Executable Path:", path_layout)

        self.icon_input = QLineEdit()
        icon_layout = QHBoxLayout()
        icon_layout.addWidget(self.icon_input)
        icon_btn = QPushButton("Browse")
        icon_btn.setStyleSheet("padding: 5px 12px; text-align: center;")
        icon_btn.clicked.connect(self.browse_icon)
        icon_layout.addWidget(icon_btn)
        form_layout.addRow("Icon Path:", icon_layout)

        layout.addLayout(form_layout)

        self.on_app_selected()

        btn_layout = QHBoxLayout()

        del_btn = QPushButton("Delete App")
        del_btn.setStyleSheet("background-color: #c9302c; color: white; padding: 6px 12px; text-align: center;")
        del_btn.clicked.connect(self.delete_current_app)
        btn_layout.addWidget(del_btn)

        btn_layout.addStretch()

        save_btn = QPushButton("Save Changes")
        save_btn.setStyleSheet("background-color: #2b7a2b; color: white; padding: 6px 15px; text-align: center; font-weight: bold;")
        save_btn.clicked.connect(self.save_current_app)
        btn_layout.addWidget(save_btn)

        close_btn = QPushButton("Close")
        close_btn.setStyleSheet("padding: 6px 15px; text-align: center;")
        close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(close_btn)

        layout.addLayout(btn_layout)
        self.setLayout(layout)

    def on_app_selected(self):
        curr_data = self.app_selector.currentData()
        if curr_data:
            self.name_input.setText(curr_data.get("name", ""))
            self.path_input.setText(curr_data.get("path", ""))
            self.icon_input.setText(curr_data.get("icon", ""))

    def browse_path(self):
        file_path, _ = QFileDialog.getOpenFileName(self, "Select Application Executable or Script", "", "Executables/Scripts (*.exe *.bat *.py);;All Files (*)")
        if file_path:
            self.path_input.setText(os.path.normpath(file_path))

    def browse_icon(self):
        icon_path, _ = QFileDialog.getOpenFileName(self, "Select Icon Image", "", "Images (*.png *.jpg *.jpeg *.ico *.svg);;All Files (*)")
        if icon_path:
            self.icon_input.setText(os.path.normpath(icon_path))

    def save_current_app(self):
        idx = self.app_selector.currentIndex()
        if idx >= 0:
            self.apps_data[idx]["name"] = self.name_input.text().strip()
            self.apps_data[idx]["path"] = self.path_input.text().strip()
            self.apps_data[idx]["icon"] = self.icon_input.text().strip()
            self.app_selector.setItemText(idx, self.apps_data[idx]["name"])
            self.app_selector.setItemData(idx, self.apps_data[idx])
            QMessageBox.information(self, "Saved", f"Updated settings for '{self.apps_data[idx]['name']}'!")

    def delete_current_app(self):
        idx = self.app_selector.currentIndex()
        if idx >= 0:
            app_name = self.apps_data[idx]["name"]
            reply = QMessageBox.question(self, "Confirm Delete", f"Remove '{app_name}' from the launcher?",
                                         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply == QMessageBox.StandardButton.Yes:
                self.apps_data.pop(idx)
                self.app_selector.removeItem(idx)
                if self.app_selector.count() == 0:
                    self.accept()


def _parse_frame_range_pair(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return None
    m = re.match(r"^\s*(-?\d+)\s*(?:-|to|\.\.|:)\s*(-?\d+)\s*$", s, re.IGNORECASE)
    if not m:
        return None
    fs, fe = int(m.group(1)), int(m.group(2))
    return (fs, max(fs, fe))


def _parse_shot_table_rows(rows):
    """
    Parses 2D table rows (from CSV, XLSX, or Google Sheets) into:
      (sequences_dict: {seq: [shots]}, frame_ranges: {seq: {shot: (start, end)}})
    """
    clean_rows = [[str(c or "").strip() for c in r] for r in (rows or []) if any(str(c or "").strip() for c in r)]
    if not clean_rows:
        return {}, {}

    first_low = [c.lower().replace(" ", "_") for c in clean_rows[0]]
    seq_aliases = {"seq", "sequence", "seq_name", "sequence_name", "sq"}
    shot_aliases = {"shot", "shot_name", "shot_id", "sh", "name"}
    fs_aliases = {"frame_start", "start_frame", "start", "first_frame", "fs", "in"}
    fe_aliases = {"frame_end", "end_frame", "end", "last_frame", "fe", "out"}
    fr_aliases = {"frame_range", "frames", "range", "framerange"}

    has_header = any(c in (seq_aliases | shot_aliases | fs_aliases | fe_aliases | fr_aliases) for c in first_low)

    seq_idx = shot_idx = fs_idx = fe_idx = fr_idx = None
    data_rows = clean_rows
    if has_header:
        for i, col in enumerate(first_low):
            if seq_idx is None and col in seq_aliases:
                seq_idx = i
            elif shot_idx is None and col in shot_aliases:
                shot_idx = i
            elif fs_idx is None and col in fs_aliases:
                fs_idx = i
            elif fe_idx is None and col in fe_aliases:
                fe_idx = i
            elif fr_idx is None and col in fr_aliases:
                fr_idx = i
        data_rows = clean_rows[1:]
    else:
        if len(clean_rows[0]) >= 2:
            seq_idx, shot_idx = 0, 1
            if len(clean_rows[0]) >= 4:
                fs_idx, fe_idx = 2, 3
            elif len(clean_rows[0]) == 3:
                fr_idx = 2
        else:
            shot_idx = 0

    sequences = {}
    frame_ranges = {}
    for row in data_rows:
        def _cell(idx):
            return row[idx].strip() if (idx is not None and 0 <= idx < len(row)) else ""

        shot_val = _cell(shot_idx)
        if not shot_val:
            continue
        seq_val = _cell(seq_idx) or "seq01"

        seq_list = sequences.setdefault(seq_val, [])
        if shot_val not in seq_list:
            seq_list.append(shot_val)

        f_pair = None
        if fs_idx is not None and fe_idx is not None:
            fs_raw, fe_raw = _cell(fs_idx), _cell(fe_idx)
            if fs_raw and fe_raw:
                try:
                    fs_i, fe_i = int(float(fs_raw)), int(float(fe_raw))
                    f_pair = (fs_i, max(fs_i, fe_i))
                except ValueError:
                    f_pair = None
        if f_pair is None and fr_idx is not None:
            f_pair = _parse_frame_range_pair(_cell(fr_idx))

        if f_pair is not None:
            frame_ranges.setdefault(seq_val, {})[shot_val] = f_pair

    return sequences, frame_ranges


def _read_csv_rows(csv_text):
    import csv
    import io
    return list(csv.reader(io.StringIO(csv_text)))


def _read_xlsx_rows(xlsx_path):
    """Pure-Python .xlsx reader (uses openpyxl if installed, else zipfile + XML)."""
    try:
        import openpyxl  # type: ignore
        wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
        ws = wb.active
        return [[("" if v is None else str(v)) for v in row] for row in ws.iter_rows(values_only=True)]
    except ImportError:
        pass

    import zipfile
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(xlsx_path, "r") as zf:
        shared_strings = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                    shared_strings.append("".join(parts))

        sheet_names = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheet_names:
            return []

        def _col_to_idx(ref):
            letters = "".join(ch for ch in ref if ch.isalpha())
            idx = 0
            for ch in letters.upper():
                idx = idx * 26 + (ord(ch) - ord("A") + 1)
            return max(0, idx - 1)

        rows = []
        sroot = ET.fromstring(zf.read(sheet_names[0]))
        for row_el in sroot.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_vals = []
            for c_el in row_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                ref = c_el.attrib.get("r", "")
                col_idx = _col_to_idx(ref) if ref else len(row_vals)
                while len(row_vals) <= col_idx:
                    row_vals.append("")
                ctype = c_el.attrib.get("t", "")
                val = ""
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    if v_el is not None and v_el.text is not None:
                        if ctype == "s":
                            si_i = int(v_el.text)
                            val = shared_strings[si_i] if 0 <= si_i < len(shared_strings) else ""
                        else:
                            val = v_el.text
                row_vals[col_idx] = val
            if any(v.strip() for v in row_vals):
                rows.append(row_vals)
        return rows


def _fetch_google_sheet_rows(sheet_url, timeout=15):
    import urllib.request
    url = (sheet_url or "").strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", url)
    if not m:
        raise ValueError("Invalid Google Spreadsheet URL. Expected: https://docs.google.com/spreadsheets/d/<ID>/...")
    sheet_id = m.group(1)
    gid_m = re.search(r"[?&#]gid=(\d+)", url)
    export_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
    if gid_m:
        export_url += f"&gid={gid_m.group(1)}"
    req = urllib.request.Request(export_url, headers={"User-Agent": "JarvisVFXLauncher/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    text = raw.decode("utf-8-sig", errors="replace")
    if "<html" in text[:400].lower() and "signin" in text.lower():
        raise RuntimeError("Google Sheet is private. Set Share access to 'Anyone with the link can view'.")
    return _read_csv_rows(text)


class AutoShotsDialog(QDialog):
    """Generates sequential shot names (e.g. shot_10, shot_20, ...) with optional frame range."""

    def __init__(self, default_seq="seq01", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Auto Generate Shots")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.seq_edit = QLineEdit(default_seq or "seq01")
        form.addRow("Sequence Name:", self.seq_edit)

        self.prefix_edit = QLineEdit("shot_")
        self.prefix_edit.setPlaceholderText("e.g. shot_ or sh")
        form.addRow("Shot Prefix:", self.prefix_edit)

        self.start_edit = QLineEdit("10")
        self.end_edit = QLineEdit("100")
        self.step_edit = QLineEdit("10")
        self.pad_edit = QLineEdit("0")
        form.addRow("First Shot #:", self.start_edit)
        form.addRow("Last Shot #:", self.end_edit)
        form.addRow("Step:", self.step_edit)
        form.addRow("Zero Padding (0 = none):", self.pad_edit)

        self.fs_edit = QLineEdit("1001")
        self.fe_edit = QLineEdit("1100")
        fr_row = QHBoxLayout()
        fr_row.addWidget(self.fs_edit)
        fr_row.addWidget(QLabel("to"))
        fr_row.addWidget(self.fe_edit)
        form.addRow("Frame Range (optional):", fr_row)

        layout.addLayout(form)

        self.preview_lbl = QLabel("")
        self.preview_lbl.setWordWrap(True)
        self.preview_lbl.setStyleSheet("color: #38bdf8; font-size: 11px; padding: 6px; background: #1e293b; border-radius: 4px;")
        layout.addWidget(self.preview_lbl)

        for w in (self.prefix_edit, self.start_edit, self.end_edit, self.step_edit, self.pad_edit):
            w.textChanged.connect(self._update_preview)
        self._update_preview()

        btns = QHBoxLayout()
        ok_btn = QPushButton("Generate Shots")
        ok_btn.setStyleSheet("background-color: #2b7a2b; color: white; font-weight: bold;")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(ok_btn)
        btns.addWidget(cancel_btn)
        layout.addLayout(btns)

    def _compute_shots(self):
        try:
            start_n = int(self.start_edit.text().strip())
            end_n = int(self.end_edit.text().strip())
            step_n = int(self.step_edit.text().strip())
            pad_n = max(0, int(self.pad_edit.text().strip() or "0"))
        except ValueError:
            return []
        if step_n <= 0 or end_n < start_n:
            return []
        prefix = self.prefix_edit.text()
        shots = []
        cur = start_n
        while cur <= end_n and len(shots) < 2000:
            num_str = f"{cur:0{pad_n}d}" if pad_n > 0 else str(cur)
            shots.append(f"{prefix}{num_str}")
            cur += step_n
        return shots

    def _update_preview(self):
        shots = self._compute_shots()
        if not shots:
            self.preview_lbl.setText("Enter valid First <= Last and Step > 0.")
        elif len(shots) <= 6:
            self.preview_lbl.setText(f"Will generate {len(shots)} shots: {', '.join(shots)}")
        else:
            self.preview_lbl.setText(f"Will generate {len(shots)} shots: {', '.join(shots[:4])} ... {shots[-1]}")

    def get_result(self):
        seq = self.seq_edit.text().strip() or "seq01"
        shots = self._compute_shots()
        f_pair = None
        fs_txt = self.fs_edit.text().strip()
        fe_txt = self.fe_edit.text().strip()
        if fs_txt and fe_txt:
            try:
                fs_i, fe_i = int(fs_txt), int(fe_txt)
                f_pair = (fs_i, max(fs_i, fe_i))
            except ValueError:
                f_pair = None
        return seq, shots, f_pair


class ProjectDialog(QDialog):
    def __init__(self, mode="new", existing_data=None, parent=None):
        super().__init__(parent)
        self.mode = mode
        self.setWindowTitle("Create New Project" if mode == "new" else "Modify Project Structure")
        self.setMinimumWidth(550)

        layout = QVBoxLayout()
        info_text = "Define your project details. Add a new row for each sequence to assign specific shots to it."
        if mode == "modify":
            info_text = "Add new sequences or append new shots to existing sequences. Existing directories will not be overwritten."

        info_label = QLabel(info_text)
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #aaaaaa; margin-bottom: 10px;")
        layout.addWidget(info_label)

        form_layout = QFormLayout()

        self.proj_name_input = QLineEdit()
        self.proj_name_input.setPlaceholderText("new project")
        form_layout.addRow("Project Name:", self.proj_name_input)

        self.proj_dir_input = QLineEdit()
        self.proj_dir_input.setPlaceholderText("Base Directory...")
        dir_layout = QHBoxLayout()
        dir_layout.addWidget(self.proj_dir_input)
        self.dir_btn = QPushButton("Browse")
        self.dir_btn.clicked.connect(self.browse_dir)
        dir_layout.addWidget(self.dir_btn)
        form_layout.addRow("Location:", dir_layout)

        self.seq_widgets = []
        self.imported_frame_ranges = {}

        # Import from CSV/Excel or Google Spreadsheet
        import_box = QHBoxLayout()
        csv_btn = QPushButton("📄 Import CSV / Excel")
        csv_btn.setStyleSheet("background-color: #334155; color: #e2e8f0; font-weight: bold; padding: 5px 10px;")
        csv_btn.clicked.connect(self.import_csv_or_excel)
        import_box.addWidget(csv_btn)

        self.gsheet_edit = QLineEdit()
        self.gsheet_edit.setPlaceholderText("Paste Google Spreadsheet URL (Anyone with link can view)...")
        import_box.addWidget(self.gsheet_edit, 1)

        gsheet_btn = QPushButton("🌐 Fetch && Preview")
        gsheet_btn.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 5px 10px;")
        gsheet_btn.clicked.connect(self.import_google_sheet)
        import_box.addWidget(gsheet_btn)
        form_layout.addRow("Import Shots:", import_box)

        self.seq_scroll = QScrollArea()
        self.seq_scroll.setWidgetResizable(True)
        self.seq_scroll.setMinimumHeight(150)
        self.seq_scroll.setStyleSheet("QScrollArea { border: 1px solid #555555; background-color: #2b2b2b; }")

        self.seq_container = QWidget()
        self.seq_rows_layout = QVBoxLayout(self.seq_container)

        try:
            self.seq_rows_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        except AttributeError:
            self.seq_rows_layout.setAlignment(Qt.AlignTop)

        self.seq_scroll.setWidget(self.seq_container)
        form_layout.addRow("Sequences_Shots:", self.seq_scroll)

        seq_actions = QHBoxLayout()
        add_seq_btn = QPushButton("+ Add Sequence")
        add_seq_btn.setStyleSheet("background-color: #3b5a75; font-weight: bold; padding: 5px; text-align: center;")
        add_seq_btn.clicked.connect(lambda checked: self.add_sequence_row())
        seq_actions.addWidget(add_seq_btn)

        auto_shots_btn = QPushButton("⚡ Auto Shots (Range)")
        auto_shots_btn.setStyleSheet("background-color: #0f766e; color: white; font-weight: bold; padding: 5px; text-align: center;")
        auto_shots_btn.clicked.connect(self.open_auto_shots_dialog)
        seq_actions.addWidget(auto_shots_btn)
        form_layout.addRow("", seq_actions)

        layout.addLayout(form_layout)

        if mode == "modify" and existing_data:
            self.proj_name_input.setText(existing_data.get("name", ""))
            self.proj_name_input.setEnabled(False)

            full_path = existing_data.get("path", "")
            base_dir = os.path.dirname(full_path)
            self.proj_dir_input.setText(base_dir)
            self.proj_dir_input.setEnabled(False)
            self.dir_btn.setEnabled(False)

            seqs = existing_data.get("sequences", {})
            if seqs:
                for seq_name, shots in seqs.items():
                    self.add_sequence_row(seq_name, ", ".join(shots))
            else:
                self.add_sequence_row()
        else:
            self.add_sequence_row()

        btn_layout = QHBoxLayout()
        save_btn_text = "Create Structure" if mode == "new" else "Update Structure"
        save_btn = QPushButton(save_btn_text)
        save_btn.setStyleSheet("background-color: #2b7a2b; color: white; padding-left: 0px; text-align: center;")
        save_btn.clicked.connect(self.accept)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet("padding-left: 0px; text-align: center;")
        cancel_btn.clicked.connect(self.reject)

        btn_layout.addWidget(save_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)

        self.setLayout(layout)

    def add_sequence_row(self, seq_name="", shots_str=""):
        if isinstance(seq_name, bool):
            seq_name = ""

        row_widget = QWidget()
        row_layout = QHBoxLayout(row_widget)
        row_layout.setContentsMargins(0, 0, 0, 0)

        seq_edit = QLineEdit(seq_name)
        seq_edit.setPlaceholderText("seq")
        seq_edit.setFixedWidth(120)

        shot_edit = QLineEdit(shots_str)
        shot_edit.setPlaceholderText("shots (e.g. seqe_10, seqe_20)")

        del_btn = QPushButton("X")
        del_btn.setFixedWidth(30)
        del_btn.setStyleSheet("background-color: #c9302c; color: white; padding: 0px; text-align: center; border-radius: 3px;")
        del_btn.clicked.connect(lambda checked, rw=row_widget: self.remove_sequence_row(rw))

        row_layout.addWidget(seq_edit)
        row_layout.addWidget(shot_edit)
        row_layout.addWidget(del_btn)

        self.seq_rows_layout.addWidget(row_widget)
        self.seq_widgets.append((row_widget, seq_edit, shot_edit))

    def remove_sequence_row(self, row_widget):
        if len(self.seq_widgets) > 1:
            for item in self.seq_widgets:
                if item[0] == row_widget:
                    self.seq_widgets.remove(item)
                    break
            self.seq_rows_layout.removeWidget(row_widget)
            row_widget.deleteLater()

    def browse_dir(self):
        dir_path = QFileDialog.getExistingDirectory(self, "Select Base Directory")
        if dir_path:
            self.proj_dir_input.setText(os.path.normpath(dir_path))

    def _apply_parsed_shots(self, sequences_dict, frame_ranges_dict=None):
        if not sequences_dict:
            return
        # Remove single empty placeholder row if user hasn't typed anything yet
        if len(self.seq_widgets) == 1:
            rw, se, she = self.seq_widgets[0]
            if not se.text().strip() and not she.text().strip():
                self.seq_widgets.clear()
                self.seq_rows_layout.removeWidget(rw)
                rw.deleteLater()

        existing_by_seq = {se.text().strip().lower(): (se, she) for _, se, she in self.seq_widgets if se.text().strip()}
        for seq_name, shots in sequences_dict.items():
            key = seq_name.lower()
            if key in existing_by_seq:
                _, she = existing_by_seq[key]
                cur = [s.strip() for s in she.text().split(",") if s.strip()]
                for s in shots:
                    if s not in cur:
                        cur.append(s)
                she.setText(", ".join(cur))
            else:
                self.add_sequence_row(seq_name, ", ".join(shots))

        if frame_ranges_dict:
            for seq_name, smap in frame_ranges_dict.items():
                dst = self.imported_frame_ranges.setdefault(seq_name, {})
                dst.update(smap)

    def _confirm_import_preview(self, source_label, sequences_dict, frame_ranges_dict):
        if not sequences_dict:
            QMessageBox.warning(self, "No Shots Detected", f"Could not detect any sequences/shots from {source_label}.")
            return False
        total_shots = sum(len(v) for v in sequences_dict.values())
        fr_count = sum(len(v) for v in (frame_ranges_dict or {}).values())
        lines = [
            f"Detected from {source_label}:",
            f"• Sequences: {len(sequences_dict)}",
            f"• Total Shots: {total_shots}",
            f"• Shots with Frame Range: {fr_count}",
            "",
        ]
        for seq_name, shots in list(sequences_dict.items())[:12]:
            fr_map = (frame_ranges_dict or {}).get(seq_name, {})
            sample = []
            for s in shots[:6]:
                if s in fr_map:
                    sample.append(f"{s} ({fr_map[s][0]}-{fr_map[s][1]})")
                else:
                    sample.append(s)
            extra = f" ... (+{len(shots) - 6} more)" if len(shots) > 6 else ""
            lines.append(f"  {seq_name}: {', '.join(sample)}{extra}")
        if len(sequences_dict) > 12:
            lines.append(f"  ... (+{len(sequences_dict) - 12} more sequences)")
        lines.append("\nAdd these sequences & shots to the project?")
        ans = QMessageBox.question(self, "Detected Sequences & Shots", "\n".join(lines))
        return ans == QMessageBox.StandardButton.Yes

    def import_csv_or_excel(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import CSV or Excel Shot List",
            os.path.expanduser("~"),
            "Spreadsheets (*.csv *.xlsx);;CSV Files (*.csv);;Excel Files (*.xlsx)",
        )
        if not path:
            return
        try:
            ext = os.path.splitext(path)[1].lower()
            if ext == ".xlsx":
                rows = _read_xlsx_rows(path)
            else:
                try:
                    with open(path, "r", encoding="utf-8-sig") as f:
                        rows = _read_csv_rows(f.read())
                except UnicodeDecodeError:
                    with open(path, "r", encoding="latin-1") as f:
                        rows = _read_csv_rows(f.read())
            seqs, frs = _parse_shot_table_rows(rows)
            if self._confirm_import_preview(os.path.basename(path), seqs, frs):
                self._apply_parsed_shots(seqs, frs)
        except Exception as e:
            QMessageBox.warning(self, "Import Failed", f"Could not read file:\n{e}")

    def import_google_sheet(self):
        url = self.gsheet_edit.text().strip()
        if not url:
            QMessageBox.warning(self, "Missing URL", "Paste a Google Spreadsheet link first.")
            return
        try:
            rows = _fetch_google_sheet_rows(url)
            seqs, frs = _parse_shot_table_rows(rows)
            if self._confirm_import_preview("Google Spreadsheet", seqs, frs):
                self._apply_parsed_shots(seqs, frs)
        except Exception as e:
            QMessageBox.warning(self, "Google Sheet Fetch Failed", str(e))

    def open_auto_shots_dialog(self):
        default_seq = "seq01"
        if self.seq_widgets and self.seq_widgets[-1][1].text().strip():
            default_seq = self.seq_widgets[-1][1].text().strip()
        dlg = AutoShotsDialog(default_seq=default_seq, parent=self)
        if dlg.exec():
            seq, shots, f_pair = dlg.get_result()
            if not shots:
                QMessageBox.warning(self, "Invalid Range", "No shots were generated. Check First/Last/Step values.")
                return
            fr_dict = {seq: {s: f_pair for s in shots}} if f_pair else {}
            self._apply_parsed_shots({seq: shots}, fr_dict)

    def get_data(self):
        name = self.proj_name_input.text().strip()
        base_dir = self.proj_dir_input.text().strip()
        full_path = os.path.join(base_dir, name) if name and base_dir else ""

        sequences_data = {}
        for _, seq_edit, shot_edit in self.seq_widgets:
            seq_name = seq_edit.text().strip()
            if seq_name:
                shots = [s.strip() for s in shot_edit.text().split(',') if s.strip()]
                if seq_name in sequences_data:
                    for s in shots:
                        if s not in sequences_data[seq_name]:
                            sequences_data[seq_name].append(s)
                else:
                    sequences_data[seq_name] = shots

        return {
            "name": name,
            "path": full_path,
            "sequences": sequences_data,
            "frame_ranges": self.imported_frame_ranges,
        }


def build_app_icon(app_data, size=48):
    """Returns QIcon from app_data['icon'], icon/<name>, or a clean monogram fallback."""
    icon_path = (app_data.get("icon") or "").strip()
    if icon_path and os.path.exists(icon_path):
        return QIcon(icon_path)

    app_name = (app_data.get("name") or "").strip()
    if app_name and os.path.isdir(ICONS_DIR):
        for ext in (".png", ".ico", ".jpg", ".jpeg", ".svg"):
            candidate = os.path.join(ICONS_DIR, f"{app_name.lower()}{ext}")
            if os.path.exists(candidate):
                return QIcon(candidate)

    # Monogram badge fallback so apps without an icon file remain visible in grid view
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    palette = ("#0ea5e9", "#f97316", "#8b5cf6", "#10b981", "#e11d48", "#eab308")
    color_hex = palette[sum(ord(c) for c in app_name.lower()) % len(palette)] if app_name else "#4f5358"
    painter.setBrush(QColor(color_hex))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(2, 2, size - 4, size - 4, 10, 10)
    painter.setPen(QColor("#ffffff"))
    try:
        font = QFont("Segoe UI", max(10, int(size * 0.34)), QFont.Weight.Bold)
    except AttributeError:
        font = QFont("Segoe UI", max(10, int(size * 0.34)), QFont.Bold)
    painter.setFont(font)
    initials = (app_name[:2].upper() if len(app_name) >= 2 else (app_name[:1].upper() or "?"))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, initials)
    painter.end()
    return QIcon(pixmap)


def draw_ui_icon(kind, color="#cbd5e1", size=20):
    """Draw a crisp vector icon onto a QIcon using QPainter."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = float(size)
    stroke_w = max(1.4, s * 0.085)
    pen = QPen(QColor(color), stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    if kind == "home":
        path = QPainterPath()
        path.moveTo(s * 0.16, s * 0.46)
        path.lineTo(s * 0.50, s * 0.16)
        path.lineTo(s * 0.84, s * 0.46)
        path.lineTo(s * 0.84, s * 0.84)
        path.lineTo(s * 0.60, s * 0.84)
        path.lineTo(s * 0.60, s * 0.58)
        path.lineTo(s * 0.40, s * 0.58)
        path.lineTo(s * 0.40, s * 0.84)
        path.lineTo(s * 0.16, s * 0.84)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "projects":
        path = QPainterPath()
        path.moveTo(s * 0.14, s * 0.28)
        path.lineTo(s * 0.38, s * 0.28)
        path.lineTo(s * 0.46, s * 0.36)
        path.lineTo(s * 0.86, s * 0.36)
        path.lineTo(s * 0.86, s * 0.80)
        path.lineTo(s * 0.14, s * 0.80)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "applications":
        r = s * 0.27
        for gx, gy in ((0.18, 0.18), (0.55, 0.18), (0.18, 0.55), (0.55, 0.55)):
            p.drawRoundedRect(QRectF(s * gx, s * gy, r, r), s * 0.06, s * 0.06)
    elif kind == "studio":
        p.drawRect(QRectF(s * 0.22, s * 0.18, s * 0.56, s * 0.66))
        for cx in (0.36, 0.50, 0.64):
            p.drawLine(QPointF(s * cx, s * 0.34), QPointF(s * cx, s * 0.46))
            p.drawLine(QPointF(s * cx, s * 0.56), QPointF(s * cx, s * 0.68))
        p.drawLine(QPointF(s * 0.14, s * 0.84), QPointF(s * 0.86, s * 0.84))
    elif kind == "assignments":
        p.drawRoundedRect(QRectF(s * 0.22, s * 0.22, s * 0.56, s * 0.64), s * 0.08, s * 0.08)
        p.drawRoundedRect(QRectF(s * 0.36, s * 0.14, s * 0.28, s * 0.14), s * 0.05, s * 0.05)
        p.drawLine(QPointF(s * 0.34, s * 0.46), QPointF(s * 0.66, s * 0.46))
        p.drawLine(QPointF(s * 0.34, s * 0.62), QPointF(s * 0.60, s * 0.62))
    elif kind == "settings":
        p.drawEllipse(QRectF(s * 0.35, s * 0.35, s * 0.30, s * 0.30))
        import math
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p.drawLine(
                QPointF(s * 0.5 + math.cos(rad) * s * 0.26, s * 0.5 + math.sin(rad) * s * 0.26),
                QPointF(s * 0.5 + math.cos(rad) * s * 0.37, s * 0.5 + math.sin(rad) * s * 0.37),
            )
    elif kind == "plus":
        p.drawLine(QPointF(s * 0.50, s * 0.22), QPointF(s * 0.50, s * 0.78))
        p.drawLine(QPointF(s * 0.22, s * 0.50), QPointF(s * 0.78, s * 0.50))
    elif kind == "edit":
        p.drawLine(QPointF(s * 0.22, s * 0.78), QPointF(s * 0.74, s * 0.26))
        p.drawLine(QPointF(s * 0.64, s * 0.18), QPointF(s * 0.82, s * 0.36))
    elif kind in ("switch", "sync"):
        p.drawLine(QPointF(s * 0.20, s * 0.36), QPointF(s * 0.80, s * 0.36))
        p.drawLine(QPointF(s * 0.64, s * 0.22), QPointF(s * 0.80, s * 0.36))
        p.drawLine(QPointF(s * 0.64, s * 0.50), QPointF(s * 0.80, s * 0.36))
        p.drawLine(QPointF(s * 0.80, s * 0.66), QPointF(s * 0.20, s * 0.66))
        p.drawLine(QPointF(s * 0.36, s * 0.52), QPointF(s * 0.20, s * 0.66))
        p.drawLine(QPointF(s * 0.36, s * 0.80), QPointF(s * 0.20, s * 0.66))
    elif kind == "logout":
        p.drawArc(QRectF(s * 0.20, s * 0.24, s * 0.60, s * 0.60), 125 * 16, 290 * 16)
        p.drawLine(QPointF(s * 0.50, s * 0.14), QPointF(s * 0.50, s * 0.48))
    elif kind == "tracker":
        p.drawEllipse(QRectF(s * 0.20, s * 0.20, s * 0.60, s * 0.60))
        p.drawEllipse(QRectF(s * 0.38, s * 0.38, s * 0.24, s * 0.24))
        p.drawLine(QPointF(s * 0.50, s * 0.10), QPointF(s * 0.50, s * 0.26))
        p.drawLine(QPointF(s * 0.50, s * 0.74), QPointF(s * 0.50, s * 0.90))
        p.drawLine(QPointF(s * 0.10, s * 0.50), QPointF(s * 0.26, s * 0.50))
        p.drawLine(QPointF(s * 0.74, s * 0.50), QPointF(s * 0.90, s * 0.50))
    elif kind == "cache":
        for dy in (0.0, 0.18, 0.36):
            path = QPainterPath()
            path.moveTo(s * 0.50, s * (0.16 + dy))
            path.lineTo(s * 0.82, s * (0.30 + dy))
            path.lineTo(s * 0.50, s * (0.44 + dy))
            path.lineTo(s * 0.18, s * (0.30 + dy))
            path.closeSubpath()
            p.drawPath(path)
    elif kind == "review":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.56), s * 0.12, s * 0.12)
        tri = QPainterPath()
        tri.moveTo(s * 0.42, s * 0.36)
        tri.lineTo(s * 0.64, s * 0.50)
        tri.lineTo(s * 0.42, s * 0.64)
        tri.closeSubpath()
        p.setBrush(QColor(color))
        p.drawPath(tri)
    elif kind == "render":
        p.drawRoundedRect(QRectF(s * 0.18, s * 0.20, s * 0.64, s * 0.24), s * 0.05, s * 0.05)
        p.drawRoundedRect(QRectF(s * 0.18, s * 0.54, s * 0.64, s * 0.24), s * 0.05, s * 0.05)
        p.drawPoint(QPointF(s * 0.30, s * 0.32))
        p.drawPoint(QPointF(s * 0.30, s * 0.66))
        p.drawLine(QPointF(s * 0.56, s * 0.32), QPointF(s * 0.72, s * 0.32))
        p.drawLine(QPointF(s * 0.56, s * 0.66), QPointF(s * 0.72, s * 0.66))
    elif kind == "docs":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.22, s * 0.34, s * 0.58), s * 0.05, s * 0.05)
        p.drawRoundedRect(QRectF(s * 0.50, s * 0.22, s * 0.34, s * 0.58), s * 0.05, s * 0.05)
    elif kind == "key":
        p.drawEllipse(QRectF(s * 0.16, s * 0.34, s * 0.30, s * 0.30))
        p.drawLine(QPointF(s * 0.46, s * 0.49), QPointF(s * 0.84, s * 0.49))
        p.drawLine(QPointF(s * 0.70, s * 0.49), QPointF(s * 0.70, s * 0.66))
        p.drawLine(QPointF(s * 0.82, s * 0.49), QPointF(s * 0.82, s * 0.62))
    elif kind == "bell":
        path = QPainterPath()
        path.moveTo(s * 0.24, s * 0.68)
        path.lineTo(s * 0.28, s * 0.42)
        path.quadTo(s * 0.50, s * 0.14, s * 0.72, s * 0.42)
        path.lineTo(s * 0.76, s * 0.68)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(s * 0.44, s * 0.78), QPointF(s * 0.56, s * 0.78))
    elif kind == "film":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.20, s * 0.68, s * 0.60), s * 0.08, s * 0.08)
        p.drawLine(QPointF(s * 0.34, s * 0.20), QPointF(s * 0.34, s * 0.80))
        p.drawLine(QPointF(s * 0.66, s * 0.20), QPointF(s * 0.66, s * 0.80))
        p.drawLine(QPointF(s * 0.16, s * 0.42), QPointF(s * 0.34, s * 0.42))
        p.drawLine(QPointF(s * 0.16, s * 0.58), QPointF(s * 0.34, s * 0.58))
        p.drawLine(QPointF(s * 0.66, s * 0.42), QPointF(s * 0.84, s * 0.42))
        p.drawLine(QPointF(s * 0.66, s * 0.58), QPointF(s * 0.84, s * 0.58))
    elif kind == "clapper":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.38, s * 0.68, s * 0.44), s * 0.06, s * 0.06)
        p.drawLine(QPointF(s * 0.16, s * 0.36), QPointF(s * 0.80, s * 0.18))
        p.drawLine(QPointF(s * 0.34, s * 0.31), QPointF(s * 0.42, s * 0.38))
        p.drawLine(QPointF(s * 0.54, s * 0.25), QPointF(s * 0.62, s * 0.38))
    elif kind == "user":
        p.drawEllipse(QRectF(s * 0.35, s * 0.18, s * 0.30, s * 0.30))
        path = QPainterPath()
        path.moveTo(s * 0.20, s * 0.82)
        path.quadTo(s * 0.50, s * 0.54, s * 0.80, s * 0.82)
        p.drawPath(path)
    elif kind == "shield":
        path = QPainterPath()
        path.moveTo(s * 0.50, s * 0.14)
        path.lineTo(s * 0.82, s * 0.28)
        path.lineTo(s * 0.82, s * 0.52)
        path.quadTo(s * 0.80, s * 0.76, s * 0.50, s * 0.88)
        path.quadTo(s * 0.20, s * 0.76, s * 0.18, s * 0.52)
        path.lineTo(s * 0.18, s * 0.28)
        path.closeSubpath()
        p.drawPath(path)

    p.end()
    return QIcon(pm)


class SearchableComboBox(QComboBox):
    """Editable QComboBox with substring QCompleter search that keeps currentData() in sync."""

    def __init__(self, placeholder="", parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)

        le = self.lineEdit()
        le.setPlaceholderText(placeholder)
        le.setClearButtonEnabled(False)
        le.installEventFilter(self)

        self._completer = QCompleter(self.model(), self)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.popup().setStyleSheet("""
            QListView {
                background-color: #171c26;
                color: #f1f5f9;
                border: 1px solid #2e384b;
                selection-background-color: #134e8a;
            }
        """)
        self.setCompleter(self._completer)

        self._completer.activated.connect(self._on_completer_activated)
        le.editingFinished.connect(self._on_editing_finished)
        self.currentIndexChanged.connect(lambda _=0: QTimer.singleShot(0, self._reset_cursor))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx = self.width() - 14.0
        cy = self.height() / 2.0
        p.setPen(QPen(QColor("#94a3b8"), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        path = QPainterPath()
        path.moveTo(cx - 4.0, cy - 2.0)
        path.lineTo(cx, cy + 2.5)
        path.lineTo(cx + 4.0, cy - 2.0)
        p.drawPath(path)
        p.end()

    def _reset_cursor(self):
        le = self.lineEdit()
        if le is not None and not le.hasFocus():
            le.setCursorPosition(0)

    def eventFilter(self, obj, event):
        if obj is self.lineEdit() and event.type() == QEvent.Type.FocusIn:
            QTimer.singleShot(0, self.lineEdit().selectAll)
        return super().eventFilter(obj, event)

    def _on_completer_activated(self, text):
        idx = self.findText(text, Qt.MatchFlag.MatchFixedString)
        if idx >= 0:
            self.setCurrentIndex(idx)

    def _on_editing_finished(self):
        if self.count() == 0:
            self.lineEdit().setText("")
            return
        txt = self.lineEdit().text().strip()
        if not txt:
            if self.itemData(0) is None:
                self.setCurrentIndex(0)
            elif self.currentIndex() >= 0:
                self.lineEdit().setText(self.itemText(self.currentIndex()))
            return

        exact_idx = self.findText(txt, Qt.MatchFlag.MatchFixedString)
        if exact_idx >= 0:
            self.setCurrentIndex(exact_idx)
            return

        low = txt.lower()
        matches = [
            i for i in range(self.count())
            if self.itemData(i) is not None and low in self.itemText(i).lower()
        ]
        if len(matches) == 1:
            self.setCurrentIndex(matches[0])
            return

        if self.currentIndex() >= 0:
            self.lineEdit().setText(self.itemText(self.currentIndex()))


class DraggableAppWidget(QWidget):
    def __init__(self, app_data, main_window, view_mode="list", parent=None):
        super().__init__(parent)
        self.app_data = app_data
        self.main_window = main_window
        self.view_mode = view_mode

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6 if view_mode == "list" else 0)

        if view_mode == "grid":
            self.btn = QPushButton()
            self.btn.setFixedSize(72, 72)
            self.btn.setIcon(build_app_icon(app_data, size=44))
            self.btn.setIconSize(QSize(44, 44))
            self.btn.setToolTip(f"{app_data['name']}\nClick to launch • Right-click to edit")
            self.btn.setStyleSheet("""
                QPushButton {
                    background-color: transparent;
                    border: none;
                    padding: 6px;
                }
            """)
            self.btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.btn.customContextMenuRequested.connect(self._show_grid_context_menu)
            self.btn.clicked.connect(lambda: self.main_window.launch_app(self.app_data))
            layout.addWidget(self.btn)
            self.edit_btn = None
        else:
            self.btn = QPushButton(f"  {app_data['name']}")
            self.btn.setMinimumHeight(48)
            self.btn.setFont(QFont("Segoe UI", 11))
            self.btn.setStyleSheet("""
                QPushButton {
                    background-color: transparent;
                    border: none;
                    text-align: left;
                }
            """)

            if app_data.get("icon") and os.path.exists(app_data["icon"]):
                self.btn.setIcon(QIcon(app_data["icon"]))
                self.btn.setIconSize(QSize(24, 24))

            self.btn.clicked.connect(lambda: self.main_window.launch_app(self.app_data))
            layout.addWidget(self.btn, stretch=1)

            self.edit_btn = QPushButton("⚙")
            self.edit_btn.setFixedSize(40, 48)
            self.edit_btn.setToolTip(f"Modify {app_data['name']} Path")
            self.edit_btn.setStyleSheet("""
                QPushButton {
                    background-color: transparent;
                    color: #aaa;
                    font-size: 15px;
                    border: none;
                }
                QPushButton:hover {
                    color: #fff;
                }
            """)
            self.edit_btn.clicked.connect(lambda: self.main_window.edit_specific_app(self.app_data))
            layout.addWidget(self.edit_btn)

    def _show_grid_context_menu(self, pos):
        menu = QMenu(self)
        launch_act = menu.addAction(f"Launch {self.app_data['name']}")
        edit_act = menu.addAction(f"Edit {self.app_data['name']}...")
        chosen = menu.exec(self.btn.mapToGlobal(pos))
        if chosen == launch_act:
            self.main_window.launch_app(self.app_data)
        elif chosen == edit_act:
            self.main_window.edit_specific_app(self.app_data)


class AppListWidget(QListWidget):
    def __init__(self, main_window, parent=None):
        super().__init__(parent)
        self.main_window = main_window
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.set_view_mode("list")

    def set_view_mode(self, mode):
        if mode == "grid":
            self.setViewMode(QListWidget.ViewMode.IconMode)
            self.setFlow(QListWidget.Flow.LeftToRight)
            self.setWrapping(True)
            self.setResizeMode(QListWidget.ResizeMode.Adjust)
            self.setMovement(QListWidget.Movement.Static)
            self.setSpacing(10)
            self.setGridSize(QSize(84, 84))
            self.setStyleSheet("""
                QListWidget {
                    background: transparent;
                    border: none;
                }
                QListWidget::item {
                    background-color: #3c3f41;
                    border: 1px solid #555;
                    border-radius: 8px;
                }
                QListWidget::item:hover {
                    background-color: #4b4e50;
                    border: 1px solid #777;
                }
                QListWidget::item:selected {
                    background-color: #4b4e50;
                    border: 1px solid #0ea5e9;
                }
            """)
        else:
            self.setViewMode(QListWidget.ViewMode.ListMode)
            self.setFlow(QListWidget.Flow.TopToBottom)
            self.setWrapping(False)
            self.setResizeMode(QListWidget.ResizeMode.Fixed)
            self.setMovement(QListWidget.Movement.Static)
            self.setSpacing(0)
            self.setGridSize(QSize())
            self.setStyleSheet("""
                QListWidget {
                    background: transparent;
                    border: none;
                }
                QListWidget::item {
                    background-color: #3c3f41;
                    border: 1px solid #555;
                    border-radius: 4px;
                    margin-bottom: 6px;
                }
                QListWidget::item:hover {
                    background-color: #4b4e50;
                    border: 1px solid #777;
                }
                QListWidget::item:selected {
                    background-color: #4b4e50;
                    border: 1px solid #0ea5e9;
                }
            """)

    def dropEvent(self, event):
        super().dropEvent(event)
        self.main_window.save_app_order()


class VFXLauncher(QWidget):
    def __init__(self, license_state=None):
        super().__init__()
        self.current_sequences = {}
        self.apps_data = self.load_json(DATA_FILE, DEFAULT_DATA)
        self.projects_data = self.load_json(PROJECTS_FILE, [])
        self.ui_settings = self.load_ui_settings()
        self.app_view_mode = self.ui_settings.get("app_view_mode", "list")
        if self.app_view_mode not in ("list", "grid"):
            self.app_view_mode = "list"
        self.studio_cfg = studio_config.load_studio_config()
        self.is_studio_admin = (self.studio_cfg.get("role") == "admin")
        self.studio_remote_cache = {}
        self.studio_sync_busy = False
        self._relay_status = "unconfigured"
        self._relay_check_busy = False
        self._pending_relay_status = None
        self._prompted_unmapped_projects = set()
        self.locked_username = self.get_username()
        self.web_server_process = None
        self.cache_server_process = None
        self.tracker_server_process = None
        self.sync_server_process = None
        self.render_server_process = None
        self.syncthing_process = None
        self.relay_process = None
        self.cloudflared_process = None
        self._force_quit = False
        self._tray_notified = False
        self._service_proj_paths = {}
        self.tray_icon = None
        self.initUI()
        self._init_tray_icon()
        if os.name == "nt" and self.ui_settings.get("auto_start_windows", True):
            if not _is_windows_startup_enabled():
                _set_windows_startup(True)
        self.update_studio_banner()

        # Background studio sync (updates studio name, assigned projects, and checks user removal)
        if self.studio_cfg.get("configured"):
            QTimer.singleShot(800, self.sync_studio_state_async)
            self.studio_timer = QTimer(self)
            self.studio_timer.timeout.connect(self.sync_studio_state_async)
            self.studio_timer.start(45 * 1000)

        # Background Relay health monitor (Green=connected, Red=disconnected, Gray=not configured)
        self._relay_poll_timer = QTimer(self)
        self._relay_poll_timer.timeout.connect(self._drain_relay_health_status)
        self._relay_poll_timer.start(400)
        QTimer.singleShot(300, self.check_relay_health_async)
        self._relay_health_timer = QTimer(self)
        self._relay_health_timer.timeout.connect(self.check_relay_health_async)
        self._relay_health_timer.start(20 * 1000)

        # Auto-start Relay + background services on Studio startup
        if self.studio_cfg.get("configured"):
            QTimer.singleShot(600, self._on_studio_session_started)

    def load_ui_settings(self):
        if os.path.exists(SETTINGS_FILE) and os.path.getsize(SETTINGS_FILE) > 0:
            try:
                with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception as e:
                print(f"Error loading settings ({SETTINGS_FILE}): {e}")
        return {}

    def save_ui_settings(self):
        self.ui_settings["app_view_mode"] = self.app_view_mode
        try:
            with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
                json.dump(self.ui_settings, f, indent=4)
        except Exception as e:
            print(f"Error saving settings ({SETTINGS_FILE}): {e}")

    def _tool_cmd(self, script_path, *args):
        if getattr(sys, "frozen", False):
            return [sys.executable, "--run-tool", script_path, *args]
        return [sys.executable, script_path, *args]

    def load_json(self, filepath, default):
        if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
            try:
                with open(filepath, 'r') as f:
                    return json.load(f)
            except Exception as e:
                print(f"Error loading JSON ({filepath}): {e}")
                return default
        else:
            self.save_json(filepath, default)
            return default

    def save_json(self, filepath, data):
        try:
            with open(filepath, 'w') as f:
                json.dump(data, f, indent=4)
        except Exception as e:
            QMessageBox.critical(self, "Save Error", f"Could not save settings.\n{e}")

    def create_separator(self):
        line = QFrame()
        try:
            line.setFrameShape(QFrame.Shape.HLine)
            line.setFrameShadow(QFrame.Shadow.Sunken)
        except AttributeError:
            line.setFrameShape(QFrame.HLine)
            line.setFrameShadow(QFrame.Sunken)
        line.setStyleSheet("background-color: #555555; margin: 5px 0px;")
        return line

    def get_username(self):
        for item in self.projects_data:
            if isinstance(item, dict) and item.get("_type") == "user_config":
                saved = (item.get("username") or "").strip()
                if saved:
                    return saved
        fallback = os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or ""
        if fallback:
            self.set_username(fallback)
        return fallback

    def set_username(self, name):
        found = False
        for item in self.projects_data:
            if isinstance(item, dict) and item.get("_type") == "user_config":
                item["username"] = name
                found = True
                break
        if not found:
            self.projects_data.insert(0, {"_type": "user_config", "username": name})
        self.save_json(PROJECTS_FILE, self.projects_data)

    def get_current_project_path(self):
        return self.proj_combo.currentData()

    def build_tool_env(self):
        env = os.environ.copy()
        # Strip PyInstaller / JarvisPipe's bundled Qt6/Python paths so external DCCs (Nuke, Houdini, Blender, RV)
        # never load incompatible Qt plugins from _internal/PySide6/plugins.
        for var in (
            "QT_PLUGIN_PATH",
            "QT_QPA_PLATFORM_PLUGIN_PATH",
            "QML2_IMPORT_PATH",
            "QML_IMPORT_PATH",
            "QT_DATA_PATH",
            "PYTHONHOME",
            "_MEIPASS2",
        ):
            env.pop(var, None)
        if getattr(sys, "frozen", False):
            meipass = getattr(sys, "_MEIPASS", "")
            internal_dir = os.path.join(BASE_DIR, "_internal")
            path_val = env.get("PATH", "")
            if path_val:
                cleaned_parts = []
                for p in path_val.split(os.pathsep):
                    np = os.path.normcase(os.path.normpath(p)) if p else ""
                    if not np:
                        continue
                    if (meipass and np.startswith(os.path.normcase(os.path.normpath(meipass)))) or (
                        np.startswith(os.path.normcase(os.path.normpath(internal_dir)))
                    ):
                        continue
                    cleaned_parts.append(p)
                env["PATH"] = os.pathsep.join(cleaned_parts)
        env["VFX_USER"] = self.locked_username
        env["JARVIS_RELAY_URL"] = studio_config.get_relay_url()
        return env

    def terminate_all_subprocesses(self):
        procs = []
        for attr in (
            'web_server_process', 'cache_server_process', 'tracker_server_process',
            'sync_server_process', 'render_server_process', 'syncthing_process',
            'relay_process', 'cloudflared_process'
        ):
            proc = getattr(self, attr, None)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    procs.append(proc)
                except Exception:
                    pass
        for proc in procs:
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _make_app_tile(self, text, icon, callback, tooltip="", app_data=None):
        btn = QToolButton()
        btn.setText(text)
        btn.setIcon(icon)
        btn.setIconSize(QSize(34, 34))
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        btn.setFixedHeight(84)
        btn.setMinimumWidth(0)
        btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.setStyleSheet("""
            QToolButton {
                background-color: #222938;
                color: #e2e8f0;
                border: 1px solid #2e374a;
                border-radius: 8px;
                padding: 10px 6px 8px 6px;
                font-size: 11px;
                font-weight: 600;
            }
            QToolButton:hover {
                background-color: #2a3346;
                border: 1px solid #3b82f6;
                color: #ffffff;
            }
            QToolButton:pressed {
                background-color: #1c2230;
            }
        """)
        btn.clicked.connect(callback)
        if app_data is not None:
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(lambda pos, a=app_data, b=btn: self._show_home_tile_menu(a, b, pos))
        return btn

    def _show_home_tile_menu(self, app_data, btn, pos):
        menu = QMenu(self)
        launch_act = menu.addAction(f"Launch {app_data['name']}")
        edit_act = menu.addAction(f"Edit {app_data['name']}...")
        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen == launch_act:
            self.launch_app(app_data)
        elif chosen == edit_act:
            self.edit_specific_app(app_data)

    def _switch_nav_page(self, idx):
        self.page_stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == idx)
            icon_kind = btn.property("icon_kind")
            btn.setIcon(draw_ui_icon(icon_kind, "#ffffff" if i == idx else "#94a3b8", 17))
        if idx == 4:
            self._mark_assignments_seen()

    def initUI(self):
        self.setWindowTitle('Jarvis VFX Launcher')
        for _ico_cand in (
            os.path.join(BASE_DIR, "icon", "jarvis_pipe.ico"),
            os.path.join(BASE_DIR, "icon", "jarvis_logo.png"),
        ):
            if os.path.isfile(_ico_cand):
                self.setWindowIcon(QIcon(_ico_cand))
                break
        self.resize(980, 680)
        self.setMinimumSize(860, 580)
        self.setStyleSheet("VFXLauncher { background-color: #12161f; }")

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ================= LEFT SIDEBAR =================
        sidebar = QFrame()
        sidebar.setFixedWidth(214)
        sidebar.setStyleSheet("""
            QFrame {
                background-color: #151a24;
                border-right: 1px solid #1f2937;
            }
        """)
        sb_col = QVBoxLayout(sidebar)
        sb_col.setContentsMargins(12, 18, 12, 14)
        sb_col.setSpacing(4)

        nav_items = [
            ("Home", "home"),
            ("Projects", "projects"),
            ("Studio", "studio"),
            ("Assignments", "assignments"),
            ("Settings", "settings"),
            ("Admin", "shield"),
        ]
        self._nav_buttons = []
        for idx, (label, ikind) in enumerate(nav_items):
            nb = QPushButton(f"  {label}")
            nb.setCheckable(True)
            nb.setChecked(idx == 0)
            nb.setProperty("icon_kind", ikind)
            nb.setIcon(draw_ui_icon(ikind, "#ffffff" if idx == 0 else "#94a3b8", 17))
            nb.setIconSize(QSize(17, 17))
            nb.setFixedHeight(38)
            nb.setCursor(Qt.CursorShape.PointingHandCursor)
            nb.setStyleSheet("""
                QPushButton {
                    background-color: transparent;
                    color: #94a3b8;
                    border: none;
                    border-radius: 8px;
                    text-align: left;
                    padding: 0px 12px;
                    font-size: 13px;
                    font-weight: 500;
                }
                QPushButton:hover {
                    background-color: #1e2636;
                    color: #f1f5f9;
                }
                QPushButton:checked {
                    background-color: #134e8a;
                    color: #ffffff;
                    font-weight: 600;
                }
            """)
            nb.clicked.connect(lambda _=False, i=idx: self._switch_nav_page(i))
            if label in ("Admin", "Assignments"):
                nb.setVisible(False)
            sb_col.addWidget(nb)
            self._nav_buttons.append(nb)

        sb_col.addStretch()

        # Sidebar bottom profile card
        profile_card = QFrame()
        profile_card.setStyleSheet("""
            QFrame {
                background-color: transparent;
                border: none;
                border-top: 1px solid #1f2937;
                padding-top: 10px;
            }
        """)
        pc_row = QHBoxLayout(profile_card)
        pc_row.setContentsMargins(4, 10, 4, 2)
        pc_row.setSpacing(10)

        uname = self.locked_username or "Artist"
        self.sidebar_avatar_lbl = QLabel(uname[:1].upper())
        self.sidebar_avatar_lbl.setFixedSize(34, 34)
        self.sidebar_avatar_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sidebar_avatar_lbl.setStyleSheet("""
            background-color: #262e3d;
            color: #f1f5f9;
            border: 1px solid #334155;
            border-radius: 17px;
            font-size: 14px;
            font-weight: bold;
        """)
        pc_row.addWidget(self.sidebar_avatar_lbl)

        pc_text = QVBoxLayout()
        pc_text.setContentsMargins(0, 0, 0, 0)
        pc_text.setSpacing(1)
        self.sidebar_user_lbl = QLabel(uname)
        self.sidebar_user_lbl.setStyleSheet("color: #f1f5f9; font-size: 12px; font-weight: bold; border: none;")
        pc_text.addWidget(self.sidebar_user_lbl)

        self.sidebar_studio_lbl = QLabel("Standalone Mode")
        self.sidebar_studio_lbl.setStyleSheet("color: #64748b; font-size: 10px; border: none;")
        pc_text.addWidget(self.sidebar_studio_lbl)
        pc_row.addLayout(pc_text, stretch=1)

        sb_col.addWidget(profile_card)
        root_layout.addWidget(sidebar)

        # ================= RIGHT CONTENT AREA =================
        right_col = QWidget()
        right_col.setStyleSheet("background-color: #12161f;")
        right_vbox = QVBoxLayout(right_col)
        right_vbox.setContentsMargins(0, 0, 0, 0)
        right_vbox.setSpacing(0)

        self.page_stack = QStackedWidget()
        right_vbox.addWidget(self.page_stack, stretch=1)

        # ---------- PAGE 0: HOME ----------
        home_page = QWidget()
        home_layout = QVBoxLayout(home_page)
        home_layout.setContentsMargins(24, 20, 24, 14)
        home_layout.setSpacing(16)

        # Header Row: Welcome + Switch Studio / Logout
        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        welcome_col = QVBoxLayout()
        welcome_col.setSpacing(2)
        self.welcome_title_lbl = QLabel(f"Welcome, {uname}")
        self.welcome_title_lbl.setStyleSheet("color: #f8fafc; font-size: 22px; font-weight: bold;")
        welcome_col.addWidget(self.welcome_title_lbl)

        welcome_sub = QLabel("Manage your project, launch apps, and access VFX tools.")
        welcome_sub.setStyleSheet("color: #94a3b8; font-size: 12px;")
        welcome_col.addWidget(welcome_sub)
        header_row.addLayout(welcome_col, stretch=1)

        self.home_studio_badge = QPushButton(" Studio")
        self.home_studio_badge.setIcon(draw_ui_icon("studio", "#38bdf8", 15))
        self.home_studio_badge.setIconSize(QSize(15, 15))
        self.home_studio_badge.setFixedHeight(32)
        self.home_studio_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.home_studio_badge.setToolTip("Connected Studio — click to open Studio tab")
        self.home_studio_badge.setStyleSheet("""
            QPushButton {
                background-color: #171c26;
                color: #38bdf8;
                border: 1px solid #2e384b;
                border-radius: 6px;
                padding: 0px 14px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #1f2633; border-color: #38bdf8; }
        """)
        self.home_studio_badge.clicked.connect(lambda: self._switch_nav_page(2))
        self.home_studio_badge.setVisible(False)
        header_row.addWidget(self.home_studio_badge)

        self.connect_studio_btn = QPushButton(" Login")
        self.connect_studio_btn.setIcon(draw_ui_icon("user", "#ffffff", 15))
        self.connect_studio_btn.setIconSize(QSize(15, 15))
        self.connect_studio_btn.setFixedHeight(32)
        self.connect_studio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.connect_studio_btn.setToolTip("Log in to a Studio or configure a Studio")
        self.connect_studio_btn.setStyleSheet("""
            QPushButton {
                background-color: #16a34a;
                color: #ffffff;
                border: 1px solid #15803d;
                border-radius: 6px;
                padding: 0px 16px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #22c55e; border-color: #4ade80; }
        """)
        self.connect_studio_btn.clicked.connect(self.open_studio_connect_dialog)
        header_row.addWidget(self.connect_studio_btn)

        self.logout_studio_btn = QPushButton(" Logout")
        self.logout_studio_btn.setIcon(draw_ui_icon("logout", "#ffffff", 15))
        self.logout_studio_btn.setIconSize(QSize(15, 15))
        self.logout_studio_btn.setFixedHeight(32)
        self.logout_studio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.logout_studio_btn.setToolTip("Log out from Studio and switch to Standalone mode")
        self.logout_studio_btn.setStyleSheet("""
            QPushButton {
                background-color: #dc2626;
                color: #ffffff;
                border: 1px solid #b91c1c;
                border-radius: 6px;
                padding: 0px 16px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #ef4444; border-color: #f87171; }
        """)
        self.logout_studio_btn.clicked.connect(self.logout_to_standalone)
        self.logout_studio_btn.setVisible(False)
        header_row.addWidget(self.logout_studio_btn)
        home_layout.addLayout(header_row)

        # Primary CTA Buttons Row
        cta_row = QHBoxLayout()
        cta_row.setSpacing(12)

        self.new_proj_btn = QPushButton(" New Project")
        self.new_proj_btn.setIcon(draw_ui_icon("plus", "#ffffff", 16))
        self.new_proj_btn.setIconSize(QSize(16, 16))
        self.new_proj_btn.setFixedSize(162, 38)
        self.new_proj_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_proj_btn.setStyleSheet("""
            QPushButton {
                background-color: #0b84f3;
                color: #ffffff;
                border: none;
                border-radius: 8px;
                font-size: 13px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #1f93ff; }
            QPushButton:pressed { background-color: #096dd9; }
        """)
        self.new_proj_btn.clicked.connect(self.add_new_project)
        cta_row.addWidget(self.new_proj_btn)

        self.mod_proj_btn = QPushButton(" Edit Project")
        self.mod_proj_btn.setIcon(draw_ui_icon("edit", "#e2e8f0", 15))
        self.mod_proj_btn.setIconSize(QSize(15, 15))
        self.mod_proj_btn.setFixedSize(162, 38)
        self.mod_proj_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mod_proj_btn.setStyleSheet("""
            QPushButton {
                background-color: #222938;
                color: #e2e8f0;
                border: 1px solid #313b4f;
                border-radius: 8px;
                font-size: 13px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #2c3548; border-color: #475569; }
        """)
        self.mod_proj_btn.clicked.connect(self.modify_active_project)
        cta_row.addWidget(self.mod_proj_btn)

        self.set_projects_btn = QPushButton(" Set Projects")
        self.set_projects_btn.setIcon(draw_ui_icon("projects", "#ffffff", 15))
        self.set_projects_btn.setIconSize(QSize(15, 15))
        self.set_projects_btn.setFixedSize(162, 38)
        self.set_projects_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.set_projects_btn.setToolTip("Set or change local folders for your assigned Studio projects")
        self.set_projects_btn.setStyleSheet("""
            QPushButton {
                background-color: #0284c7;
                color: #ffffff;
                border: none;
                border-radius: 8px;
                font-size: 13px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #0ea5e9; }
        """)
        self.set_projects_btn.clicked.connect(self.open_set_projects_dialog)
        self.set_projects_btn.setVisible(False)
        cta_row.addWidget(self.set_projects_btn)
        cta_row.addStretch()
        home_layout.addLayout(cta_row)

        # Project Context Card
        ctx_card = QFrame()
        ctx_card.setStyleSheet("""
            QFrame#ctxCard {
                background-color: #171c26;
                border: 1px solid #262e3d;
                border-radius: 10px;
            }
        """)
        ctx_card.setObjectName("ctxCard")
        ctx_vbox = QVBoxLayout(ctx_card)
        ctx_vbox.setContentsMargins(18, 14, 18, 16)
        ctx_vbox.setSpacing(10)

        ctx_title = QLabel("Project Context")
        ctx_title.setStyleSheet("color: #f1f5f9; font-size: 14px; font-weight: bold; background: transparent; border: none;")
        ctx_vbox.addWidget(ctx_title)

        ctx_grid = QHBoxLayout()
        ctx_grid.setSpacing(12)

        field_style = """
            QComboBox, QLineEdit {
                background-color: #202735;
                color: #f1f5f9;
                border: 1px solid #2e384b;
                border-radius: 7px;
                padding: 4px 10px;
                font-size: 12px;
                min-height: 30px;
            }
            QComboBox:hover, QLineEdit:hover { border-color: #3b82f6; }
            QComboBox:focus, QLineEdit:focus { border-color: #0b84f3; }
            QComboBox::drop-down { border: none; width: 26px; }
            QComboBox::down-arrow { width: 0px; height: 0px; image: none; }
        """

        self.proj_combo = SearchableComboBox("Type to search project...")
        self.proj_combo.setStyleSheet(field_style)
        self.proj_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.proj_combo.setMinimumContentsLength(6)
        self.proj_combo.lineEdit().addAction(draw_ui_icon("projects", "#94a3b8", 15), QLineEdit.ActionPosition.LeadingPosition)

        self.seq_combo = SearchableComboBox("Type to search sequence...")
        self.seq_combo.setStyleSheet(field_style)
        self.seq_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.seq_combo.setMinimumContentsLength(6)
        self.seq_combo.lineEdit().addAction(draw_ui_icon("film", "#94a3b8", 15), QLineEdit.ActionPosition.LeadingPosition)

        self.shot_combo = SearchableComboBox("Type to search shot...")
        self.shot_combo.setStyleSheet(field_style)
        self.shot_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.shot_combo.setMinimumContentsLength(6)
        self.shot_combo.lineEdit().addAction(draw_ui_icon("clapper", "#94a3b8", 15), QLineEdit.ActionPosition.LeadingPosition)

        self.user_input = QLineEdit()
        self.user_input.setMinimumWidth(0)
        self.user_input.setText(self.locked_username)
        self.user_input.setReadOnly(True)
        self.user_input.setToolTip("Username is locked to the artist name configured during installation.")
        self.user_input.setStyleSheet(field_style)
        self.user_input.addAction(draw_ui_icon("user", "#94a3b8", 15), QLineEdit.ActionPosition.LeadingPosition)

        for lbl_txt, widget in (
            ("Project", self.proj_combo),
            ("Sequence", self.seq_combo),
            ("Shot", self.shot_combo),
            ("User", self.user_input),
        ):
            col_box = QVBoxLayout()
            col_box.setSpacing(5)
            lbl = QLabel(lbl_txt)
            lbl.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent; border: none;")
            col_box.addWidget(lbl)
            col_box.addWidget(widget)
            ctx_grid.addLayout(col_box, stretch=1)

        ctx_vbox.addLayout(ctx_grid)
        home_layout.addWidget(ctx_card)

        self.proj_combo.currentIndexChanged.connect(self.on_project_changed)
        self.seq_combo.currentIndexChanged.connect(self.on_sequence_changed)
        self.shot_combo.currentIndexChanged.connect(self._update_open_explorer_btn)
        self.refresh_projects_combo()

        # Applications Card (Home unified tile grid)
        apps_card = QFrame()
        apps_card.setObjectName("appsCard")
        apps_card.setStyleSheet("""
            QFrame#appsCard {
                background-color: #171c26;
                border: 1px solid #262e3d;
                border-radius: 10px;
            }
        """)
        apps_vbox = QVBoxLayout(apps_card)
        apps_vbox.setContentsMargins(18, 14, 18, 16)
        apps_vbox.setSpacing(12)

        apps_hdr = QHBoxLayout()
        apps_title = QLabel("Applications")
        apps_title.setStyleSheet("color: #f1f5f9; font-size: 14px; font-weight: bold; background: transparent; border: none;")
        apps_hdr.addWidget(apps_title)
        apps_hdr.addStretch()

        quick_btn_style = """
            QPushButton {
                background-color: #222938;
                color: #cbd5e1;
                border: 1px solid #2e384b;
                border-radius: 5px;
                padding: 3px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #2c3548; color: #ffffff; }
        """
        home_add_app_btn = QPushButton("+ Add App")
        home_add_app_btn.setStyleSheet(quick_btn_style)
        home_add_app_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        home_add_app_btn.clicked.connect(self.add_new_app)
        apps_hdr.addWidget(home_add_app_btn)

        home_edit_apps_btn = QPushButton("Edit Apps")
        home_edit_apps_btn.setStyleSheet(quick_btn_style)
        home_edit_apps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        home_edit_apps_btn.clicked.connect(self.manage_all_apps)
        apps_hdr.addWidget(home_edit_apps_btn)

        apps_vbox.addLayout(apps_hdr)

        apps_scroll = QScrollArea()
        apps_scroll.setWidgetResizable(True)
        apps_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        apps_scroll.setFrameShape(QFrame.Shape.NoFrame)
        apps_scroll.setStyleSheet("background: transparent; border: none;")
        self.home_apps_container = QWidget()
        self.home_apps_container.setStyleSheet("background: transparent;")
        self.home_apps_grid = QGridLayout(self.home_apps_container)
        self.home_apps_grid.setContentsMargins(0, 0, 0, 0)
        self.home_apps_grid.setSpacing(10)
        apps_scroll.setWidget(self.home_apps_container)
        apps_vbox.addWidget(apps_scroll, stretch=1)

        home_layout.addWidget(apps_card, stretch=1)
        self.page_stack.addWidget(home_page)

        # ---------- PAGE 1: PROJECTS ----------
        projects_page = QWidget()
        proj_p_lay = QVBoxLayout(projects_page)
        proj_p_lay.setContentsMargins(24, 20, 24, 16)
        proj_p_lay.setSpacing(14)

        p_top = QHBoxLayout()
        p_hdr = QLabel("Projects")
        p_hdr.setStyleSheet("color: #f8fafc; font-size: 20px; font-weight: bold;")
        p_top.addWidget(p_hdr)
        p_top.addStretch()
        for txt, cb, bg in (
            ("+ New Project", self.add_new_project, "#0b84f3"),
            ("Edit Active Project", self.modify_active_project, "#222938"),
            ("Set Local Project Folders", self.open_set_projects_dialog, "#0284c7"),
        ):
            b = QPushButton(txt)
            b.setFixedHeight(32)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(f"background-color: {bg}; color: #ffffff; border: 1px solid #303a4e; border-radius: 7px; padding: 0px 14px; font-weight: bold; font-size: 12px;")
            b.clicked.connect(cb)
            p_top.addWidget(b)
        proj_p_lay.addLayout(p_top)

        p_card = QFrame()
        p_card.setObjectName("projListCard")
        p_card.setStyleSheet("QFrame#projListCard { background-color: #171c26; border: 1px solid #262e3d; border-radius: 10px; }")
        p_card_lay = QVBoxLayout(p_card)
        p_card_lay.setContentsMargins(14, 14, 14, 14)
        p_card_lay.setSpacing(10)

        p_hdr_row = QHBoxLayout()
        p_hdr_row.setSpacing(10)
        p_desc = QLabel("All projects (Standalone and Studio). Studio projects require Studio login to appear in the Home Project selector.")
        p_desc.setWordWrap(True)
        p_desc.setStyleSheet("color: #94a3b8; font-size: 12px; border: none;")
        p_hdr_row.addWidget(p_desc, stretch=1)

        self.projects_filter = "all"
        self._proj_filter_btns = {}
        filter_wrap = QFrame()
        filter_wrap.setStyleSheet("QFrame { background-color: #12161f; border: 1px solid #262e3d; border-radius: 6px; }")
        fw_lay = QHBoxLayout(filter_wrap)
        fw_lay.setContentsMargins(3, 3, 3, 3)
        fw_lay.setSpacing(3)
        for key, label in (("all", "All"), ("standalone", "Standalone"), ("studio", "Studio")):
            fb = QPushButton(label)
            fb.setCheckable(True)
            fb.setChecked(key == "all")
            fb.setFixedHeight(24)
            fb.setCursor(Qt.CursorShape.PointingHandCursor)
            fb.setStyleSheet("""
                QPushButton {
                    background-color: transparent;
                    color: #94a3b8;
                    border: none;
                    border-radius: 4px;
                    padding: 0px 10px;
                    font-size: 11px;
                    font-weight: 600;
                }
                QPushButton:hover { color: #f1f5f9; }
                QPushButton:checked {
                    background-color: #134e8a;
                    color: #ffffff;
                }
            """)
            fb.clicked.connect(lambda _=False, k=key: self._set_projects_filter(k))
            fw_lay.addWidget(fb)
            self._proj_filter_btns[key] = fb
        p_hdr_row.addWidget(filter_wrap)

        self.btn_restore_hidden_projects = QPushButton("Restore Hidden")
        self.btn_restore_hidden_projects.setFixedHeight(28)
        self.btn_restore_hidden_projects.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_restore_hidden_projects.setStyleSheet("""
            QPushButton {
                background-color: #1e293b;
                color: #38bdf8;
                border: 1px solid #0284c7;
                border-radius: 6px;
                padding: 0px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #0284c7; color: #ffffff; }
        """)
        self.btn_restore_hidden_projects.clicked.connect(self._open_restore_hidden_projects_dialog)
        self.btn_restore_hidden_projects.setVisible(False)
        p_hdr_row.addWidget(self.btn_restore_hidden_projects)

        p_card_lay.addLayout(p_hdr_row)

        proj_scroll = QScrollArea()
        proj_scroll.setWidgetResizable(True)
        proj_scroll.setFrameShape(QFrame.Shape.NoFrame)
        proj_scroll.setStyleSheet("background: transparent; border: none;")
        self.projects_list_container = QWidget()
        self.projects_list_container.setStyleSheet("background: transparent;")
        self.projects_list_layout = QVBoxLayout(self.projects_list_container)
        self.projects_list_layout.setContentsMargins(0, 0, 0, 0)
        self.projects_list_layout.setSpacing(8)
        proj_scroll.setWidget(self.projects_list_container)
        p_card_lay.addWidget(proj_scroll, stretch=1)

        proj_p_lay.addWidget(p_card, stretch=1)
        self.page_stack.addWidget(projects_page)

        # ---------- APPLICATIONS SUB-TAB WIDGET (mounted inside Settings -> Applications) ----------
        apps_page = QWidget()
        apps_p_lay = QVBoxLayout(apps_page)
        apps_p_lay.setContentsMargins(16, 14, 16, 14)
        apps_p_lay.setSpacing(12)
        ap_top = QHBoxLayout()
        ap_lbl = QLabel("Applications Manager")
        ap_lbl.setStyleSheet("color: #f8fafc; font-size: 16px; font-weight: bold;")
        ap_top.addWidget(ap_lbl)
        ap_top.addStretch()

        self.view_mode_btn = QPushButton()
        self.view_mode_btn.setFixedSize(72, 30)
        self.view_mode_btn.setStyleSheet(quick_btn_style)
        self.view_mode_btn.clicked.connect(self.toggle_app_view_mode)
        ap_top.addWidget(self.view_mode_btn)

        ap_add_btn = QPushButton("+ Add App")
        ap_add_btn.setFixedHeight(30)
        ap_add_btn.setStyleSheet("background-color: #0b84f3; color: #ffffff; border: none; border-radius: 6px; padding: 0px 12px; font-size: 12px; font-weight: bold;")
        ap_add_btn.clicked.connect(self.add_new_app)
        ap_top.addWidget(ap_add_btn)

        ap_edit_btn = QPushButton("Edit Apps")
        ap_edit_btn.setFixedHeight(30)
        ap_edit_btn.setStyleSheet(quick_btn_style)
        ap_edit_btn.clicked.connect(self.manage_all_apps)
        ap_top.addWidget(ap_edit_btn)
        apps_p_lay.addLayout(ap_top)

        ap_hint = QLabel("Drag and drop apps below to reorder them on your Home dashboard.")
        ap_hint.setStyleSheet("color: #94a3b8; font-size: 12px;")
        apps_p_lay.addWidget(ap_hint)

        self.app_list_widget = AppListWidget(self)
        self.app_list_widget.set_view_mode(self.app_view_mode)
        self.update_view_mode_button()
        apps_p_lay.addWidget(self.app_list_widget, stretch=1)

        # ---------- PAGE 2: STUDIO ----------
        studio_page = QWidget()
        st_p_lay = QVBoxLayout(studio_page)
        st_p_lay.setContentsMargins(24, 20, 24, 16)
        st_p_lay.setSpacing(14)
        st_hdr = QLabel("Studio")
        st_hdr.setStyleSheet("color: #f8fafc; font-size: 20px; font-weight: bold;")
        st_p_lay.addWidget(st_hdr)

        self.studio_banner = QFrame()
        self.studio_banner.setObjectName("studioCard")
        self.studio_banner.setStyleSheet("QFrame#studioCard { background-color: #171c26; border: 1px solid #262e3d; border-radius: 10px; }")
        sb_layout = QVBoxLayout(self.studio_banner)
        sb_layout.setContentsMargins(18, 16, 18, 16)
        sb_layout.setSpacing(12)

        st_row1 = QHBoxLayout()
        self.studio_name_lbl = QLabel("Studio: Not Configured")
        self.studio_name_lbl.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 15px; border: none;")
        st_row1.addWidget(self.studio_name_lbl)

        self.edit_studio_btn = QPushButton("Rename")
        self.edit_studio_btn.setFixedHeight(26)
        self.edit_studio_btn.setToolTip("Rename Studio (Admin Only)")
        self.edit_studio_btn.setStyleSheet(quick_btn_style)
        self.edit_studio_btn.clicked.connect(self.edit_studio_name)
        self.edit_studio_btn.setVisible(False)
        st_row1.addWidget(self.edit_studio_btn)
        st_row1.addStretch()

        self.studio_id_lbl = QLabel("ID: —")
        self.studio_id_lbl.setToolTip("Unique Studio ID (Immutable)")
        self.studio_id_lbl.setStyleSheet("color: #94a3b8; font-family: Consolas; font-size: 12px; border: none;")
        st_row1.addWidget(self.studio_id_lbl)

        st_switch_btn = QPushButton("Switch / Connect Studio")
        st_switch_btn.setFixedHeight(30)
        st_switch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        st_switch_btn.setStyleSheet("background-color: #0b84f3; color: #ffffff; border: none; border-radius: 6px; padding: 0px 14px; font-weight: bold; font-size: 12px;")
        st_switch_btn.clicked.connect(self.open_studio_connect_dialog)
        st_row1.addWidget(st_switch_btn)
        sb_layout.addLayout(st_row1)

        recent_hdr = QLabel("Recent Connected Studios")
        recent_hdr.setStyleSheet("color: #cbd5e1; font-size: 13px; font-weight: bold; border: none; margin-top: 4px;")
        sb_layout.addWidget(recent_hdr)

        recent_scroll = QScrollArea()
        recent_scroll.setWidgetResizable(True)
        recent_scroll.setFrameShape(QFrame.Shape.NoFrame)
        recent_scroll.setStyleSheet("background: transparent; border: none;")
        self.recent_studios_container = QWidget()
        self.recent_studios_container.setStyleSheet("background: transparent;")
        self.recent_studios_layout = QVBoxLayout(self.recent_studios_container)
        self.recent_studios_layout.setContentsMargins(0, 0, 0, 0)
        self.recent_studios_layout.setSpacing(8)
        recent_scroll.setWidget(self.recent_studios_container)
        sb_layout.addWidget(recent_scroll, stretch=1)

        st_p_lay.addWidget(self.studio_banner, stretch=1)
        self.page_stack.addWidget(studio_page)

        # ---------- PAGE 4: ASSIGNMENTS ----------
        assign_page = QWidget()
        as_lay = QVBoxLayout(assign_page)
        as_lay.setContentsMargins(24, 20, 24, 16)
        as_lay.setSpacing(14)

        as_top = QHBoxLayout()
        as_hdr = QLabel("Studio Assignments")
        as_hdr.setStyleSheet("color: #f8fafc; font-size: 20px; font-weight: bold;")
        as_top.addWidget(as_hdr)
        as_top.addStretch()
        as_view_btn = QPushButton("Refresh Assignments")
        as_view_btn.setFixedHeight(32)
        as_view_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        as_view_btn.setStyleSheet("background-color: #0b84f3; color: #ffffff; border: none; border-radius: 7px; padding: 0px 14px; font-weight: bold; font-size: 12px;")
        as_view_btn.clicked.connect(self.refresh_assignments_from_cloud)
        as_top.addWidget(as_view_btn)
        as_map_btn = QPushButton("Set Local Project Folders")
        as_map_btn.setFixedHeight(32)
        as_map_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        as_map_btn.setStyleSheet(quick_btn_style)
        as_map_btn.clicked.connect(self.open_set_projects_dialog)
        as_top.addWidget(as_map_btn)
        as_lay.addLayout(as_top)

        as_card = QFrame()
        as_card.setObjectName("assignCard")
        as_card.setStyleSheet("QFrame#assignCard { background-color: #171c26; border: 1px solid #262e3d; border-radius: 10px; }")
        as_card_lay = QVBoxLayout(as_card)
        as_card_lay.setContentsMargins(14, 14, 14, 14)
        as_card_lay.setSpacing(10)

        as_scroll = QScrollArea()
        as_scroll.setWidgetResizable(True)
        as_scroll.setFrameShape(QFrame.Shape.NoFrame)
        as_scroll.setStyleSheet("background: transparent; border: none;")
        self.assignments_list_container = QWidget()
        self.assignments_list_container.setStyleSheet("background: transparent;")
        self.assignments_list_layout = QVBoxLayout(self.assignments_list_container)
        self.assignments_list_layout.setContentsMargins(0, 0, 0, 0)
        self.assignments_list_layout.setSpacing(8)
        as_scroll.setWidget(self.assignments_list_container)
        as_card_lay.addWidget(as_scroll, stretch=1)

        as_lay.addWidget(as_card, stretch=1)
        self.page_stack.addWidget(assign_page)

        # ---------- PAGE 5: SETTINGS ----------
        settings_page = QWidget()
        set_lay = QVBoxLayout(settings_page)
        set_lay.setContentsMargins(24, 20, 24, 16)
        set_lay.setSpacing(14)
        set_hdr = QLabel("Settings")
        set_hdr.setStyleSheet("color: #f8fafc; font-size: 20px; font-weight: bold;")
        set_lay.addWidget(set_hdr)
        set_card = QFrame()
        set_card.setStyleSheet("QFrame { background-color: #171c26; border: 1px solid #262e3d; border-radius: 10px; }")
        set_card_lay = QVBoxLayout(set_card)
        set_card_lay.setContentsMargins(18, 18, 18, 18)
        set_card_lay.setSpacing(12)
        self.settings_desc_lbl = QLabel(f"Jarvis VFX Pipeline (Open Source)\nLogged in artist: {uname}\nPipeline directory: {BASE_DIR}")
        self.settings_desc_lbl.setStyleSheet("color: #94a3b8; font-size: 12px; border: none;")
        set_card_lay.addWidget(self.settings_desc_lbl)

        # Standalone Artist Username editor (editable anytime in Standalone mode; locked while in Studio mode)
        user_box = QFrame()
        user_box.setStyleSheet("QFrame { background-color: #12161f; border: 1px solid #262e3d; border-radius: 8px; }")
        ub_lay = QVBoxLayout(user_box)
        ub_lay.setContentsMargins(14, 12, 14, 12)
        ub_lay.setSpacing(6)
        ub_title = QLabel("Artist Username (Standalone Mode)")
        ub_title.setStyleSheet("color: #f8fafc; font-size: 12px; font-weight: 600; border: none;")
        ub_lay.addWidget(ub_title)

        ub_row = QHBoxLayout()
        ub_row.setSpacing(8)
        self.settings_user_input = QLineEdit(uname)
        self.settings_user_input.setPlaceholderText("Enter artist username...")
        self.settings_user_input.setFixedHeight(32)
        self.settings_user_input.setStyleSheet("""
            QLineEdit {
                background-color: #0d111a; color: #f8fafc; border: 1px solid #334155;
                border-radius: 6px; padding: 0px 10px; font-size: 12px;
            }
            QLineEdit:focus { border-color: #0ea5e9; }
            QLineEdit:disabled { background-color: #151a24; color: #64748b; border-color: #232b3a; }
        """)
        self.settings_user_input.returnPressed.connect(self._save_standalone_username)
        ub_row.addWidget(self.settings_user_input, stretch=1)

        self.settings_save_user_btn = QPushButton("Save Username")
        self.settings_save_user_btn.setFixedHeight(32)
        self.settings_save_user_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_save_user_btn.setStyleSheet("""
            QPushButton {
                background-color: #0284c7; color: #ffffff; border: none;
                border-radius: 6px; padding: 0px 14px; font-size: 12px; font-weight: 600;
            }
            QPushButton:hover { background-color: #0369a1; }
            QPushButton:disabled { background-color: #1e293b; color: #64748b; }
        """)
        self.settings_save_user_btn.clicked.connect(self._save_standalone_username)
        ub_row.addWidget(self.settings_save_user_btn)
        ub_lay.addLayout(ub_row)

        self.settings_user_hint = QLabel("Used for file naming, camera/asset exports, and review notes in Standalone mode.")
        self.settings_user_hint.setStyleSheet("color: #64748b; font-size: 11px; border: none;")
        self.settings_user_hint.setWordWrap(True)
        ub_lay.addWidget(self.settings_user_hint)
        set_card_lay.addWidget(user_box)

        self.startup_chk = QCheckBox("Start Jarvis automatically with Windows (runs in System Tray and keeps Relay/Services alive)")
        self.startup_chk.setChecked(self.ui_settings.get("auto_start_windows", True) if os.name == "nt" else False)
        self.startup_chk.setStyleSheet("color: #cbd5e1; font-size: 12px; font-weight: 500;")
        self.startup_chk.toggled.connect(self._toggle_windows_startup)
        set_card_lay.addWidget(self.startup_chk)

        set_btns = QHBoxLayout()
        docs_open_btn = QPushButton("Open Documentation")
        docs_open_btn.setFixedHeight(34)
        docs_open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        docs_open_btn.setStyleSheet(quick_btn_style)
        docs_open_btn.clicked.connect(self.open_documentation)
        set_btns.addWidget(docs_open_btn)
        set_btns.addStretch()
        set_card_lay.addLayout(set_btns)
        set_card_lay.addStretch()

        self.settings_tabs = QTabWidget()
        self.settings_tabs.setStyleSheet("""
            QTabWidget::pane {
                background-color: #171c26;
                border: 1px solid #262e3d;
                border-radius: 10px;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #12161f;
                color: #94a3b8;
                border: 1px solid #262e3d;
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                padding: 7px 16px;
                margin-right: 4px;
                font-size: 12px;
                font-weight: 600;
            }
            QTabBar::tab:hover { color: #f1f5f9; }
            QTabBar::tab:selected {
                background-color: #171c26;
                color: #38bdf8;
                border-color: #262e3d;
            }
        """)
        set_card.setStyleSheet("QFrame { background-color: transparent; border: none; }")
        apps_page.setStyleSheet("background-color: transparent;")
        self.settings_tabs.addTab(set_card, "General")
        self.settings_tabs.addTab(apps_page, "Applications")
        set_lay.addWidget(self.settings_tabs, stretch=1)
        self.page_stack.addWidget(settings_page)

        # ---------- PAGE 6: ADMIN CONTROL (Studio Admin Only) ----------
        admin_page = QWidget()
        adm_lay = QVBoxLayout(admin_page)
        adm_lay.setContentsMargins(24, 20, 24, 16)
        adm_lay.setSpacing(12)

        adm_top = QHBoxLayout()
        adm_hdr = QLabel("Admin Control — Users, Permissions & Project Restrictions")
        adm_hdr.setStyleSheet("color: #f8fafc; font-size: 18px; font-weight: bold;")
        adm_top.addWidget(adm_hdr)
        adm_top.addStretch()

        adm_key_btn = QPushButton("Copy Studio Key")
        adm_key_btn.setFixedHeight(30)
        adm_key_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        adm_key_btn.setStyleSheet("background-color: #0284c7; color: #ffffff; border: none; border-radius: 6px; padding: 0px 12px; font-size: 11px; font-weight: bold;")
        adm_key_btn.clicked.connect(self._admin_copy_studio_key)
        adm_top.addWidget(adm_key_btn)

        adm_ref_btn = QPushButton("Refresh Cloud")
        adm_ref_btn.setFixedHeight(30)
        adm_ref_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        adm_ref_btn.setStyleSheet(quick_btn_style)
        adm_ref_btn.clicked.connect(self._admin_refresh_from_cloud)
        adm_top.addWidget(adm_ref_btn)
        adm_lay.addLayout(adm_top)

        self.admin_tabs = QTabWidget()
        self.admin_tabs.setStyleSheet("""
            QTabWidget::pane { background-color: #171c26; border: 1px solid #262e3d; border-radius: 8px; }
            QTabBar::tab { background-color: #151a24; color: #94a3b8; padding: 8px 16px; border-top-left-radius: 6px; border-top-right-radius: 6px; font-weight: 600; font-size: 12px; }
            QTabBar::tab:selected { background-color: #134e8a; color: #ffffff; }
        """)

        # Sub-tab 1: Users & Permissions
        users_tab = QWidget()
        users_tab.setStyleSheet("background: transparent;")
        ut_hbox = QHBoxLayout(users_tab)
        ut_hbox.setContentsMargins(12, 12, 12, 12)
        ut_hbox.setSpacing(12)

        # Left: Registered Users List
        u_left = QVBoxLayout()
        u_left_hdr = QHBoxLayout()
        u_left_lbl = QLabel("Registered Studio Users")
        u_left_lbl.setStyleSheet("color: #f1f5f9; font-size: 13px; font-weight: bold;")
        u_left_hdr.addWidget(u_left_lbl)
        u_left_hdr.addStretch()
        new_u_btn = QPushButton("+ New User")
        new_u_btn.setFixedHeight(26)
        new_u_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_u_btn.setStyleSheet("background-color: #0b84f3; color: #ffffff; border: none; border-radius: 5px; padding: 0px 10px; font-size: 11px; font-weight: bold;")
        new_u_btn.clicked.connect(self._admin_reset_user_form)
        u_left_hdr.addWidget(new_u_btn)
        u_left.addLayout(u_left_hdr)

        u_scroll = QScrollArea()
        u_scroll.setWidgetResizable(True)
        u_scroll.setFrameShape(QFrame.Shape.NoFrame)
        u_scroll.setStyleSheet("background: transparent; border: none;")
        self.admin_users_container = QWidget()
        self.admin_users_container.setStyleSheet("background: transparent;")
        self.admin_users_layout = QVBoxLayout(self.admin_users_container)
        self.admin_users_layout.setContentsMargins(0, 0, 4, 0)
        self.admin_users_layout.setSpacing(8)
        u_scroll.setWidget(self.admin_users_container)
        u_left.addWidget(u_scroll, stretch=1)
        ut_hbox.addLayout(u_left, stretch=1)

        # Right: Create / Edit User Form
        u_right_scroll = QScrollArea()
        u_right_scroll.setWidgetResizable(True)
        u_right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        u_right_scroll.setStyleSheet("background-color: #12161f; border: 1px solid #262e3d; border-radius: 8px;")
        u_form_widget = QWidget()
        u_form_widget.setStyleSheet("background: transparent;")
        uf_lay = QVBoxLayout(u_form_widget)
        uf_lay.setContentsMargins(14, 12, 14, 12)
        uf_lay.setSpacing(8)

        self.admin_form_title = QLabel("Create New User")
        self.admin_form_title.setStyleSheet("color: #38bdf8; font-size: 13px; font-weight: bold;")
        uf_lay.addWidget(self.admin_form_title)

        self.admin_u_username = QLineEdit()
        self.admin_u_username.setPlaceholderText("Username (unique ID, e.g. rahul_fx)")
        self.admin_u_display = QLineEdit()
        self.admin_u_display.setPlaceholderText("Display Name (e.g. Rahul)")
        self.admin_u_dept = QComboBox()
        self.admin_u_dept.addItems(["FX", "Lighting", "Comp", "Animation", "Roto", "Prep / Paint", "Modelling", "Texturing", "Crowd", "Production", "Supervisor", "Client"])
        self.admin_u_pin = QLineEdit()
        self.admin_u_pin.setEchoMode(QLineEdit.EchoMode.Password)
        self.admin_u_pin.setPlaceholderText("Password / PIN (blank = keep existing)")

        uf_form = QFormLayout()
        uf_form.setSpacing(6)
        uf_form.addRow("Username:", self.admin_u_username)
        uf_form.addRow("Display:", self.admin_u_display)
        uf_form.addRow("Department:", self.admin_u_dept)
        uf_form.addRow("Password:", self.admin_u_pin)
        uf_lay.addLayout(uf_form)

        self.admin_u_is_admin = QCheckBox("Grant Admin Access (Full Master Control)")
        self.admin_u_is_admin.setStyleSheet("color: #c084fc; font-weight: bold; font-size: 11px;")
        uf_lay.addWidget(self.admin_u_is_admin)

        perm_lbl = QLabel("Permissions")
        perm_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold; margin-top: 4px;")
        uf_lay.addWidget(perm_lbl)
        perm_grid = QGridLayout()
        perm_grid.setSpacing(4)
        self.admin_perm_checks = {}
        perm_defs = [
            ("can_sync", "Sync Access"),
            ("see_other_shots", "See Other Shots"),
            ("read_note_history", "Read Note History"),
            ("edit_frame_range", "Edit Frame Range"),
            ("set_due_dates", "Set Due Dates"),
            ("assign_tasks", "Assign Tasks"),
            ("edit_status", "Update Status"),
            ("reply_notes", "Reply / Add Notes"),
        ]
        for pi, (pkey, plabel) in enumerate(perm_defs):
            cb = QCheckBox(plabel)
            cb.setStyleSheet("color: #cbd5e1; font-size: 11px;")
            cb.setChecked(pkey in ("read_note_history", "reply_notes"))
            self.admin_perm_checks[pkey] = cb
            perm_grid.addWidget(cb, pi // 2, pi % 2)
        uf_lay.addLayout(perm_grid)

        fld_hdr = QHBoxLayout()
        fld_lbl = QLabel("Allowed Shot Folders to Sync")
        fld_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: bold;")
        fld_hdr.addWidget(fld_lbl)
        fld_hdr.addStretch()
        f_all_btn = QPushButton("All")
        f_all_btn.setFixedHeight(20)
        f_all_btn.setStyleSheet(quick_btn_style)
        f_all_btn.clicked.connect(lambda: [c.setChecked(True) for c in self.admin_folder_checks.values()])
        fld_hdr.addWidget(f_all_btn)
        f_clr_btn = QPushButton("Clear")
        f_clr_btn.setFixedHeight(20)
        f_clr_btn.setStyleSheet(quick_btn_style)
        f_clr_btn.clicked.connect(lambda: [c.setChecked(False) for c in self.admin_folder_checks.values()])
        fld_hdr.addWidget(f_clr_btn)
        uf_lay.addLayout(fld_hdr)

        fld_grid = QGridLayout()
        fld_grid.setSpacing(4)
        self.admin_folder_checks = {}
        folder_list = ["Houdini", "nuke", "blender", "cam", "alembic", "usd", "fbx", "plate", "plate_mov", "texture", "roto", "ref", "mic"]
        for fi, fname in enumerate(folder_list):
            cb = QCheckBox(fname)
            cb.setStyleSheet("color: #cbd5e1; font-size: 11px;")
            self.admin_folder_checks[fname] = cb
            fld_grid.addWidget(cb, fi // 3, fi % 3)
        uf_lay.addLayout(fld_grid)

        save_u_row = QHBoxLayout()
        save_u_btn = QPushButton("Save User")
        save_u_btn.setFixedHeight(32)
        save_u_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_u_btn.setStyleSheet("background-color: #16a34a; color: #ffffff; border: none; border-radius: 6px; padding: 0px 16px; font-weight: bold; font-size: 12px;")
        save_u_btn.clicked.connect(self._admin_save_user)
        save_u_row.addWidget(save_u_btn)
        reset_u_btn = QPushButton("Clear Form")
        reset_u_btn.setFixedHeight(32)
        reset_u_btn.setStyleSheet(quick_btn_style)
        reset_u_btn.clicked.connect(self._admin_reset_user_form)
        save_u_row.addWidget(reset_u_btn)
        uf_lay.addLayout(save_u_row)
        uf_lay.addStretch()

        u_right_scroll.setWidget(u_form_widget)
        ut_hbox.addWidget(u_right_scroll, stretch=1)
        self.admin_tabs.addTab(users_tab, "Users && Permissions")

        # Sub-tab 2: Project Access & Restrictions
        proj_tab = QWidget()
        proj_tab.setStyleSheet("background: transparent;")
        pt_vbox = QVBoxLayout(proj_tab)
        pt_vbox.setContentsMargins(14, 12, 14, 12)
        pt_vbox.setSpacing(10)

        pt_hdr = QHBoxLayout()
        pt_desc = QLabel("Restrict which Studio users can access each project (uncheck all = open to all Studio users).")
        pt_desc.setStyleSheet("color: #94a3b8; font-size: 12px;")
        pt_hdr.addWidget(pt_desc, stretch=1)
        save_pr_btn = QPushButton("Save Project Restrictions")
        save_pr_btn.setFixedHeight(32)
        save_pr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_pr_btn.setStyleSheet("background-color: #16a34a; color: #ffffff; border: none; border-radius: 6px; padding: 0px 14px; font-weight: bold; font-size: 12px;")
        save_pr_btn.clicked.connect(self._admin_save_project_restrictions)
        pt_hdr.addWidget(save_pr_btn)
        pt_vbox.addLayout(pt_hdr)

        pr_scroll = QScrollArea()
        pr_scroll.setWidgetResizable(True)
        pr_scroll.setFrameShape(QFrame.Shape.NoFrame)
        pr_scroll.setStyleSheet("background: transparent; border: none;")
        self.admin_proj_restrict_container = QWidget()
        self.admin_proj_restrict_container.setStyleSheet("background: transparent;")
        self.admin_proj_restrict_layout = QVBoxLayout(self.admin_proj_restrict_container)
        self.admin_proj_restrict_layout.setContentsMargins(0, 0, 0, 0)
        self.admin_proj_restrict_layout.setSpacing(10)
        pr_scroll.setWidget(self.admin_proj_restrict_container)
        pt_vbox.addWidget(pr_scroll, stretch=1)
        self.admin_tabs.addTab(proj_tab, "Project Restrictions")

        adm_lay.addWidget(self.admin_tabs, stretch=1)
        self.page_stack.addWidget(admin_page)

        # ================= BOTTOM STATUS BAR =================
        status_bar = QFrame()
        status_bar.setFixedHeight(38)
        status_bar.setStyleSheet("""
            QFrame {
                background-color: #12161f;
                border-top: 1px solid #1e2636;
            }
        """)
        sb_h = QHBoxLayout(status_bar)
        sb_h.setContentsMargins(24, 0, 24, 0)
        sb_h.setSpacing(12)

        self.relay_dot = QLabel()
        self.relay_dot.setFixedSize(10, 10)
        self.relay_dot.setStyleSheet("background-color: #64748b; border-radius: 5px; border: none;")
        sb_h.addWidget(self.relay_dot)

        self.relay_btn = QPushButton("Relay: Not Configured")
        self.relay_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.relay_btn.setStyleSheet("background: transparent; border: none; color: #cbd5e1; font-size: 12px; font-weight: 500; padding: 0px;")
        self.relay_btn.clicked.connect(self.manage_relay_tunnel)
        sb_h.addWidget(self.relay_btn)

        self.status_label = QLabel("Ready")
        self.status_label.setStyleSheet("color: #64748b; font-size: 11px; border: none; margin-left: 8px;")
        sb_h.addWidget(self.status_label, stretch=1)

        self.open_explorer_btn = QPushButton(" Open in Explorer")
        self.open_explorer_btn.setIcon(draw_ui_icon("projects", "#38bdf8", 14))
        self.open_explorer_btn.setIconSize(QSize(14, 14))
        self.open_explorer_btn.setFixedHeight(26)
        self.open_explorer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_explorer_btn.setStyleSheet("""
            QPushButton {
                background-color: #1f2633;
                color: #e2e8f0;
                border: 1px solid #2e384b;
                border-radius: 5px;
                padding: 0px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #293244; border-color: #38bdf8; color: #ffffff; }
            QPushButton:disabled { background-color: #151a24; color: #475569; border-color: #1e2636; }
        """)
        self.open_explorer_btn.clicked.connect(self.open_context_in_explorer)
        self.open_explorer_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.open_explorer_btn.customContextMenuRequested.connect(self._show_explorer_context_menu)
        sb_h.addWidget(self.open_explorer_btn)

        right_vbox.addWidget(status_bar)
        root_layout.addWidget(right_col, stretch=1)

        self._update_open_explorer_btn()
        self.refresh_buttons()

    def update_view_mode_button(self):
        if self.app_view_mode == "grid":
            self.view_mode_btn.setText("☰ List")
            self.view_mode_btn.setToolTip("Switch Applications to List View")
        else:
            self.view_mode_btn.setText("⊞ Grid")
            self.view_mode_btn.setToolTip("Switch Applications to Icon Grid View")

    def toggle_app_view_mode(self):
        self.app_view_mode = "grid" if self.app_view_mode == "list" else "list"
        self.save_ui_settings()
        self.app_list_widget.set_view_mode(self.app_view_mode)
        self.update_view_mode_button()
        self.refresh_buttons()

    def refresh_buttons(self):
        # 1. Refresh Home dashboard unified 5-column tile grid (DCC apps + Pipeline tools)
        if hasattr(self, "home_apps_grid"):
            while self.home_apps_grid.count():
                item = self.home_apps_grid.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()

            tiles = []
            for app in self.apps_data:
                tiles.append(self._make_app_tile(
                    app.get("name", "App"),
                    build_app_icon(app, size=36),
                    lambda _=False, a=app: self.launch_app(a),
                    tooltip=f"{app.get('name', 'App')}\nClick to launch • Right-click to edit",
                    app_data=app,
                ))

            pipeline_tools = []
            if bool((self.studio_cfg or {}).get("configured")):
                pipeline_tools.append(
                    ("Sync Manager", "sync", "#0ea5e9", self.launch_sync_manager, "Launch Jarvis Sync Manager")
                )
            pipeline_tools.extend([
                ("Shot Tracking", "tracker", "#22c55e", self.launch_shot_tracker, "Launch Shot Tracking"),
                ("Cache Manager", "cache", "#f59e0b", self.launch_cache_manager, "Launch Cache Manager"),
                ("PipeReview", "review", "#ec4899", self.launch_web_review, "Launch PipeReview"),
                ("Render Manager", "render", "#6366f1", self.open_render_manager, "Launch Render Manager"),
                ("Docs", "docs", "#38bdf8", self.open_documentation, "Open Jarvis VFX Pipeline Documentation"),
            ])
            for title, ikind, col, cb, tip in pipeline_tools:
                tiles.append(self._make_app_tile(title, draw_ui_icon(ikind, col, 32), cb, tooltip=tip))

            cols = 5
            for idx, tile in enumerate(tiles):
                self.home_apps_grid.addWidget(tile, idx // cols, idx % cols)
            for c in range(cols):
                self.home_apps_grid.setColumnStretch(c, 1)

        # 2. Refresh Applications Manager drag-and-drop list/grid
        self.app_list_widget.clear()
        for app in self.apps_data:
            item = QListWidgetItem(self.app_list_widget)
            item.setData(Qt.ItemDataRole.UserRole, app)
            if self.app_view_mode == "grid":
                item.setSizeHint(QSize(74, 74))
                item.setToolTip(app.get("name", ""))
            else:
                item.setSizeHint(QSize(0, 52))
            custom_widget = DraggableAppWidget(app, self, view_mode=self.app_view_mode)
            self.app_list_widget.addItem(item)
            self.app_list_widget.setItemWidget(item, custom_widget)

    def save_app_order(self):
        new_order = []
        for i in range(self.app_list_widget.count()):
            item = self.app_list_widget.item(i)
            app_data = item.data(Qt.ItemDataRole.UserRole)
            if not app_data:
                widget = self.app_list_widget.itemWidget(item)
                if widget:
                    app_data = widget.app_data
            if app_data:
                new_order.append(app_data)

        if len(new_order) == len(self.apps_data):
            self.apps_data = new_order
            self.save_json(DATA_FILE, self.apps_data)
            self.status_label.setText("App layout saved.")
            self.status_label.setStyleSheet("color: #0ea5e9;")
            QTimer.singleShot(0, self.refresh_buttons)

    def edit_specific_app(self, app_data):
        dialog = AddAppDialog(parent=self, app_data=app_data)
        if dialog.exec():
            updated = dialog.get_data()
            if updated["name"] and updated["path"]:
                app_data["name"] = updated["name"]
                app_data["path"] = updated["path"]
                app_data["icon"] = updated["icon"]
                self.save_json(DATA_FILE, self.apps_data)
                self.refresh_buttons()
                self.status_label.setText(f"Updated path for {app_data['name']}")
                self.status_label.setStyleSheet("color: #4CAF50;")
            else:
                QMessageBox.warning(self, "Invalid Data", "Name and File Path cannot be empty!")

    def manage_all_apps(self):
        dialog = ManageAppsDialog(self.apps_data, self)
        dialog.exec()
        self.save_json(DATA_FILE, self.apps_data)
        self.refresh_buttons()

    def add_new_app(self):
        dialog = AddAppDialog(self)
        if dialog.exec():
            new_app = dialog.get_data()
            if new_app["name"] and new_app["path"]:
                self.apps_data.append(new_app)
                self.save_json(DATA_FILE, self.apps_data)
                self.refresh_buttons()
                self.status_label.setText(f"Added {new_app['name']}")
                self.status_label.setStyleSheet("color: #4CAF50;")
            else:
                QMessageBox.warning(self, "Invalid Data", "Name and File Path are required!")

    def _init_tray_icon(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        ico = QIcon()
        for cand in (
            os.path.join(BASE_DIR, "icon", "jarvis_pipe.ico"),
            os.path.join(BASE_DIR, "icon", "jarvis_logo.png"),
        ):
            if os.path.isfile(cand):
                ico = QIcon(cand)
                break
        self.tray_icon = QSystemTrayIcon(ico, self)
        self.tray_icon.setToolTip("Jarvis VFX Pipeline — Running in Background")
        menu = QMenu()
        act_show = menu.addAction("Show Jarvis Launcher")
        act_show.triggered.connect(self.show_from_tray)
        menu.addSeparator()
        act_sync = menu.addAction("Open Sync Manager")
        act_sync.triggered.connect(self.launch_sync_manager)
        act_trk = menu.addAction("Open Shot Tracking")
        act_trk.triggered.connect(self.launch_shot_tracker)
        act_rnd = menu.addAction("Open Render Manager")
        act_rnd.triggered.connect(self.open_render_manager)
        menu.addSeparator()
        self.tray_startup_act = menu.addAction("Start with Windows")
        self.tray_startup_act.setCheckable(True)
        self.tray_startup_act.setChecked(self.ui_settings.get("auto_start_windows", True) if os.name == "nt" else False)
        self.tray_startup_act.toggled.connect(self._toggle_windows_startup)
        menu.addSeparator()
        act_quit = menu.addAction("Quit Jarvis & Stop Services")
        act_quit.triggered.connect(self.quit_from_tray)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._tray_activated)
        self.tray_icon.show()

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.DoubleClick, QSystemTrayIcon.ActivationReason.Trigger):
            self.show_from_tray()

    def show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_from_tray(self):
        self._force_quit = True
        srv = getattr(self, "_single_instance_server", None)
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass
        self.terminate_all_subprocesses()
        if self.tray_icon is not None:
            self.tray_icon.hide()
        QApplication.quit()

    def _toggle_windows_startup(self, checked):
        checked = bool(checked)
        self.ui_settings["auto_start_windows"] = checked
        self.save_ui_settings()
        _set_windows_startup(checked)
        if hasattr(self, "startup_chk") and self.startup_chk.isChecked() != checked:
            self.startup_chk.blockSignals(True)
            self.startup_chk.setChecked(checked)
            self.startup_chk.blockSignals(False)
        if hasattr(self, "tray_startup_act") and self.tray_startup_act.isChecked() != checked:
            self.tray_startup_act.blockSignals(True)
            self.tray_startup_act.setChecked(checked)
            self.tray_startup_act.blockSignals(False)

    def _resolve_service_project_path(self):
        if hasattr(self, "proj_combo"):
            p = (self.proj_combo.currentData() or "").strip()
            if p and os.path.isdir(p):
                return p
            for i in range(1, self.proj_combo.count()):
                cand = (self.proj_combo.itemData(i) or "").strip()
                if cand and os.path.isdir(cand):
                    return cand
        return ""

    def _ensure_service_running(self, attr, script_name, proj_path):
        if not proj_path or not os.path.isdir(proj_path):
            return False
        script = os.path.join(BASE_DIR, script_name)
        if not os.path.isfile(script):
            return False
        proc = getattr(self, attr, None)
        if proc is not None and proc.poll() is None and self._service_proj_paths.get(attr) == proj_path:
            return True
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                pass
        kwargs = {"env": self.build_tool_env()}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000
        setattr(self, attr, subprocess.Popen(self._tool_cmd(script, proj_path), **kwargs))
        self._service_proj_paths[attr] = proj_path
        return True

    def start_background_services(self):
        if not (self.studio_cfg or {}).get("configured"):
            return
        proj_path = self._resolve_service_project_path()
        if not proj_path:
            return
        self._ensure_service_running("sync_server_process", "sync_manager.py", proj_path)
        self._ensure_service_running("tracker_server_process", "shot_tracker.py", proj_path)
        self._ensure_service_running("render_server_process", "render_manager.py", proj_path)

    def _on_studio_session_started(self):
        if not (self.studio_cfg or {}).get("configured"):
            return
        if self.is_studio_admin:
            self.start_relay_tunnel_background(silent=True)
        self.check_relay_health_async()
        self.start_background_services()

    def launch_sync_manager(self):
        proj_path = self.proj_combo.currentData()
        if not proj_path or not os.path.exists(proj_path):
            QMessageBox.warning(self, "No Project", "Please select a valid active project.")
            return

        if not self._ensure_service_running("sync_server_process", "sync_manager.py", proj_path):
            QMessageBox.critical(self, "Missing File", "Could not find sync_manager.py in the launcher folder.")
            return

        webbrowser.open("http://localhost:8083")
        self.status_label.setText("Opened Sync Manager in Browser!")
        self.status_label.setStyleSheet("color: #0ea5e9;")

    def launch_shot_tracker(self):
        proj_path = self.proj_combo.currentData()
        if not proj_path or not os.path.exists(proj_path):
            QMessageBox.warning(self, "No Project", "Please select a valid active project.")
            return

        if not self._ensure_service_running("tracker_server_process", "shot_tracker.py", proj_path):
            QMessageBox.critical(self, "Missing File", "Could not find shot_tracker.py in the launcher folder.")
            return

        webbrowser.open("http://localhost:8082")
        self.status_label.setText("Opened Shot Tracker in Browser!")
        self.status_label.setStyleSheet("color: #67C23A;")

    @staticmethod
    def _find_free_port(preferred_port):
        import socket
        for offset in range(50):
            cand = preferred_port + offset
            # Skip if anything is already accepting connections on this port
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as chk:
                    chk.settimeout(0.1)
                    if chk.connect_ex(("127.0.0.1", cand)) == 0:
                        continue
            except OSError:
                pass
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    s.bind(("127.0.0.1", cand))
                    return cand
            except OSError:
                continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _launch_local_web_tool(self, proc_attr, script_name, proj_path, preferred_port, display_name, status_color):
        import socket
        import tempfile
        import time

        server_script = os.path.join(BASE_DIR, script_name)
        if not os.path.exists(server_script):
            QMessageBox.critical(self, "Missing File", f"Could not find {script_name} in the launcher folder.")
            return

        prev_proc = getattr(self, proc_attr, None)
        if prev_proc is not None and prev_proc.poll() is None:
            try:
                prev_proc.terminate()
                prev_proc.wait(timeout=3)
            except Exception:
                pass

        port = self._find_free_port(preferred_port)
        self.status_label.setText(f"Starting {display_name}...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()

        log_path = os.path.join(tempfile.gettempdir(), f"jarvis_{os.path.splitext(script_name)[0]}.log")
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")

        kwargs = {
            "env": self.build_tool_env(),
            "stdout": log_fh,
            "stderr": log_fh,
        }
        if os.name == 'nt':
            kwargs['creationflags'] = 0x08000000

        proc = subprocess.Popen(self._tool_cmd(server_script, proj_path, str(port)), **kwargs)
        setattr(self, proc_attr, proc)
        try:
            log_fh.close()
        except Exception:
            pass

        # Wait for the local HTTP server to start listening before opening the browser
        ready = False
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    ready = True
                    break
            except OSError:
                QApplication.processEvents()
                time.sleep(0.15)

        if not ready:
            err_tail = ""
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
                    err_tail = lf.read().strip()[-800:]
            except Exception:
                pass
            self.status_label.setText(f"Failed to start {display_name}")
            self.status_label.setStyleSheet("color: #f87171;")
            QMessageBox.warning(
                self,
                f"{display_name} Error",
                f"{display_name} could not start on port {port}.\n\n{err_tail or 'Process did not respond in time.'}",
            )
            return

        webbrowser.open(f"http://127.0.0.1:{port}")
        self.status_label.setText(f"Opened {display_name} in Browser!")
        self.status_label.setStyleSheet(f"color: {status_color};")

    def launch_web_review(self):
        proj_path = self.proj_combo.currentData()
        if not proj_path or not os.path.exists(proj_path):
            QMessageBox.warning(self, "No Project", "Please select a valid active project to review.")
            return
        review_script = os.path.join(BASE_DIR, "pipe_review_qt.py")
        if not os.path.isfile(review_script):
            self._launch_local_web_tool(
                "web_server_process", "web_viewer.py", proj_path, 8080, "PipeReview", "#67C23A"
            )
            return
        if self.web_server_process is not None and self.web_server_process.poll() is None:
            try:
                self.web_server_process.terminate()
                self.web_server_process.wait(timeout=2)
            except Exception:
                pass
        env = self.build_tool_env()
        try:
            kwargs = {"env": env}
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000
            self.web_server_process = subprocess.Popen(
                self._tool_cmd(review_script, proj_path), **kwargs
            )
            self._service_proj_paths["web_server_process"] = proj_path
            self.status_label.setText("Launched PipeReview (Native Qt)!")
            self.status_label.setStyleSheet("color: #67C23A;")
        except Exception as e:
            QMessageBox.critical(self, "PipeReview Error", f"Could not launch PipeReview:\n{e}")

    def launch_cache_manager(self):
        proj_path = self.proj_combo.currentData()
        if not proj_path or not os.path.exists(proj_path):
            QMessageBox.warning(self, "No Project", "Please select a valid active project to manage caches.")
            return
        self._launch_local_web_tool(
            "cache_server_process", "cache_manager.py", proj_path, 8081, "Cache Manager", "#67C23A"
        )

    def open_render_manager(self):
        proj_path = self.proj_combo.currentData()
        if not proj_path or not os.path.exists(proj_path):
            QMessageBox.warning(self, "No Project", "Please select a valid active project to manage renders.")
            return

        if not self._ensure_service_running("render_server_process", "render_manager.py", proj_path):
            QMessageBox.critical(self, "Missing File", "Could not find render_manager.py in the launcher folder.")
            return

        webbrowser.open("http://localhost:8084")
        self.status_label.setText("Opened Render Manager in Browser!")
        self.status_label.setStyleSheet("color: #e11d48;")

    def _save_standalone_username(self):
        if (self.studio_cfg or {}).get("configured"):
            QMessageBox.information(
                self, "Studio Session Active",
                "Username is managed by your Studio login. Logout of the Studio first to edit your Standalone username."
            )
            return
        new_name = (self.settings_user_input.text() if hasattr(self, "settings_user_input") else "").strip()
        if not new_name:
            QMessageBox.warning(self, "Invalid Username", "Username cannot be empty.")
            return
        if any(ch in new_name for ch in r'\/:*?"<>|'):
            QMessageBox.warning(self, "Invalid Username", 'Username cannot contain path characters: \\ / : * ? " < > |')
            return

        self.locked_username = new_name
        os.environ["VFX_USER"] = new_name

        # Persist in projects_data.json
        pdata = [x for x in (self.projects_data or []) if not (isinstance(x, dict) and x.get("_type") == "user_config")]
        pdata.insert(0, {"_type": "user_config", "username": new_name})
        self.projects_data = pdata
        self.save_json(PROJECTS_FILE, self.projects_data)

        # Persist in studio_config.json (standalone mode)
        cfg = dict(self.studio_cfg or {})
        if not cfg.get("configured"):
            cfg["configured"] = False
            cfg["mode"] = "standalone"
            cfg["username"] = new_name
            cfg["session_valid"] = True
            self.studio_cfg = cfg
            studio_config.save_studio_config(cfg)

        self.update_studio_banner()
        self.status_label.setText(f"Updated standalone username to '{new_name}'.")
        self.status_label.setStyleSheet("color: #4CAF50;")

    def update_studio_banner(self):
        cfg = self.studio_cfg or {}
        uname = self.locked_username or "Artist"
        if hasattr(self, "welcome_title_lbl"):
            self.welcome_title_lbl.setText(f"Welcome, {uname}")
        if hasattr(self, "sidebar_avatar_lbl"):
            self.sidebar_avatar_lbl.setText(uname[:1].upper())
        if hasattr(self, "user_input"):
            self.user_input.setText(uname)
        if hasattr(self, "settings_desc_lbl"):
            self.settings_desc_lbl.setText(f"Jarvis VFX Pipeline (Open Source)\nLogged in artist: {uname}\nPipeline directory: {BASE_DIR}")
        if hasattr(self, "settings_user_input") and hasattr(self, "settings_save_user_btn"):
            is_st = bool(cfg.get("configured"))
            self.settings_user_input.setText(uname)
            self.settings_user_input.setEnabled(not is_st)
            self.settings_save_user_btn.setEnabled(not is_st)
            if hasattr(self, "settings_user_hint"):
                if is_st:
                    self.settings_user_hint.setText("Username is managed by your Studio login. Logout to change your Standalone username.")
                    self.settings_user_hint.setStyleSheet("color: #f59e0b; font-size: 11px; border: none;")
                else:
                    self.settings_user_hint.setText("Used for file naming, camera/asset exports, and review notes in Standalone mode.")
                    self.settings_user_hint.setStyleSheet("color: #64748b; font-size: 11px; border: none;")

        if cfg.get("configured"):
            sname = cfg.get("studio_name") or "Studio"
            sid = cfg.get("studio_id") or "—"
            role_tag = "Admin" if self.is_studio_admin else "Artist"
            mode_tag = " • Local LAN" if studio_config.is_local_studio(cfg) else ""
            self.studio_name_lbl.setText(f"{sname}  [{role_tag}{mode_tag}]")
            self.studio_id_lbl.setText(f"Studio ID: {sid}")
            if hasattr(self, "sidebar_user_lbl"):
                self.sidebar_user_lbl.setText(f"{uname} ({role_tag})")
            if hasattr(self, "sidebar_studio_lbl"):
                self.sidebar_studio_lbl.setText(f"Local Studio: {sid}" if mode_tag else f"Studio: {sid}")
            self.edit_studio_btn.setVisible(bool(self.is_studio_admin))
            if hasattr(self, "home_studio_badge"):
                self.home_studio_badge.setText(f" {sname} (LAN)" if mode_tag else f" {sname}")
                self.home_studio_badge.setVisible(True)
            if hasattr(self, "relay_dot"):
                self.relay_dot.setVisible(True)
            self.relay_btn.setVisible(True)
            self.logout_studio_btn.setVisible(True)
            self.connect_studio_btn.setVisible(False)
            self._record_recent_studio(cfg)
        else:
            self.studio_name_lbl.setText("Standalone Mode (Local)")
            self.studio_id_lbl.setText("Studio ID: —")
            if hasattr(self, "sidebar_user_lbl"):
                self.sidebar_user_lbl.setText(uname)
            if hasattr(self, "sidebar_studio_lbl"):
                self.sidebar_studio_lbl.setText("Standalone Mode")
            self.edit_studio_btn.setVisible(False)
            if hasattr(self, "home_studio_badge"):
                self.home_studio_badge.setVisible(False)
            if hasattr(self, "relay_dot"):
                self.relay_dot.setVisible(False)
            self.relay_btn.setVisible(False)
            self.logout_studio_btn.setVisible(False)
            self.connect_studio_btn.setVisible(True)
            self.connect_studio_btn.setText(" Login")
        can_manage_projects = (not cfg.get("configured")) or bool(self.is_studio_admin)
        is_studio_artist = bool(cfg.get("configured")) and (not bool(self.is_studio_admin))
        self.new_proj_btn.setVisible(can_manage_projects)
        self.mod_proj_btn.setVisible(can_manage_projects)
        self.set_projects_btn.setVisible(is_studio_artist)
        show_admin_tab = bool(cfg.get("configured")) and bool(self.is_studio_admin)
        # Assignments tab: hidden for Solo/Standalone AND hidden for Admin, Supervisor, Client, Production
        user_role_str = str(cfg.get("role") or "").strip().lower()
        remote_users = (self.studio_remote_cache or {}).get("users") or {}
        if isinstance(remote_users, dict) and uname:
            u_rec = next((v for k, v in remote_users.items() if str(k).lower() == uname.lower() and isinstance(v, dict)), None)
            if u_rec:
                user_role_str = " ".join([
                    user_role_str,
                    str(u_rec.get("role") or ""),
                    str(u_rec.get("designation") or ""),
                ]).lower()
        is_excluded_role = (
            bool(self.is_studio_admin)
            or any(tok in user_role_str for tok in ("admin", "supervisor", "supe", "client", "production", "prod"))
        )
        show_assignments_tab = bool(cfg.get("configured")) and (not is_excluded_role)
        if hasattr(self, "_nav_buttons") and len(self._nav_buttons) > 3:
            self._nav_buttons[3].setVisible(show_assignments_tab)
            if not show_assignments_tab and self.page_stack.currentIndex() == 3:
                self._switch_nav_page(0)
        if hasattr(self, "_nav_buttons") and len(self._nav_buttons) > 5:
            self._nav_buttons[5].setVisible(show_admin_tab)
            if not show_admin_tab and self.page_stack.currentIndex() == 5:
                self._switch_nav_page(0)
        self._apply_relay_badge()
        self.refresh_recent_studios_panel()
        if hasattr(self, "home_apps_grid") and hasattr(self, "app_list_widget"):
            self.refresh_buttons()
        self.refresh_projects_panel()
        self.refresh_assignments_panel()
        if show_admin_tab and hasattr(self, "admin_users_layout"):
            self.refresh_admin_panel()

    def _apply_relay_badge(self):
        rurl = (self.studio_cfg.get("relay_url") or "").strip()
        st = self._relay_status if rurl else "unconfigured"
        if st == "connected":
            if hasattr(self, "relay_dot"):
                self.relay_dot.setStyleSheet("background-color: #22c55e; border-radius: 5px; border: none;")
            self.relay_btn.setText("Relay: Online")
            self.relay_btn.setStyleSheet("QPushButton { background: transparent; border: none; color: #cbd5e1; font-size: 12px; font-weight: 500; padding: 0px; } QPushButton:hover { color: #ffffff; }")
            self.relay_btn.setToolTip(f"Relay Connected: {rurl}\nClick to view or change Relay URL.")
        elif st == "disconnected":
            if hasattr(self, "relay_dot"):
                self.relay_dot.setStyleSheet("background-color: #ef4444; border-radius: 5px; border: none;")
            self.relay_btn.setText("Relay: Offline")
            self.relay_btn.setStyleSheet("QPushButton { background: transparent; border: none; color: #fca5a5; font-size: 12px; font-weight: 500; padding: 0px; } QPushButton:hover { color: #ffffff; }")
            self.relay_btn.setToolTip(f"Relay Disconnected / Unreachable: {rurl}\nClick to update Relay URL.")
        else:
            if hasattr(self, "relay_dot"):
                self.relay_dot.setStyleSheet("background-color: #64748b; border-radius: 5px; border: none;")
            self.relay_btn.setText("Relay: Not Configured")
            self.relay_btn.setStyleSheet("QPushButton { background: transparent; border: none; color: #94a3b8; font-size: 12px; font-weight: 500; padding: 0px; } QPushButton:hover { color: #ffffff; }")
            self.relay_btn.setToolTip("Relay Not Configured\nClick to add Relay URL manually.")

    def check_relay_health_async(self):
        rurl = (self.studio_cfg.get("relay_url") or "").strip().rstrip("/")
        if not rurl:
            self._relay_status = "unconfigured"
            self._apply_relay_badge()
            return
        if self._relay_check_busy:
            return
        self._relay_check_busy = True
        sid = (self.studio_cfg.get("studio_id") or "default").strip().lower()

        def _probe():
            import urllib.request
            try:
                req = urllib.request.Request(f"{rurl}/relay/admins?studio_id={sid}", method="GET")
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    self._pending_relay_status = "connected" if resp.status == 200 else "disconnected"
            except Exception:
                self._pending_relay_status = "disconnected"
            finally:
                self._relay_check_busy = False

        threading.Thread(target=_probe, daemon=True).start()

    def _drain_relay_health_status(self):
        st = getattr(self, "_pending_relay_status", None)
        if st is not None:
            self._pending_relay_status = None
            if st != self._relay_status:
                self._relay_status = st
            self._apply_relay_badge()

    def _save_local_relay_url(self, new_url):
        new_url = (new_url or "").strip().rstrip("/")
        self.studio_cfg["relay_url"] = new_url
        studio_config.save_studio_config(self.studio_cfg)
        self._relay_status = "unconfigured" if not new_url else self._relay_status
        self._apply_relay_badge()
        self.check_relay_health_async()
        self.status_label.setText(f"Relay URL saved locally: {new_url or '(cleared)'}")
        self.status_label.setStyleSheet("color: #4CAF50;")

    def _push_relay_url_to_studio(self, new_url, update_ui=True):
        new_url = (new_url or "").strip().rstrip("/")
        if not new_url:
            if update_ui:
                self._save_local_relay_url("")
            return
        try:
            wurl = self.studio_cfg.get("webapp_url")
            fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link")
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            remote["relay_url"] = new_url
            studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
            self.studio_cfg["relay_url"] = new_url
            studio_config.save_studio_config(self.studio_cfg)
            if update_ui:
                self.check_relay_health_async()
                self.status_label.setText(f"Relay URL synced to Studio: {new_url}")
                self.status_label.setStyleSheet("color: #4CAF50;")
        except Exception as e:
            print(f"Could not push relay_url to Studio: {e}")

    def start_relay_tunnel_background(self, silent=True, on_url=None, on_error=None):
        """Starts jarvis_relay.py (port 8085) + cloudflared tunnel and syncs URL to Google Drive."""
        if not (self.is_studio_admin and self.studio_cfg.get("configured")):
            return False
        import shutil
        relay_script = os.path.join(BASE_DIR, "jarvis_relay.py")
        bundled_cf = os.path.join(BASE_DIR, "cloudflared", "cloudflared.exe")
        root_cf = os.path.join(BASE_DIR, "cloudflared.exe")
        if os.path.isfile(bundled_cf):
            cf_bin = bundled_cf
        elif os.path.isfile(root_cf):
            cf_bin = root_cf
        else:
            cf_bin = shutil.which("cloudflared") or (
                r"C:\Program Files (x86)\cloudflared\cloudflared.exe"
                if os.path.isfile(r"C:\Program Files (x86)\cloudflared\cloudflared.exe")
                else r"C:\Program Files\cloudflared\cloudflared.exe"
            )
        if not os.path.isfile(relay_script):
            if not silent and on_error:
                on_error(f"Place jarvis_relay.py in:\n{BASE_DIR}")
            return False
        if not cf_bin or not os.path.isfile(cf_bin):
            if not silent and on_error:
                on_error("cloudflared not found. Install via: winget install --id Cloudflare.cloudflared")
            return False

        if self.relay_process and self.relay_process.poll() is None:
            self.relay_process.terminate()
        if self.cloudflared_process and self.cloudflared_process.poll() is None:
            self.cloudflared_process.terminate()

        env = os.environ.copy()
        env["PORT"] = "8085"
        kwargs = {"env": env}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000

        self.relay_process = subprocess.Popen(self._tool_cmd(relay_script), **kwargs)
        self.cloudflared_process = subprocess.Popen(
            [cf_bin, "tunnel", "--url", "http://127.0.0.1:8085"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=(0x08000000 if os.name == "nt" else 0),
        )

        watch_state = {"url": "", "synced": False, "error": "", "done": False, "last_line": ""}
        if hasattr(self, "_auto_cf_timer") and self._auto_cf_timer.isActive():
            self._auto_cf_timer.stop()
        self._auto_cf_timer = QTimer(self)

        def _poll_cf():
            if watch_state["url"] and not watch_state["synced"]:
                watch_state["synced"] = True
                found = watch_state["url"]
                self._auto_cf_timer.stop()
                self.studio_cfg["relay_url"] = found
                studio_config.save_studio_config(self.studio_cfg)
                self._relay_status = "connected"
                self._apply_relay_badge()
                self.status_label.setText(f"Relay Tunnel live: {found}")
                self.status_label.setStyleSheet("color: #4CAF50;")
                threading.Thread(
                    target=self._push_relay_url_to_studio, args=(found, False), daemon=True
                ).start()
                if on_url:
                    on_url(found)
                return
            if watch_state["done"]:
                self._auto_cf_timer.stop()
                err = watch_state["error"] or watch_state["last_line"] or "cloudflared exited unexpectedly."
                if on_error:
                    on_error(err)

        self._auto_cf_timer.timeout.connect(_poll_cf)
        self._auto_cf_timer.start(250)

        def _watch_cf():
            pat = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
            try:
                for line in self.cloudflared_process.stdout:
                    s = (line or "").strip()
                    if s:
                        watch_state["last_line"] = s
                    m = pat.search(s)
                    if m and not watch_state["url"]:
                        watch_state["url"] = m.group(0)
            except Exception as exc:
                watch_state["error"] = str(exc)
            finally:
                watch_state["done"] = True

        threading.Thread(target=_watch_cf, daemon=True).start()
        return True

    def manage_relay_tunnel(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Jarvis Studio — Relay Connection Setup")
        dlg.setMinimumWidth(480)
        lay = QVBoxLayout(dlg)
        form = QFormLayout()

        url_edit = QLineEdit(self.studio_cfg.get("relay_url") or "")
        url_edit.setPlaceholderText("https://....trycloudflare.com or https://relay.yourdomain.com")
        form.addRow("Active Relay URL:", url_edit)
        lay.addLayout(form)

        if self.is_studio_admin and self.studio_cfg.get("configured"):
            info_text = (
                "Saving the Relay URL updates Google Drive so all Artists connect automatically.\n"
                "If jarvis_relay.py and cloudflared are installed on this PC, you can also auto-start a free Cloudflare Tunnel below."
            )
        else:
            info_text = (
                "Paste the Relay Website URL (e.g. https://....trycloudflare.com) shared by your Admin to connect immediately.\n"
                "Leave blank if not using a relay."
            )
        info_lbl = QLabel(info_text)
        info_lbl.setWordWrap(True)
        info_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        lay.addWidget(info_lbl)

        btn_row = QHBoxLayout()
        auto_btn = QPushButton("🚀 Auto-Start Cloudflare Tunnel")
        auto_btn.setStyleSheet("background-color: #0f766e; color: white; font-weight: bold; padding: 6px 12px; border-radius: 4px;")
        auto_btn.setVisible(bool(self.is_studio_admin and self.studio_cfg.get("configured")))

        def _start_tunnel():
            auto_btn.setEnabled(False)
            auto_btn.setText("Starting...")
            info_lbl.setText("Starting jarvis_relay.py and Cloudflare Tunnel...")
            info_lbl.setStyleSheet("color: #fbbf24; font-size: 11px;")
            QApplication.processEvents()

            def _on_url(found):
                if dlg.isVisible():
                    url_edit.setText(found)
                    auto_btn.setText("✓ Tunnel Live")
                    info_lbl.setText(f"✓ Live & Synced to Google Drive: {found}")
                    info_lbl.setStyleSheet("color: #4ade80; font-size: 11px;")

            def _on_err(err):
                if dlg.isVisible():
                    auto_btn.setEnabled(True)
                    auto_btn.setText("🚀 Retry Tunnel")
                    info_lbl.setText(f"✗ {err}")
                    info_lbl.setStyleSheet("color: #f87171; font-size: 11px;")

            self.start_relay_tunnel_background(silent=False, on_url=_on_url, on_error=_on_err)

        auto_btn.clicked.connect(_start_tunnel)
        btn_row.addWidget(auto_btn)
        btn_row.addStretch()

        save_btn = QPushButton("Save & Sync URL" if (self.is_studio_admin and self.studio_cfg.get("configured")) else "Save & Connect")
        save_btn.setStyleSheet("background-color: #0284c7; color: white; font-weight: bold; padding: 6px 14px; border-radius: 4px;")
        if self.is_studio_admin and self.studio_cfg.get("configured"):
            save_btn.clicked.connect(lambda: (self._push_relay_url_to_studio(url_edit.text()), dlg.accept()))
        else:
            save_btn.clicked.connect(lambda: (self._save_local_relay_url(url_edit.text()), dlg.accept()))
        btn_row.addWidget(save_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.reject)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)
        dlg.exec()

    def _switch_to_standalone_mode(self):
        self.terminate_all_subprocesses()
        for p in self.projects_data:
            if isinstance(p, dict) and p.get("_type") != "user_config":
                pp = p.get("path") or ""
                if pp and os.path.isdir(pp):
                    sess_f = os.path.join(pp, ".projectconfig", "jarvis_session.json")
                    if os.path.isfile(sess_f):
                        try:
                            os.remove(sess_f)
                        except Exception:
                            pass
        if hasattr(self, "studio_timer") and self.studio_timer.isActive():
            self.studio_timer.stop()
        self.studio_cfg = {
            "configured": False,
            "mode": "standalone",
            "username": self.locked_username,
            "session_valid": True,
        }
        studio_config.save_studio_config(self.studio_cfg)
        self.is_studio_admin = False
        self.studio_remote_cache = {}
        self._prompted_unmapped_projects.clear()
        if hasattr(self, "_nav_buttons") and len(self._nav_buttons) > 3:
            self._nav_buttons[3].setText("  Assignments")
        self.refresh_projects_combo()
        self.update_studio_banner()

    def logout_to_standalone(self):
        if not self.studio_cfg.get("configured"):
            return
        reply = QMessageBox.question(
            self,
            "Logout from Studio",
            f"Log out of Studio '{self.studio_cfg.get('studio_name', '')}' and switch to Standalone Mode?\n\nYour launcher will stay in Standalone Mode until you log in again.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._switch_to_standalone_mode()
        self.status_label.setText("Logged out of Studio. Switched to Standalone Mode.")
        self.status_label.setStyleSheet("color: #38bdf8;")

    def open_studio_connect_dialog(self):
        lic_key = ""
        dlg = StudioConnectDialog(
            current_cfg=self.studio_cfg,
            default_user=self.locked_username,
            license_key=lic_key,
            parent=self,
        )
        if dlg.exec() and dlg.result_cfg:
            self.studio_cfg = dlg.result_cfg
            self.is_studio_admin = (self.studio_cfg.get("role") == "admin")
            new_user = (self.studio_cfg.get("username") or "").strip()
            if new_user:
                self.locked_username = new_user
                self.set_username(new_user)
                self.user_input.setText(new_user)
                os.environ["VFX_USER"] = new_user
            self.refresh_projects_combo()
            self.update_studio_banner()
            if not hasattr(self, "studio_timer"):
                self.studio_timer = QTimer(self)
                self.studio_timer.timeout.connect(self.sync_studio_state_async)
            self.studio_timer.start(45 * 1000)
            self._prompted_unmapped_projects.clear()
            self.sync_studio_state_async()
            self._on_studio_session_started()
            self.status_label.setText(f"Connected to Studio '{self.studio_cfg.get('studio_name')}' as {self.locked_username}!")
            self.status_label.setStyleSheet("color: #4CAF50;")

    def show_studio_assignments(self):
        if not self.studio_cfg.get("configured"):
            return
        self.status_label.setText("Checking Studio assignments...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()
        try:
            fresh = studio_config.fetch_remote_studio_config(
                webapp_url=self.studio_cfg.get("webapp_url"),
                folder_id=self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link"),
                timeout=15,
            )
            if isinstance(fresh, dict) and fresh.get("studio_id"):
                self.studio_remote_cache = fresh
                self._apply_remote_studio_state(fresh)
        except Exception:
            pass
        self.status_label.setText("Ready")
        self.status_label.setStyleSheet("color: #888888;")
        remote = self.studio_remote_cache or {}
        remote_projects = remote.get("projects") or {}
        users = remote.get("users") or {}
        u_key = next((k for k in users.keys() if k.lower() == self.locked_username.lower()), None)
        u_rec = users.get(u_key) if u_key and isinstance(users.get(u_key), dict) else {}
        assigned_shots = list(u_rec.get("assigned_shots") or [])

        local_paths = {
            (p.get("name") or "").lower(): (p.get("path") or "")
            for p in self.projects_data
            if isinstance(p, dict) and p.get("_type") != "user_config"
        }

        lines = [f"Studio: {self.studio_cfg.get('studio_name', '')} ({self.studio_cfg.get('studio_id', '')})", f"User: {self.locked_username}", ""]
        lines.append("Assigned Projects:")
        proj_count = 0
        for pname, pinfo in remote_projects.items():
            if not isinstance(pinfo, dict):
                continue
            assigned = [str(u).lower() for u in (pinfo.get("assigned_users") or [])]
            if not self.is_studio_admin and assigned and self.locked_username.lower() not in assigned:
                continue
            proj_count += 1
            lp = local_paths.get(pname.lower(), "")
            path_status = f"✓ {lp}" if (lp and os.path.isdir(lp)) else "⚠ Local folder not set yet (select in Project dropdown)"
            lines.append(f"  • {pname}  —  {path_status}")
        if proj_count == 0:
            lines.append("  (No projects assigned yet)")

        lines.append("")
        lines.append("Assigned Shots:")
        if assigned_shots:
            for sh in assigned_shots:
                lines.append(f"  • {sh}")
        else:
            lines.append("  (No specific shots assigned yet)")

        if hasattr(self, "_nav_buttons") and len(self._nav_buttons) > 3:
            self._nav_buttons[3].setText("  Assignments")
        QMessageBox.information(self, "Studio Assignments", "\n".join(lines))

    def open_set_projects_dialog(self):
        if not (self.studio_remote_cache and self.studio_remote_cache.get("projects")):
            if self.studio_cfg.get("configured"):
                self.status_label.setText("Fetching assigned projects...")
                self.status_label.setStyleSheet("color: #E6A23C;")
                QApplication.processEvents()
                try:
                    fresh = studio_config.fetch_remote_studio_config(
                        webapp_url=self.studio_cfg.get("webapp_url"),
                        folder_id=self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link"),
                        timeout=15,
                    )
                    if isinstance(fresh, dict) and fresh.get("studio_id"):
                        self.studio_remote_cache = fresh
                        self._apply_remote_studio_state(fresh)
                except Exception:
                    pass
                self.status_label.setText("Ready")
                self.status_label.setStyleSheet("color: #888888;")
        dlg = SetAssignedProjectsDialog(self, parent=self)
        dlg.exec()

    def open_documentation(self):
        docs_path = os.path.join(BASE_DIR, "docs.html")
        if os.path.isfile(docs_path):
            try:
                import webbrowser
                from pathlib import Path
                webbrowser.open(Path(docs_path).resolve().as_uri())
                self.status_label.setText("Opened Web Documentation in Browser!")
                self.status_label.setStyleSheet("color: #38bdf8;")
                return
            except Exception:
                pass
        dlg = DocumentationDialog(parent=self)
        dlg.exec()

    def edit_studio_name(self):
        if not self.is_studio_admin:
            return
        cur_name = self.studio_cfg.get("studio_name") or ""
        new_name, ok = QInputDialog.getText(
            self, "Edit Studio Name", "Enter new Studio Name (visible to all users):", text=cur_name
        )
        new_name = (new_name or "").strip()
        if not ok or not new_name or new_name == cur_name:
            return
        self.status_label.setText("Updating Studio Name on Google Drive...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()
        try:
            wurl = self.studio_cfg.get("webapp_url")
            fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link")
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            remote["studio_name"] = new_name
            studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
            self.studio_cfg["studio_name"] = new_name
            self.studio_cfg["studio_key"] = studio_config.encode_studio_key(
                self.studio_cfg.get("studio_id", ""), new_name, wurl, fid
            )
            studio_config.save_studio_config(self.studio_cfg)
            self.update_studio_banner()
            self.status_label.setText(f"Studio renamed to '{new_name}'!")
            self.status_label.setStyleSheet("color: #4CAF50;")
        except Exception as e:
            QMessageBox.warning(self, "Studio Rename Error", f"Could not update Studio Name:\n{e}")
            self.status_label.setText("Failed to rename Studio.")
            self.status_label.setStyleSheet("color: #F56C6C;")

    def sync_studio_state_async(self):
        if self.studio_sync_busy or not self.studio_cfg.get("configured"):
            return
        self.studio_sync_busy = True
        cfg_snap = dict(self.studio_cfg)

        def _work():
            try:
                remote = studio_config.fetch_remote_studio_config(
                    webapp_url=cfg_snap.get("webapp_url"),
                    folder_id=cfg_snap.get("gdrive_folder_id") or cfg_snap.get("gdrive_folder_link"),
                    timeout=15,
                )
                if isinstance(remote, dict) and remote.get("studio_id"):
                    self._pending_remote_studio = remote
            except Exception as e:
                print(f"Studio sync error: {e}")
            finally:
                self.studio_sync_busy = False

        if not hasattr(self, "_studio_apply_timer"):
            self._pending_remote_studio = None
            self._studio_apply_timer = QTimer(self)
            self._studio_apply_timer.timeout.connect(self._drain_pending_studio_state)
            self._studio_apply_timer.start(400)

        threading.Thread(target=_work, daemon=True).start()

    def _drain_pending_studio_state(self):
        remote = getattr(self, "_pending_remote_studio", None)
        if remote is not None:
            self._pending_remote_studio = None
            self._apply_remote_studio_state(remote)

    def _apply_remote_studio_state(self, remote):
        self.studio_remote_cache = remote
        # 1. Check user removal / revocation
        if not studio_config.check_user_still_in_studio(self.locked_username, remote):
            self.handle_user_revoked()
            return

        # 2. Sync Studio Name, Relay URL & Role
        changed_cfg = False
        new_sname = (remote.get("studio_name") or "").strip()
        if new_sname and new_sname != self.studio_cfg.get("studio_name"):
            self.studio_cfg["studio_name"] = new_sname
            changed_cfg = True

        new_relay = (remote.get("relay_url") or "").strip().rstrip("/")
        if new_relay and new_relay != (self.studio_cfg.get("relay_url") or "").strip().rstrip("/"):
            self.studio_cfg["relay_url"] = new_relay
            changed_cfg = True
            self.check_relay_health_async()

        users = remote.get("users") or {}
        u_key = next((k for k in users.keys() if k.lower() == self.locked_username.lower()), None)
        if u_key and isinstance(users.get(u_key), dict):
            new_role = "admin" if users[u_key].get("is_admin") else "artist"
            if new_role != self.studio_cfg.get("role"):
                self.studio_cfg["role"] = new_role
                self.is_studio_admin = (new_role == "admin")
                changed_cfg = True

        if changed_cfg:
            studio_config.save_studio_config(self.studio_cfg)
        self.update_studio_banner()

        # 3. Sync Admin-created / Assigned Projects & Shots from Studio (Studio mode only)
        remote_projects = remote.get("projects")
        if not isinstance(remote_projects, dict):
            remote_projects = {}
        assigned_proj_names = []
        cur_sname = (self.studio_cfg.get("studio_name") or "").strip()
        cur_sid = (self.studio_cfg.get("studio_id") or "").strip()
        changed_local = False

        # 3a. Propagate Admin deletions from Google Drive to all connected users
        remote_keys_low = {str(k).lower() for k in remote_projects.keys()}
        kept_projects = []
        for p in self.projects_data:
            if not isinstance(p, dict) or p.get("_type") == "user_config":
                kept_projects.append(p)
                continue
            p_sid = (p.get("studio_id") or "").strip()
            p_is_this_studio = bool(
                (p_sid and cur_sid and p_sid == cur_sid)
                or (p.get("studio_assigned") and not p_sid)
            )
            pname_low = (p.get("name") or "").lower()
            if p_is_this_studio and pname_low and pname_low not in remote_keys_low:
                changed_local = True
                if cur_sid:
                    self._unhide_studio_project(p.get("name") or "", cur_sid)
                continue
            kept_projects.append(p)
        if changed_local:
            self.projects_data = kept_projects

        # 3b. Add/update remote Studio projects (skipping locally hidden ones)
        if remote_projects:
            existing_by_name = {
                (p.get("name") or "").lower(): p
                for p in self.projects_data
                if isinstance(p, dict) and p.get("_type") != "user_config"
            }
            for pname, pinfo in remote_projects.items():
                if not isinstance(pinfo, dict):
                    continue
                assigned = [str(u).lower() for u in (pinfo.get("assigned_users") or [])]
                if not self.is_studio_admin and assigned and self.locked_username.lower() not in assigned:
                    continue
                if self._is_studio_project_hidden(pname, cur_sid):
                    continue
                assigned_proj_names.append(pname)
                p_created = (pinfo.get("created_at") or "")[:16].replace("T", " ")
                if pname.lower() not in existing_by_name:
                    self.projects_data.append({
                        "name": pname,
                        "path": "",
                        "studio_assigned": True,
                        "studio_name": cur_sname,
                        "studio_id": cur_sid,
                        "created_at": p_created,
                    })
                    changed_local = True
                else:
                    rec = existing_by_name[pname.lower()]
                    if cur_sname and not rec.get("studio_name"):
                        rec["studio_name"] = cur_sname
                        rec["studio_id"] = cur_sid
                        rec["studio_assigned"] = True
                        changed_local = True
                    if p_created and not rec.get("created_at"):
                        rec["created_at"] = p_created
                        changed_local = True

        if changed_local:
            self.save_json(PROJECTS_FILE, self.projects_data)
            cur_idx = self.proj_combo.currentIndex()
            cur_text = self.proj_combo.currentText()
            self.refresh_projects_combo()
            if cur_idx > 0:
                idx = self.proj_combo.findText(cur_text)
                if idx >= 0:
                    self.proj_combo.setCurrentIndex(idx)

        # 4. Notify Studio Artist/User ONLY for unseen/new assignments (persisted per studio+user across logouts)
        u_rec = users.get(u_key) if u_key and isinstance(users.get(u_key), dict) else {}
        assigned_shots = sorted(str(s) for s in (u_rec.get("assigned_shots") or []) if s)
        cur_sid = (self.studio_cfg.get("studio_id") or "").strip()
        seen_key = f"{cur_sid}:{self.locked_username.lower()}"
        seen_map = dict(self.ui_settings.get("seen_assignments_by_studio") or {})
        seen = seen_map.get(seen_key) or {}
        seen_projs = set(seen.get("projects") or [])
        seen_shots = set(seen.get("shots") or [])
        new_projs = [p for p in assigned_proj_names if p not in seen_projs]
        new_shots = [s for s in assigned_shots if s not in seen_shots]
        self._unseen_assignments = {
            "projects": list(new_projs),
            "shots": list(new_shots),
            "all_projects": list(assigned_proj_names),
            "all_shots": list(assigned_shots),
            "seen_key": seen_key,
        }

        local_paths_map = {
            (p.get("name") or "").lower(): (p.get("path") or "")
            for p in self.projects_data
            if isinstance(p, dict) and p.get("_type") != "user_config"
        }
        unmapped_projs = [
            pname for pname in assigned_proj_names
            if not local_paths_map.get(pname.lower()) or not os.path.isdir(local_paths_map.get(pname.lower(), ""))
        ]
        unprompted_unmapped = [p for p in unmapped_projs if p not in self._prompted_unmapped_projects]

        badge_cnt = len(new_projs) + len(new_shots)
        if hasattr(self, "_nav_buttons") and len(self._nav_buttons) > 3:
            self._nav_buttons[3].setText(f"  Assignments ({badge_cnt})" if badge_cnt > 0 else "  Assignments")
        self.refresh_assignments_panel()
        self.refresh_projects_panel()
        if self.is_studio_admin and hasattr(self, "admin_users_layout"):
            self.refresh_admin_panel()

        user_role_str = " ".join([
            str(self.studio_cfg.get("role") or ""),
            str(u_rec.get("role") or ""),
            str(u_rec.get("designation") or ""),
        ]).strip().lower()
        suppress_assignment_popup = (
            bool(self.is_studio_admin)
            or bool(u_rec.get("is_admin"))
            or any(tok in user_role_str for tok in ("admin", "supervisor", "supe", "production", "prod"))
        )

        if (new_projs or new_shots or unprompted_unmapped) and not suppress_assignment_popup:
            for p in unprompted_unmapped:
                self._prompted_unmapped_projects.add(p)
            msg_parts = []
            if new_projs:
                msg_parts.append("New Project(s) Assigned:\n  • " + "\n  • ".join(new_projs))
            if new_shots:
                msg_parts.append("New Shot(s) Assigned:\n  • " + "\n  • ".join(new_shots))
            if unprompted_unmapped:
                msg_parts.append("Local Folder Not Set Yet:\n  • " + "\n  • ".join(unprompted_unmapped))

            self.status_label.setText("Studio assignment notification: set local project folder.")
            self.status_label.setStyleSheet("color: #38bdf8;")

            if unprompted_unmapped:
                target_proj = unprompted_unmapped[0]
                reply = QMessageBox.question(
                    self,
                    "🔔 Studio Assignment — Set Project Folder",
                    "\n\n".join(msg_parts) + f"\n\nSet the local folder for '{target_proj}' now?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    self._prompt_set_project_folder(target_proj)
            else:
                QMessageBox.information(self, "🔔 Studio Assignment", "\n\n".join(msg_parts))
        elif suppress_assignment_popup and unprompted_unmapped:
            for p in unprompted_unmapped:
                self._prompted_unmapped_projects.add(p)

    def _prompt_set_project_folder(self, proj_name):
        chosen = QFileDialog.getExistingDirectory(self, f"Select Local Folder for '{proj_name}'")
        if not chosen:
            return None
        chosen_norm = os.path.normpath(chosen)
        if os.path.basename(chosen_norm).lower() != proj_name.lower():
            chosen_norm = os.path.join(chosen_norm, proj_name)
        remote_projects = (self.studio_remote_cache or {}).get("projects") or {}
        seqs = (remote_projects.get(proj_name) or {}).get("sequences") or {}
        self.generate_project_structure({"name": proj_name, "path": chosen_norm, "sequences": seqs})
        for p in self.projects_data:
            if isinstance(p, dict) and p.get("name", "").lower() == proj_name.lower():
                p["path"] = chosen_norm
        self.save_json(PROJECTS_FILE, self.projects_data)
        self.refresh_projects_combo()
        idx = self.proj_combo.findText(proj_name)
        if idx >= 0:
            self.proj_combo.setCurrentIndex(idx)
        self.status_label.setText(f"Local folder set for '{proj_name}': {chosen_norm}")
        self.status_label.setStyleSheet("color: #4CAF50;")
        return chosen_norm

    def handle_user_revoked(self):
        old_studio = self.studio_cfg.get("studio_name") or "the Studio"
        self._switch_to_standalone_mode()
        self.status_label.setText(f"Removed from '{old_studio}' — switched to Standalone Mode.")
        self.status_label.setStyleSheet("color: #F56C6C;")
        QMessageBox.warning(
            self,
            "Removed from Studio",
            f"Your account ('{self.locked_username}') was removed from Studio '{old_studio}' by an Admin.\n\n"
            "You have been automatically logged out of the Studio and switched to Standalone Local Mode.",
        )

    def _ensure_project_storage_config(self, proj_name, proj_path):
        """Auto-configures .projectconfig/storage_config.json from Studio config so Shot Tracking needs no manual setup."""
        if not self.studio_cfg.get("configured") or not proj_path:
            return
        cfg_dir = os.path.join(proj_path, ".projectconfig")
        os.makedirs(cfg_dir, exist_ok=True)
        studio_config.hide_path_windows(cfg_dir)
        st_file = os.path.join(cfg_dir, "storage_config.json")
        remote_projects = (self.studio_remote_cache or {}).get("projects") or {}
        pinfo = remote_projects.get(proj_name) or {}
        if studio_config.is_local_studio(self.studio_cfg):
            local_proj_ref = pinfo.get("gdrive_folder_id") or studio_config.get_local_studio_path(self.studio_cfg) or ""
            cfg = {
                "configured": True,
                "mode": "local",
                "studio_mode": "local",
                "webapp_url": self.studio_cfg.get("webapp_url", ""),
                "gdrive_folder_link": local_proj_ref,
                "folder_name": f"Local Studio: {self.studio_cfg.get('studio_name', 'Studio')}/{proj_name}",
                "project_name": proj_name,
            }
        else:
            folder_id = pinfo.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_id") or ""
            folder_link = f"https://drive.google.com/drive/folders/{folder_id}" if folder_id else self.studio_cfg.get("gdrive_folder_link", "")
            cfg = {
                "configured": True,
                "mode": "gdrive_link",
                "webapp_url": self.studio_cfg.get("webapp_url", ""),
                "gdrive_folder_link": folder_link,
                "folder_name": f"{self.studio_cfg.get('studio_name', 'Studio')}/{proj_name}",
                "project_name": proj_name,
            }
        try:
            with open(st_file, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=4)
        except Exception as e:
            print(f"Could not write storage_config.json: {e}")

    def on_project_changed(self):
        self.seq_combo.blockSignals(True)
        self.seq_combo.clear()
        self.shot_combo.clear()
        self.current_sequences = {}

        proj_path = self.proj_combo.currentData()
        proj_name = self.proj_combo.currentText()

        # Prompt artist to set local directory for Studio-assigned projects with no local path yet
        if self.proj_combo.currentIndex() > 0 and (not proj_path or not os.path.exists(proj_path)):
            reply = QMessageBox.question(
                self,
                "Set Local Project Directory",
                f"Studio project '{proj_name}' does not have a local directory set on this computer yet.\n\nChoose a local folder for '{proj_name}' now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                chosen = QFileDialog.getExistingDirectory(self, f"Select Local Folder for '{proj_name}'")
                if chosen:
                    chosen_norm = os.path.normpath(chosen)
                    if os.path.basename(chosen_norm).lower() != proj_name.lower():
                        chosen_norm = os.path.join(chosen_norm, proj_name)
                    remote_projects = (self.studio_remote_cache or {}).get("projects") or {}
                    seqs = (remote_projects.get(proj_name) or {}).get("sequences") or {}
                    self.generate_project_structure({"name": proj_name, "path": chosen_norm, "sequences": seqs})
                    for p in self.projects_data:
                        if isinstance(p, dict) and p.get("name", "").lower() == proj_name.lower():
                            p["path"] = chosen_norm
                    self.save_json(PROJECTS_FILE, self.projects_data)
                    self.proj_combo.setItemData(self.proj_combo.currentIndex(), chosen_norm)
                    proj_path = chosen_norm

        if proj_path and os.path.exists(proj_path):
            studio_config.hide_project_internal_items(proj_path)
            self._ensure_project_storage_config(proj_name, proj_path)
            info_file = os.path.join(proj_path, "project_info.json")
            if os.path.exists(info_file):
                try:
                    with open(info_file, 'r') as f:
                        data = json.load(f)
                        self.current_sequences = data.get("sequences", {})
                except Exception as e:
                    print(f"Error loading project_info.json: {e}")

            self.seq_combo.addItem("-- Select Sequence --", None)
            for seq in self.current_sequences.keys():
                self.seq_combo.addItem(seq, seq)

        self.seq_combo.blockSignals(False)
        self.on_sequence_changed()
        if proj_path and os.path.isdir(proj_path) and (self.studio_cfg or {}).get("configured"):
            self.start_background_services()

    def _resolve_context_folder(self):
        proj_path = (self.proj_combo.currentData() or "").strip() if hasattr(self, "proj_combo") else ""
        seq_name = (self.seq_combo.currentData() or "").strip() if hasattr(self, "seq_combo") else ""
        shot_name = (self.shot_combo.currentData() or "").strip() if hasattr(self, "shot_combo") else ""
        if proj_path and seq_name and shot_name:
            sp = os.path.join(proj_path, seq_name, shot_name)
            if os.path.isdir(sp):
                return "Shot", sp
        if proj_path and seq_name:
            sqp = os.path.join(proj_path, seq_name)
            if os.path.isdir(sqp):
                return "Sequence", sqp
        if proj_path and os.path.isdir(proj_path):
            return "Project", proj_path
        return None, ""

    def _update_open_explorer_btn(self):
        if not hasattr(self, "open_explorer_btn"):
            return
        kind, path = self._resolve_context_folder()
        if kind and path:
            self.open_explorer_btn.setEnabled(True)
            self.open_explorer_btn.setText(f" Open {kind}")
            self.open_explorer_btn.setToolTip(f"Open {kind} in File Explorer:\n{path}\n\nRight-click to choose Project / Sequence / Shot.")
        else:
            self.open_explorer_btn.setEnabled(False)
            self.open_explorer_btn.setText(" Open in Explorer")
            self.open_explorer_btn.setToolTip("Select a Project / Sequence / Shot to open in File Explorer.")

    def _open_folder_in_explorer(self, folder_path):
        if not folder_path or not os.path.isdir(folder_path):
            QMessageBox.warning(self, "Folder Not Found", f"Folder does not exist:\n{folder_path}")
            return
        try:
            if os.name == "nt":
                os.startfile(os.path.normpath(folder_path))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder_path])
            else:
                subprocess.Popen(["xdg-open", folder_path])
            self.status_label.setText(f"Opened in Explorer: {folder_path}")
            self.status_label.setStyleSheet("color: #38bdf8;")
        except Exception as e:
            QMessageBox.warning(self, "Open Folder Error", f"Could not open folder:\n{e}")

    def open_context_in_explorer(self):
        kind, path = self._resolve_context_folder()
        if not path:
            QMessageBox.information(self, "No Project Selected", "Please select a Project, Sequence, or Shot first.")
            return
        self._open_folder_in_explorer(path)

    def _show_explorer_context_menu(self, pos):
        proj_path = (self.proj_combo.currentData() or "").strip()
        seq_name = (self.seq_combo.currentData() or "").strip()
        shot_name = (self.shot_combo.currentData() or "").strip()
        menu = QMenu(self)
        if proj_path and os.path.isdir(proj_path):
            a_proj = menu.addAction(f"Open Project: {self.proj_combo.currentText()}")
            a_proj.triggered.connect(lambda _=False, p=proj_path: self._open_folder_in_explorer(p))
        if proj_path and seq_name and os.path.isdir(os.path.join(proj_path, seq_name)):
            sqp = os.path.join(proj_path, seq_name)
            a_seq = menu.addAction(f"Open Sequence: {seq_name}")
            a_seq.triggered.connect(lambda _=False, p=sqp: self._open_folder_in_explorer(p))
        if proj_path and seq_name and shot_name and os.path.isdir(os.path.join(proj_path, seq_name, shot_name)):
            shp = os.path.join(proj_path, seq_name, shot_name)
            a_shot = menu.addAction(f"Open Shot: {shot_name}")
            a_shot.triggered.connect(lambda _=False, p=shp: self._open_folder_in_explorer(p))
        if not menu.actions():
            return
        menu.exec(self.open_explorer_btn.mapToGlobal(pos))

    def on_sequence_changed(self):
        self.shot_combo.clear()
        seq_name = self.seq_combo.currentData()

        if seq_name and seq_name in self.current_sequences:
            self.shot_combo.addItem("-- Select Shot --", None)
            for shot in self.current_sequences[seq_name]:
                self.shot_combo.addItem(shot, shot)
        self._update_open_explorer_btn()

    def _get_hidden_studio_projects(self, studio_id=None):
        sid = (studio_id if studio_id is not None else (self.studio_cfg or {}).get("studio_id", "")).strip()
        if not sid:
            return []
        hidden_map = self.ui_settings.get("hidden_studio_projects") or {}
        vals = hidden_map.get(sid) or []
        return [str(v) for v in vals if str(v).strip()]

    def _is_studio_project_hidden(self, pname, studio_id=None):
        low = (pname or "").strip().lower()
        if not low:
            return False
        return any(x.lower() == low for x in self._get_hidden_studio_projects(studio_id))

    def _hide_studio_project(self, pname, studio_id):
        sid = (studio_id or "").strip()
        name = (pname or "").strip()
        if not sid or not name:
            return
        hidden_map = dict(self.ui_settings.get("hidden_studio_projects") or {})
        cur = [str(x) for x in (hidden_map.get(sid) or []) if str(x).strip()]
        if not any(x.lower() == name.lower() for x in cur):
            cur.append(name)
        hidden_map[sid] = cur
        self.ui_settings["hidden_studio_projects"] = hidden_map
        self.save_ui_settings()

    def _unhide_studio_project(self, pname, studio_id):
        sid = (studio_id or "").strip()
        low = (pname or "").strip().lower()
        if not sid or not low:
            return
        hidden_map = dict(self.ui_settings.get("hidden_studio_projects") or {})
        cur = [str(x) for x in (hidden_map.get(sid) or []) if str(x).strip()]
        new_cur = [x for x in cur if x.lower() != low]
        if len(new_cur) != len(cur):
            if new_cur:
                hidden_map[sid] = new_cur
            else:
                hidden_map.pop(sid, None)
            self.ui_settings["hidden_studio_projects"] = hidden_map
            self.save_ui_settings()

    def refresh_projects_combo(self):
        self.proj_combo.blockSignals(True)
        self.proj_combo.clear()
        self.proj_combo.addItem("Select Project", None)
        is_studio = bool((self.studio_cfg or {}).get("configured"))
        cur_sid = (self.studio_cfg or {}).get("studio_id", "").strip()
        for proj in self.projects_data:
            if not isinstance(proj, dict) or proj.get("_type") == "user_config":
                continue
            is_proj_studio = bool(proj.get("studio_assigned") or proj.get("studio_id") or proj.get("studio_name"))
            if not is_studio:
                if is_proj_studio:
                    continue
            else:
                if not is_proj_studio:
                    continue
                if proj.get("studio_id") and cur_sid and proj.get("studio_id") != cur_sid:
                    continue
                if self._is_studio_project_hidden(proj.get("name", ""), proj.get("studio_id") or cur_sid):
                    continue
            self.proj_combo.addItem(proj.get("name", "Unknown"), proj.get("path", ""))
        self.proj_combo.blockSignals(False)
        if self.proj_combo.lineEdit() is not None:
            self.proj_combo.lineEdit().setCursorPosition(0)
        self.on_project_changed()
        if hasattr(self, "projects_list_layout"):
            self.refresh_projects_panel()

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _get_project_created_str(self, proj):
        if proj.get("created_at"):
            return str(proj["created_at"])[:16].replace("T", " ")
        pp = (proj.get("path") or "").strip()
        if pp and os.path.isdir(pp):
            info_f = os.path.join(pp, "project_info.json")
            try:
                ts = os.path.getctime(info_f if os.path.isfile(info_f) else pp)
                return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            except Exception:
                pass
        return "Unknown"

    def _set_projects_filter(self, key):
        self.projects_filter = key
        for k, btn in getattr(self, "_proj_filter_btns", {}).items():
            btn.setChecked(k == key)
        self.refresh_projects_panel()

    def refresh_projects_panel(self):
        if not hasattr(self, "projects_list_layout"):
            return
        self._clear_layout(self.projects_list_layout)
        is_studio = bool((self.studio_cfg or {}).get("configured"))
        cur_sid = (self.studio_cfg or {}).get("studio_id", "").strip()
        hidden_cur = self._get_hidden_studio_projects(cur_sid) if is_studio else []
        if hasattr(self, "btn_restore_hidden_projects"):
            if is_studio and len(hidden_cur) > 0:
                self.btn_restore_hidden_projects.setText(f"Restore Hidden ({len(hidden_cur)})")
                self.btn_restore_hidden_projects.setVisible(True)
            else:
                self.btn_restore_hidden_projects.setVisible(False)
        flt = getattr(self, "projects_filter", "all")
        projs = []
        for p in self.projects_data:
            if not isinstance(p, dict) or p.get("_type") == "user_config":
                continue
            is_p_studio = bool(p.get("studio_assigned") or p.get("studio_name") or p.get("studio_id"))
            if is_p_studio and self._is_studio_project_hidden(p.get("name", ""), p.get("studio_id") or cur_sid):
                continue
            if flt == "standalone" and is_p_studio:
                continue
            if flt == "studio" and not is_p_studio:
                continue
            projs.append(p)
        if not projs:
            empty_msg = (
                "No projects yet. Click '+ New Project' to create one."
                if flt == "all"
                else f"No {flt} projects found."
            )
            empty = QLabel(empty_msg)
            empty.setStyleSheet("color: #64748b; font-size: 12px; padding: 12px; border: none;")
            self.projects_list_layout.addWidget(empty)
            self.projects_list_layout.addStretch()
            return

        for proj in projs:
            pname = proj.get("name") or "Unknown"
            ppath = (proj.get("path") or "").strip()
            sname = (proj.get("studio_name") or "").strip()
            sid = (proj.get("studio_id") or "").strip()
            is_proj_studio = bool(proj.get("studio_assigned") or sname or sid)
            created_str = self._get_project_created_str(proj)

            row = QFrame()
            row.setStyleSheet("""
                QFrame {
                    background-color: #202735;
                    border: 1px solid #2e384b;
                    border-radius: 8px;
                }
            """)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(14, 10, 14, 10)
            rl.setSpacing(12)

            info_col = QVBoxLayout()
            info_col.setSpacing(4)

            top_line = QHBoxLayout()
            top_line.setSpacing(8)
            name_lbl = QLabel(pname)
            name_lbl.setStyleSheet("color: #f8fafc; font-size: 13px; font-weight: bold; border: none;")
            top_line.addWidget(name_lbl)

            if is_proj_studio:
                st_text = f"Studio: {sname}" if sname else "Studio Project"
                st_badge = QLabel(st_text)
                st_badge.setStyleSheet("background-color: #134e8a; color: #bae6fd; font-size: 10px; font-weight: bold; padding: 2px 7px; border-radius: 4px; border: none;")
                top_line.addWidget(st_badge)
                if not is_studio or (sid and cur_sid and sid != cur_sid):
                    lock_badge = QLabel("Login Required")
                    lock_badge.setStyleSheet("background-color: #78350f; color: #fde68a; font-size: 10px; font-weight: bold; padding: 2px 7px; border-radius: 4px; border: none;")
                    top_line.addWidget(lock_badge)
            else:
                sa_badge = QLabel("Standalone")
                sa_badge.setStyleSheet("background-color: #293244; color: #cbd5e1; font-size: 10px; font-weight: 600; padding: 2px 7px; border-radius: 4px; border: none;")
                top_line.addWidget(sa_badge)

            top_line.addStretch()
            info_col.addLayout(top_line)

            path_disp = ppath if (ppath and os.path.isdir(ppath)) else (f"{ppath} (Missing)" if ppath else "Local path not set")
            meta_lbl = QLabel(f"Created: {created_str}   •   Path: {path_disp}")
            meta_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; border: none;")
            info_col.addWidget(meta_lbl)
            rl.addLayout(info_col, stretch=1)

            set_path_btn = QPushButton("Set Path")
            set_path_btn.setFixedHeight(28)
            set_path_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            set_path_btn.setStyleSheet("QPushButton { background-color: #293244; color: #e2e8f0; border: 1px solid #3b475e; border-radius: 5px; padding: 0px 10px; font-size: 11px; font-weight: 600; } QPushButton:hover { background-color: #0284c7; color: #ffffff; border-color: #0ea5e9; }")
            set_path_btn.clicked.connect(lambda _=False, p=proj: self._set_project_path_from_panel(p))
            rl.addWidget(set_path_btn)

            rem_btn = QPushButton("Hide" if (is_proj_studio and not self.is_studio_admin) else "Remove")
            rem_btn.setFixedHeight(28)
            rem_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rem_btn.setStyleSheet("QPushButton { background-color: #293244; color: #fbbf24; border: 1px solid #854d0e; border-radius: 5px; padding: 0px 10px; font-size: 11px; font-weight: 600; } QPushButton:hover { background-color: #b45309; color: #ffffff; border-color: #f59e0b; }")
            rem_btn.clicked.connect(lambda _=False, p=proj: self._remove_project_from_panel(p))
            rl.addWidget(rem_btn)

            del_disk_btn = QPushButton("Delete Disk")
            del_disk_btn.setFixedHeight(28)
            del_disk_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            del_disk_btn.setToolTip("Permanently delete the entire project folder from disk (requires 2 confirmations)")
            del_disk_btn.setStyleSheet("QPushButton { background-color: #3f1d24; color: #fca5a5; border: 1px solid #7f1d1d; border-radius: 5px; padding: 0px 10px; font-size: 11px; font-weight: 600; } QPushButton:hover { background-color: #dc2626; color: #ffffff; }")
            del_disk_btn.clicked.connect(lambda _=False, p=proj: self._delete_project_from_disk(p))
            rl.addWidget(del_disk_btn)

            self.projects_list_layout.addWidget(row)

        self.projects_list_layout.addStretch()

    def _set_project_path_from_panel(self, proj):
        pname = proj.get("name") or "Project"
        cur_p = proj.get("path") or ""
        folder = QFileDialog.getExistingDirectory(self, f"Select Local Folder for '{pname}'", cur_p or BASE_DIR)
        if not folder:
            return
        proj["path"] = folder
        self.save_json(PROJECTS_FILE, self.projects_data)
        self.refresh_projects_combo()
        self.refresh_projects_panel()
        self.refresh_assignments_panel()
        self.status_label.setText(f"Updated path for '{pname}': {folder}")
        self.status_label.setStyleSheet("color: #4CAF50;")

    def _remove_project_from_studio_drive(self, pname):
        """Admin-only: removes a project entry from Google Drive studio_config.json so all connected users lose it."""
        if not bool((self.studio_cfg or {}).get("configured")) or not self.is_studio_admin:
            return False, "Admin studio session required."
        wurl = self.studio_cfg.get("webapp_url") or ""
        fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link") or ""
        if not wurl or not fid:
            return False, "Studio cloud URL or folder ID is missing."
        try:
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            if not isinstance(remote, dict):
                remote = dict(self.studio_remote_cache or {})
            projects = dict(remote.get("projects") or {})
            match_key = next((k for k in list(projects.keys()) if str(k).lower() == (pname or "").lower()), None)
            if match_key is not None:
                projects.pop(match_key, None)
                remote["projects"] = projects
                studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
                self.studio_remote_cache = remote
            return True, ""
        except Exception as e:
            return False, str(e)

    def _remove_project_from_panel(self, proj):
        pname = proj.get("name") or "Project"
        is_proj_studio = bool(proj.get("studio_assigned") or proj.get("studio_name") or proj.get("studio_id"))
        is_connected_studio = bool((self.studio_cfg or {}).get("configured"))
        cur_sid = (self.studio_cfg or {}).get("studio_id", "").strip()
        proj_sid = (proj.get("studio_id") or cur_sid).strip()
        is_admin_of_proj = (
            is_proj_studio
            and is_connected_studio
            and self.is_studio_admin
            and (not proj.get("studio_id") or proj.get("studio_id") == cur_sid)
        )

        # Case 1: Studio Project + Admin -> choose Hide Locally OR Remove from Google Drive (all users)
        if is_admin_of_proj:
            box = QMessageBox(self)
            box.setWindowTitle(f"Remove Studio Project — {pname}")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(f"How would you like to remove studio project '{pname}'?")
            box.setInformativeText(
                "• Hide Locally: Hides it only on your PC (can be restored anytime via 'Restore Hidden').\n"
                "• Remove from Google Drive: Permanently removes this project from the Studio config for ALL connected users (local files on disk are kept)."
            )
            btn_hide = box.addButton("Hide Locally", QMessageBox.ButtonRole.AcceptRole)
            btn_cloud = box.addButton("Remove from Google Drive (All Users)", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_cancel or clicked is None:
                return
            if clicked is btn_hide:
                if proj_sid:
                    self._hide_studio_project(pname, proj_sid)
                self.projects_data = [p for p in self.projects_data if p is not proj]
                self.save_json(PROJECTS_FILE, self.projects_data)
                self.refresh_projects_combo()
                self.refresh_projects_panel()
                self.refresh_assignments_panel()
                self.status_label.setText(f"Hidden studio project '{pname}' locally (can restore anytime).")
                self.status_label.setStyleSheet("color: #f59e0b;")
                return
            if clicked is btn_cloud:
                confirm = QMessageBox.warning(
                    self,
                    "Confirm Studio Cloud Removal",
                    f"Remove '{pname}' from Google Drive Studio Config?\n\nThis will remove '{pname}' from the launcher for ALL connected studio users.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if confirm != QMessageBox.StandardButton.Yes:
                    return
                ok, err = self._remove_project_from_studio_drive(pname)
                if not ok:
                    QMessageBox.critical(self, "Google Drive Error", f"Could not remove '{pname}' from Google Drive:\n{err}")
                    return
                if proj_sid:
                    self._unhide_studio_project(pname, proj_sid)
                self.projects_data = [p for p in self.projects_data if p is not proj]
                self.save_json(PROJECTS_FILE, self.projects_data)
                self.refresh_projects_combo()
                self.refresh_projects_panel()
                self.refresh_assignments_panel()
                if hasattr(self, "admin_users_layout"):
                    self.refresh_admin_panel()
                self.status_label.setText(f"Removed '{pname}' from Google Drive (all studio users).")
                self.status_label.setStyleSheet("color: #ef4444;")
                return

        # Case 2: Studio Project + Artist (or not Admin of this studio) -> Hide locally only
        if is_proj_studio:
            ans = QMessageBox.question(
                self,
                "Hide Studio Project",
                f"Hide studio project '{pname}' from your Jarvis Launcher and tools?\n\n"
                "Your files on disk and the Studio's Google Drive will NOT be affected.\n"
                "You can restore hidden projects anytime while connected to the Studio.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            if proj_sid:
                self._hide_studio_project(pname, proj_sid)
            self.projects_data = [p for p in self.projects_data if p is not proj]
            self.save_json(PROJECTS_FILE, self.projects_data)
            self.refresh_projects_combo()
            self.refresh_projects_panel()
            self.refresh_assignments_panel()
            self.status_label.setText(f"Hidden studio project '{pname}' from launcher.")
            self.status_label.setStyleSheet("color: #f59e0b;")
            return

        # Case 3: Standalone Project -> double confirmation unlink
        w1 = QMessageBox.warning(
            self,
            "Warning 1 of 2 — Remove Project",
            f"Are you sure you want to remove project '{pname}' from Jarvis Launcher?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if w1 != QMessageBox.StandardButton.Yes:
            return
        w2 = QMessageBox.warning(
            self,
            "Warning 2 of 2 — Final Confirmation",
            f"FINAL WARNING: Removing '{pname}' will unlink it from your launcher (files on disk will not be deleted).\n\nDo you really want to remove '{pname}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if w2 != QMessageBox.StandardButton.Yes:
            return
        self.projects_data = [p for p in self.projects_data if p is not proj]
        self.save_json(PROJECTS_FILE, self.projects_data)
        self.refresh_projects_combo()
        self.refresh_projects_panel()
        self.refresh_assignments_panel()
        self.status_label.setText(f"Removed project '{pname}' from launcher.")
        self.status_label.setStyleSheet("color: #f59e0b;")

    def _stop_services_for_path(self, target_dir):
        """Terminates any background pipeline service whose active project folder matches or lies inside target_dir."""
        norm_target = os.path.normcase(os.path.abspath(target_dir))
        for attr in ("sync_server_process", "tracker_server_process", "render_server_process", "web_server_process", "cache_server_process"):
            proc = getattr(self, attr, None)
            if proc is None or proc.poll() is not None:
                continue
            sp = (getattr(self, "_service_proj_paths", {}) or {}).get(attr) or ""
            should_stop = False
            if sp:
                norm_sp = os.path.normcase(os.path.abspath(sp))
                if norm_sp == norm_target or norm_sp.startswith(norm_target + os.sep):
                    should_stop = True
            else:
                # Unknown project binding (e.g. web_viewer/cache_manager) -> stop safely before disk wipe
                should_stop = True
            if should_stop:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                setattr(self, attr, None)
                if hasattr(self, "_service_proj_paths"):
                    self._service_proj_paths.pop(attr, None)

    def _force_delete_dir(self, abs_p):
        """Windows-safe recursive folder deletion: stops holding services, strips read-only flags, and retries."""
        import shutil
        import stat
        import time

        self._stop_services_for_path(abs_p)

        def _on_rm_error(func, path, exc_info):
            try:
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                func(path)
            except Exception:
                pass

        last_err = None
        for attempt in range(4):
            if not os.path.exists(abs_p):
                return True, ""
            try:
                if sys.version_info >= (3, 12):
                    shutil.rmtree(abs_p, onexc=_on_rm_error)
                else:
                    shutil.rmtree(abs_p, onerror=_on_rm_error)
            except Exception as e:
                last_err = e
            if not os.path.exists(abs_p):
                return True, ""
            time.sleep(0.3 * (attempt + 1))

        if os.name == "nt" and os.path.isdir(abs_p):
            try:
                subprocess.run(
                    ["cmd", "/c", "rd", "/s", "/q", abs_p],
                    capture_output=True, text=True, timeout=15, creationflags=0x08000000
                )
            except Exception as e:
                last_err = e

        if not os.path.exists(abs_p):
            return True, ""
        return False, str(last_err or "Some files are still locked by another application.")

    def _delete_project_from_disk(self, proj):
        """Permanently deletes the entire project folder from disk (double-confirmed). Admin also removes from Google Drive."""
        pname = proj.get("name") or "Project"
        ppath = (proj.get("path") or "").strip()
        is_proj_studio = bool(proj.get("studio_assigned") or proj.get("studio_name") or proj.get("studio_id"))
        is_connected_studio = bool((self.studio_cfg or {}).get("configured"))
        cur_sid = (self.studio_cfg or {}).get("studio_id", "").strip()
        proj_sid = (proj.get("studio_id") or cur_sid).strip()
        is_admin_of_proj = (
            is_proj_studio
            and is_connected_studio
            and self.is_studio_admin
            and (not proj.get("studio_id") or proj.get("studio_id") == cur_sid)
        )

        cloud_note = (
            f"\n\nAs Studio Admin, this will ALSO permanently remove '{pname}' from Google Drive for ALL connected users."
            if is_admin_of_proj else ""
        )
        path_note = f"\n\nFolder to be deleted:\n{ppath}" if ppath else "\n\n(No local folder path is set for this project.)"

        w1 = QMessageBox.warning(
            self,
            "Warning 1 of 2 — Delete Project from Disk",
            f"Are you sure you want to PERMANENTLY DELETE the entire project '{pname}' from disk?{path_note}{cloud_note}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if w1 != QMessageBox.StandardButton.Yes:
            return

        w2 = QMessageBox.critical(
            self,
            "Warning 2 of 2 — FINAL PERMANENT DELETION",
            f"FINAL WARNING: This action CANNOT be undone!\n\n"
            f"All shots, plates, renders, caches, and project files for '{pname}' will be permanently erased from disk."
            f"{path_note}{cloud_note}\n\nProceed with permanent deletion?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if w2 != QMessageBox.StandardButton.Yes:
            return

        # Safety check: never allow deleting a drive root or user home directory
        if ppath and os.path.isdir(ppath):
            abs_p = os.path.abspath(ppath)
            home_dir = os.path.abspath(os.path.expanduser("~"))
            drive_root = os.path.splitdrive(abs_p)[0] + os.sep
            if abs_p.rstrip("\\/").lower() in (drive_root.rstrip("\\/").lower(), home_dir.rstrip("\\/").lower()):
                QMessageBox.critical(self, "Safety Block", f"Refusing to delete system/root folder:\n{abs_p}")
                return
            ok_del, del_err = self._force_delete_dir(abs_p)
            if not ok_del:
                QMessageBox.critical(
                    self,
                    "Delete Error",
                    f"Failed to delete project folder:\n{abs_p}\n\n{del_err}\n\n"
                    "Tip: Close any Windows Explorer, Nuke, Houdini, or Blender window open inside this folder and try again."
                )
                return

        if is_admin_of_proj:
            ok, err = self._remove_project_from_studio_drive(pname)
            if not ok:
                QMessageBox.warning(
                    self,
                    "Google Drive Warning",
                    f"Local folder deleted, but could not remove '{pname}' from Google Drive:\n{err}"
                )
            elif proj_sid:
                self._unhide_studio_project(pname, proj_sid)
        elif is_proj_studio and proj_sid:
            # Artist: also hide locally so Studio sync doesn't re-add it
            self._hide_studio_project(pname, proj_sid)

        self.projects_data = [p for p in self.projects_data if p is not proj]
        self.save_json(PROJECTS_FILE, self.projects_data)
        self.refresh_projects_combo()
        self.refresh_projects_panel()
        self.refresh_assignments_panel()
        if is_admin_of_proj and hasattr(self, "admin_users_layout"):
            self.refresh_admin_panel()

        self.status_label.setText(
            f"Deleted project '{pname}' from disk" + (" & Google Drive." if is_admin_of_proj else ".")
        )
        self.status_label.setStyleSheet("color: #ef4444;")

    def _open_restore_hidden_projects_dialog(self):
        """Visible only when connected to a Studio: lets user restore previously hidden studio projects."""
        if not bool((self.studio_cfg or {}).get("configured")):
            return
        cur_sid = (self.studio_cfg or {}).get("studio_id", "").strip()
        cur_sname = (self.studio_cfg or {}).get("studio_name", "").strip()
        hidden = self._get_hidden_studio_projects(cur_sid)
        if not hidden:
            QMessageBox.information(self, "Restore Hidden Projects", "There are no hidden studio projects to restore.")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("Restore Hidden Studio Projects")
        dlg.resize(420, 300)
        dlg.setStyleSheet("QDialog { background-color: #141923; color: #f1f5f9; }")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        hdr = QLabel(f"Hidden projects in Studio '{cur_sname or cur_sid}':")
        hdr.setStyleSheet("color: #cbd5e1; font-size: 12px; font-weight: 600;")
        lay.addWidget(hdr)

        checks = []
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { background-color: #1b2230; border: 1px solid #2e384b; border-radius: 6px; }")
        box_w = QWidget()
        box_w.setStyleSheet("background: transparent;")
        box_l = QVBoxLayout(box_w)
        box_l.setContentsMargins(10, 10, 10, 10)
        box_l.setSpacing(6)
        for pname in hidden:
            cb = QCheckBox(pname)
            cb.setChecked(True)
            cb.setStyleSheet("QCheckBox { color: #f8fafc; font-size: 12px; spacing: 8px; }")
            box_l.addWidget(cb)
            checks.append((pname, cb))
        box_l.addStretch()
        scroll.setWidget(box_w)
        lay.addWidget(scroll, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.setFixedHeight(30)
        btn_cancel.setStyleSheet("QPushButton { background-color: #293244; color: #e2e8f0; border: 1px solid #3b475e; border-radius: 5px; padding: 0px 14px; font-weight: 600; }")
        btn_cancel.clicked.connect(dlg.reject)
        btn_row.addWidget(btn_cancel)

        btn_restore = QPushButton("Restore Selected")
        btn_restore.setFixedHeight(30)
        btn_restore.setStyleSheet("QPushButton { background-color: #0284c7; color: #ffffff; border: none; border-radius: 5px; padding: 0px 14px; font-weight: 600; } QPushButton:hover { background-color: #0369a1; }")
        btn_restore.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_restore)
        lay.addLayout(btn_row)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        selected = [p for p, cb in checks if cb.isChecked()]
        if not selected:
            return

        remote_projects = (self.studio_remote_cache or {}).get("projects") or {}
        existing_low = {
            (p.get("name") or "").lower()
            for p in self.projects_data
            if isinstance(p, dict) and p.get("_type") != "user_config"
        }
        restored_cnt = 0
        for pname in selected:
            self._unhide_studio_project(pname, cur_sid)
            if pname.lower() not in existing_low:
                r_key = next((k for k in remote_projects.keys() if str(k).lower() == pname.lower()), None)
                pinfo = remote_projects.get(r_key) if r_key else {}
                p_created = ((pinfo or {}).get("created_at") or "")[:16].replace("T", " ")
                self.projects_data.append({
                    "name": r_key or pname,
                    "path": "",
                    "studio_assigned": True,
                    "studio_name": cur_sname,
                    "studio_id": cur_sid,
                    "created_at": p_created,
                })
                existing_low.add(pname.lower())
            restored_cnt += 1

        self.save_json(PROJECTS_FILE, self.projects_data)
        self.refresh_projects_combo()
        self.refresh_projects_panel()
        self.refresh_assignments_panel()
        self.status_label.setText(f"Restored {restored_cnt} hidden studio project(s).")
        self.status_label.setStyleSheet("color: #4CAF50;")

    def _record_recent_studio(self, cfg):
        sid = (cfg.get("studio_id") or "").strip()
        if not cfg.get("configured") or not sid:
            return
        recent = list(self.ui_settings.get("recent_studios") or [])
        recent = [r for r in recent if isinstance(r, dict) and r.get("studio_id") != sid]
        is_local = studio_config.is_local_studio(cfg)
        recent.insert(0, {
            "studio_id": sid,
            "studio_name": cfg.get("studio_name") or sid,
            "studio_mode": "local" if is_local else "cloud",
            "local_studio_path": studio_config.get_local_studio_path(cfg) if is_local else "",
            "studio_key": cfg.get("studio_key") or "",
            "webapp_url": cfg.get("webapp_url") or "",
            "gdrive_folder_id": cfg.get("gdrive_folder_id") or cfg.get("gdrive_folder_link") or "",
            "role": cfg.get("role") or "artist",
            "username": cfg.get("username") or self.locked_username,
            "last_connected": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
        self.ui_settings["recent_studios"] = recent[:8]
        self.save_ui_settings()

    def refresh_recent_studios_panel(self):
        if not hasattr(self, "recent_studios_layout"):
            return
        self._clear_layout(self.recent_studios_layout)
        recent = [r for r in (self.ui_settings.get("recent_studios") or []) if isinstance(r, dict)]
        cur_sid = (self.studio_cfg or {}).get("studio_id") if (self.studio_cfg or {}).get("configured") else ""
        if not recent:
            empty = QLabel("No recent studios connected yet. Click 'Switch / Connect Studio' above to connect.")
            empty.setStyleSheet("color: #64748b; font-size: 12px; padding: 10px; border: none;")
            self.recent_studios_layout.addWidget(empty)
            self.recent_studios_layout.addStretch()
            return

        for rec in recent:
            sid = rec.get("studio_id") or ""
            sname = rec.get("studio_name") or sid
            uname = rec.get("username") or self.locked_username
            role_txt = "Admin" if rec.get("role") == "admin" else "Artist"
            last_dt = rec.get("last_connected") or ""
            is_active = bool(cur_sid and cur_sid == sid)

            row = QFrame()
            row.setStyleSheet("QFrame { background-color: #202735; border: 1px solid #2e384b; border-radius: 8px; }")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(14, 10, 14, 10)
            rl.setSpacing(10)

            col = QVBoxLayout()
            col.setSpacing(3)
            top = QHBoxLayout()
            top.setSpacing(8)
            lbl = QLabel(f"{sname}")
            lbl.setStyleSheet("color: #f8fafc; font-size: 13px; font-weight: bold; border: none;")
            top.addWidget(lbl)
            if studio_config.is_local_studio(rec):
                loc_b = QLabel("Local LAN")
                loc_b.setStyleSheet("background-color: #1e3a5f; color: #7dd3fc; font-size: 10px; font-weight: bold; padding: 2px 7px; border-radius: 4px; border: none;")
                top.addWidget(loc_b)
            if is_active:
                act = QLabel("Connected")
                act.setStyleSheet("background-color: #14532d; color: #86efac; font-size: 10px; font-weight: bold; padding: 2px 7px; border-radius: 4px; border: none;")
                top.addWidget(act)
            top.addStretch()
            col.addLayout(top)

            sub = QLabel(f"ID: {sid}   •   User: {uname} ({role_txt})   •   Last: {last_dt}")
            sub.setStyleSheet("color: #94a3b8; font-size: 11px; border: none;")
            col.addWidget(sub)
            rl.addLayout(col, stretch=1)

            if not is_active:
                qbtn = QPushButton("Quick Connect")
                qbtn.setFixedHeight(28)
                qbtn.setCursor(Qt.CursorShape.PointingHandCursor)
                qbtn.setStyleSheet("QPushButton { background-color: #0b84f3; color: #ffffff; border: none; border-radius: 5px; padding: 0px 12px; font-size: 11px; font-weight: bold; } QPushButton:hover { background-color: #1f93ff; }")
                qbtn.clicked.connect(lambda _=False, r=rec: self._quick_connect_studio(r))
                rl.addWidget(qbtn)

            rbtn = QPushButton("Remove")
            rbtn.setFixedHeight(28)
            rbtn.setCursor(Qt.CursorShape.PointingHandCursor)
            rbtn.setStyleSheet("QPushButton { background-color: #3f1d24; color: #fca5a5; border: 1px solid #7f1d1d; border-radius: 5px; padding: 0px 10px; font-size: 11px; font-weight: 600; } QPushButton:hover { background-color: #dc2626; color: #ffffff; }")
            rbtn.clicked.connect(lambda _=False, s=sid, n=sname: self._remove_recent_studio(s, n))
            rl.addWidget(rbtn)

            self.recent_studios_layout.addWidget(row)
        self.recent_studios_layout.addStretch()

    def _remove_recent_studio(self, sid, sname):
        recent = list(self.ui_settings.get("recent_studios") or [])
        self.ui_settings["recent_studios"] = [
            r for r in recent if not (isinstance(r, dict) and r.get("studio_id") == sid)
        ]
        self.save_ui_settings()
        self.refresh_recent_studios_panel()
        self.status_label.setText(f"Removed '{sname}' from recent studios.")
        self.status_label.setStyleSheet("color: #94a3b8;")

    def _quick_connect_studio(self, rec):
        wurl = (rec.get("webapp_url") or "").strip()
        fid = (rec.get("gdrive_folder_id") or "").strip()
        skey = (rec.get("studio_key") or "").strip()
        if (not wurl or not fid) and skey:
            try:
                dec = studio_config.decode_studio_key(skey)
                if isinstance(dec, dict):
                    wurl = wurl or (dec.get("webapp_url") or "").strip()
                    fid = fid or (dec.get("gdrive_folder_id") or "").strip()
            except Exception:
                pass

        is_rec_local = studio_config.is_local_studio(rec, webapp_url=wurl, folder_id=fid)
        pre_cfg = {
            "configured": bool(wurl and fid),
            "mode": "studio",
            "studio_mode": "local" if is_rec_local else "cloud",
            "local_studio_path": (rec.get("local_studio_path") or fid) if is_rec_local else "",
            "studio_id": rec.get("studio_id") or "",
            "studio_name": rec.get("studio_name") or "",
            "studio_key": skey,
            "webapp_url": wurl,
            "gdrive_folder_id": fid,
            "username": rec.get("username") or self.locked_username,
        }
        if wurl and fid:
            dlg = StudioLoginDialog(pre_cfg, reason="", parent=self)
            if dlg.exec() and dlg.authenticated_user:
                self.studio_cfg = dlg.studio_cfg
            else:
                return
        else:
            lic_key = ""
            dlg = StudioConnectDialog(
                current_cfg=pre_cfg,
                default_user=rec.get("username") or self.locked_username,
                license_key=lic_key,
                parent=self,
            )
            if dlg.exec() and dlg.result_cfg:
                self.studio_cfg = dlg.result_cfg
            else:
                return

        self.is_studio_admin = (self.studio_cfg.get("role") == "admin")
        new_user = (self.studio_cfg.get("username") or "").strip()
        if new_user:
            self.locked_username = new_user
            self.set_username(new_user)
            self.user_input.setText(new_user)
            os.environ["VFX_USER"] = new_user
        self.refresh_projects_combo()
        self.update_studio_banner()
        if not hasattr(self, "studio_timer"):
            self.studio_timer = QTimer(self)
            self.studio_timer.timeout.connect(self.sync_studio_state_async)
        self.studio_timer.start(45 * 1000)
        self._prompted_unmapped_projects.clear()
        self.sync_studio_state_async()
        self._on_studio_session_started()
        self.status_label.setText(f"Connected to Studio '{self.studio_cfg.get('studio_name')}' as {self.locked_username}!")
        self.status_label.setStyleSheet("color: #4CAF50;")

    def _load_tracker_due_dates(self, proj_path):
        due_map = {}
        if not proj_path or not os.path.isdir(proj_path):
            return due_map
        tf = os.path.join(proj_path, ".projectconfig", "tracker.json")
        if not os.path.isfile(tf):
            return due_map
        try:
            with open(tf, "r", encoding="utf-8") as f:
                db = json.load(f)
            if isinstance(db, dict):
                for seq_name, shots in db.items():
                    if not isinstance(shots, dict):
                        continue
                    for shot_name, rec in shots.items():
                        if isinstance(rec, dict) and rec.get("due_date"):
                            due_map[f"{seq_name}/{shot_name}".lower()] = str(rec.get("due_date"))
                            due_map[shot_name.lower()] = str(rec.get("due_date"))
        except Exception:
            pass
        return due_map

    def refresh_assignments_from_cloud(self):
        if not self.studio_cfg.get("configured"):
            self.refresh_assignments_panel()
            return
        self.status_label.setText("Refreshing Studio assignments...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()
        try:
            fresh = studio_config.fetch_remote_studio_config(
                webapp_url=self.studio_cfg.get("webapp_url"),
                folder_id=self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link"),
                timeout=15,
            )
            if isinstance(fresh, dict) and fresh.get("studio_id"):
                self.studio_remote_cache = fresh
                self._apply_remote_studio_state(fresh)
        except Exception:
            pass
        self.refresh_assignments_panel()
        self.status_label.setText("Assignments refreshed.")
        self.status_label.setStyleSheet("color: #4CAF50;")

    def _mark_assignments_seen(self):
        unseen = getattr(self, "_unseen_assignments", None)
        if not isinstance(unseen, dict):
            return
        seen_key = unseen.get("seen_key")
        if not seen_key:
            return
        seen_map = dict(self.ui_settings.get("seen_assignments_by_studio") or {})
        seen_map[seen_key] = {
            "projects": sorted(set(unseen.get("all_projects") or [])),
            "shots": sorted(set(unseen.get("all_shots") or [])),
        }
        self.ui_settings["seen_assignments_by_studio"] = seen_map
        self.save_ui_settings()
        if hasattr(self, "_nav_buttons") and len(self._nav_buttons) > 3:
            self._nav_buttons[3].setText("  Assignments")

    def refresh_assignments_panel(self):
        if not hasattr(self, "assignments_list_layout"):
            return
        self._clear_layout(self.assignments_list_layout)
        if not (self.studio_cfg or {}).get("configured"):
            msg = QLabel("Connect to a Studio to view new project and shot assignments.")
            msg.setStyleSheet("color: #64748b; font-size: 12px; padding: 12px; border: none;")
            self.assignments_list_layout.addWidget(msg)
            self.assignments_list_layout.addStretch()
            return

        sname = (self.studio_cfg.get("studio_name") or "Studio").strip()
        unseen = getattr(self, "_unseen_assignments", None) or {}
        new_projs = set(unseen.get("projects") or [])
        new_shots = list(unseen.get("shots") or [])

        remote = self.studio_remote_cache or {}
        remote_projects = remote.get("projects") or {}

        local_paths = {
            (p.get("name") or "").lower(): (p.get("path") or "")
            for p in self.projects_data
            if isinstance(p, dict) and p.get("_type") != "user_config"
        }

        cards_added = 0
        merged_due = {}
        for pname, pinfo in remote_projects.items():
            if not isinstance(pinfo, dict):
                continue
            lp = local_paths.get(pname.lower(), "")
            merged_due.update(self._load_tracker_due_dates(lp))
            if pname not in new_projs:
                continue

            card = QFrame()
            card.setStyleSheet("QFrame { background-color: #202735; border: 1px solid #2e384b; border-radius: 8px; }")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 10, 14, 10)
            cl.setSpacing(4)

            hdr = QHBoxLayout()
            p_lbl = QLabel(f"New Project Assigned: {pname}")
            p_lbl.setStyleSheet("color: #f8fafc; font-size: 13px; font-weight: bold; border: none;")
            hdr.addWidget(p_lbl)
            st_badge = QLabel(f"Studio: {sname}")
            st_badge.setStyleSheet("background-color: #134e8a; color: #bae6fd; font-size: 10px; font-weight: bold; padding: 2px 7px; border-radius: 4px; border: none;")
            hdr.addWidget(st_badge)
            hdr.addStretch()
            cl.addLayout(hdr)

            path_txt = f"Local Folder: {lp}" if (lp and os.path.isdir(lp)) else "Local Folder: Not set yet (click 'Set Local Project Folders')"
            p_sub = QLabel(path_txt)
            p_sub.setStyleSheet("color: #94a3b8; font-size: 11px; border: none;")
            cl.addWidget(p_sub)
            self.assignments_list_layout.addWidget(card)
            cards_added += 1

        for sh in new_shots:
            sh_str = str(sh)
            due_str = merged_due.get(sh_str.lower(), "")
            card = QFrame()
            card.setStyleSheet("QFrame { background-color: #202735; border: 1px solid #2e384b; border-radius: 8px; }")
            cl = QHBoxLayout(card)
            cl.setContentsMargins(14, 10, 14, 10)
            cl.setSpacing(10)

            s_lbl = QLabel(f"New Shot Assigned: {sh_str}")
            s_lbl.setStyleSheet("color: #f8fafc; font-size: 12px; font-weight: bold; border: none;")
            cl.addWidget(s_lbl)

            st_badge = QLabel(f"Studio: {sname}")
            st_badge.setStyleSheet("background-color: #134e8a; color: #bae6fd; font-size: 10px; font-weight: bold; padding: 2px 7px; border-radius: 4px; border: none;")
            cl.addWidget(st_badge)
            cl.addStretch()

            due_lbl = QLabel(f"Due: {due_str}" if due_str else "Due: Not set")
            due_lbl.setStyleSheet(f"color: {'#fbbf24' if due_str else '#64748b'}; font-size: 11px; font-weight: 600; border: none;")
            cl.addWidget(due_lbl)
            self.assignments_list_layout.addWidget(card)
            cards_added += 1

        if cards_added == 0:
            empty = QLabel("No new assignments. Previously seen assignments are in your Projects tab.")
            empty.setStyleSheet("color: #64748b; font-size: 12px; padding: 12px; border: none;")
            self.assignments_list_layout.addWidget(empty)
        self.assignments_list_layout.addStretch()

    def _admin_copy_studio_key(self):
        skey = (self.studio_cfg or {}).get("studio_key") or ""
        if not skey and (self.studio_cfg or {}).get("configured"):
            skey = studio_config.encode_studio_key(
                self.studio_cfg.get("studio_id", ""),
                self.studio_cfg.get("studio_name", ""),
                self.studio_cfg.get("webapp_url", ""),
                self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link") or "",
            )
        if not skey:
            QMessageBox.information(self, "Studio Key", "No Studio Key available.")
            return
        QApplication.clipboard().setText(skey)
        self.status_label.setText("Copied Studio Key to clipboard!")
        self.status_label.setStyleSheet("color: #38bdf8;")

    def _admin_refresh_from_cloud(self):
        if not (self.studio_cfg or {}).get("configured") or not self.is_studio_admin:
            return
        is_local = studio_config.is_local_studio(self.studio_cfg)
        self.status_label.setText("Refreshing Studio Admin data from Local Studio..." if is_local else "Refreshing Studio Admin data from cloud...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()
        try:
            fresh = studio_config.fetch_remote_studio_config(
                webapp_url=self.studio_cfg.get("webapp_url"),
                folder_id=self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link"),
                timeout=20,
            )
            if isinstance(fresh, dict) and fresh.get("studio_id"):
                self.studio_remote_cache = fresh
                self._apply_remote_studio_state(fresh)
                self.refresh_admin_panel()
                self.status_label.setText("Admin data refreshed from Local Studio." if is_local else "Admin data refreshed from cloud.")
                self.status_label.setStyleSheet("color: #4CAF50;")
        except Exception as e:
            QMessageBox.warning(self, "Studio Refresh Error", f"Could not refresh Studio data:\n{e}")
            self.status_label.setText("Failed to refresh Admin data.")
            self.status_label.setStyleSheet("color: #F56C6C;")

    def _admin_reset_user_form(self):
        self._admin_editing_username = None
        self.admin_form_title.setText("Create New User")
        self.admin_u_username.setText("")
        self.admin_u_username.setReadOnly(False)
        self.admin_u_display.setText("")
        self.admin_u_dept.setCurrentIndex(0)
        self.admin_u_pin.setText("")
        self.admin_u_is_admin.setChecked(False)
        for pkey, cb in self.admin_perm_checks.items():
            cb.setChecked(pkey in ("read_note_history", "reply_notes"))
        for cb in self.admin_folder_checks.values():
            cb.setChecked(False)

    def _admin_load_user_into_form(self, uname, rec):
        self._admin_editing_username = uname
        self.admin_form_title.setText(f"Edit User: {uname}")
        self.admin_u_username.setText(uname)
        self.admin_u_username.setReadOnly(True)
        self.admin_u_display.setText(rec.get("display_name") or uname)
        dept = rec.get("department") or "FX"
        idx = self.admin_u_dept.findText(dept)
        if idx >= 0:
            self.admin_u_dept.setCurrentIndex(idx)
        self.admin_u_pin.setText("")
        self.admin_u_is_admin.setChecked(bool(rec.get("is_admin")))
        perms = rec.get("permissions") or {}
        for pkey, cb in self.admin_perm_checks.items():
            cb.setChecked(bool(perms.get(pkey, pkey in ("read_note_history", "reply_notes"))))
        sf = set(rec.get("sync_folders") or [])
        for fname, cb in self.admin_folder_checks.items():
            cb.setChecked(fname in sf)

    def _sync_tracker_users_for_mapped_projects(self, studio_users):
        """Propagates Studio users & permissions to local/cloud tracker_users.json for mapped Studio projects."""
        t_users = {}
        for uname, urec in (studio_users or {}).items():
            if not isinstance(urec, dict) or urec.get("removed"):
                continue
            t_users[uname] = {
                "username": uname,
                "display_name": urec.get("display_name") or uname,
                "department": urec.get("department") or "FX",
                "is_admin": bool(urec.get("is_admin")),
                "pin_hash": urec.get("pin_hash") or "",
                "permissions": dict(urec.get("permissions") or {}),
                "sync_folders": list(urec.get("sync_folders") or []),
                "sync_keywords": list(urec.get("sync_keywords") or []),
            }
        payload = {"users": t_users}
        wurl = (self.studio_cfg or {}).get("webapp_url", "").strip()
        fid = studio_config.extract_gdrive_folder_id((self.studio_cfg or {}).get("gdrive_folder_id") or (self.studio_cfg or {}).get("gdrive_folder_link") or "")
        for p in self.projects_data:
            if not isinstance(p, dict) or p.get("_type") == "user_config":
                continue
            pp = (p.get("path") or "").strip()
            if pp and os.path.isdir(pp):
                tf = os.path.join(pp, ".projectconfig", "tracker_users.json")
                try:
                    os.makedirs(os.path.dirname(tf), exist_ok=True)
                    with open(tf, "w", encoding="utf-8") as f:
                        json.dump(payload, f, indent=2)
                except Exception:
                    pass
        if wurl and fid:
            # Write tracker_users.json ONLY into each project's own Drive folder (Projects/<ProjectName>/.projectconfig),
            # never into the Studio root folder.
            remote_projs = (self.studio_remote_cache or {}).get("projects") or {}
            proj_fids = []
            if isinstance(remote_projs, dict):
                for _pname, _pinfo in remote_projs.items():
                    if not isinstance(_pinfo, dict):
                        continue
                    pfid = studio_config.extract_gdrive_folder_id(_pinfo.get("gdrive_folder_id") or "")
                    if pfid and pfid != fid and pfid not in proj_fids:
                        proj_fids.append(pfid)

            def _push_users_to_projects():
                for pfid in proj_fids:
                    try:
                        studio_config.studio_cloud_request(
                            "write_json",
                            {"file": "tracker_users.json", "data": payload},
                            webapp_url=wurl,
                            folder_id=pfid,
                            timeout=20,
                        )
                    except Exception:
                        pass

            if proj_fids:
                threading.Thread(target=_push_users_to_projects, daemon=True).start()

    def _admin_save_user(self):
        if not self.is_studio_admin or not (self.studio_cfg or {}).get("configured"):
            return
        uname = (self.admin_u_username.text() or "").strip()
        if not uname:
            QMessageBox.warning(self, "Invalid Username", "Username cannot be empty.")
            return
        dname = (self.admin_u_display.text() or "").strip() or uname
        dept = self.admin_u_dept.currentText()
        pin = (self.admin_u_pin.text() or "").strip()
        is_adm = self.admin_u_is_admin.isChecked()
        perms = {k: (True if is_adm else cb.isChecked()) for k, cb in self.admin_perm_checks.items()}
        sync_folders = [fname for fname, cb in self.admin_folder_checks.items() if cb.isChecked()]

        wurl = self.studio_cfg.get("webapp_url")
        fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link")
        self.status_label.setText(f"Saving user '{uname}' to Studio...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()
        try:
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            users = dict(remote.get("users") or {})
            existing = users.get(uname) if isinstance(users.get(uname), dict) else {}
            pin_hash = studio_config.hash_pin(pin) if pin else (existing.get("pin_hash") or "")
            users[uname] = {
                "username": uname,
                "display_name": dname,
                "department": dept,
                "is_admin": is_adm,
                "pin_hash": pin_hash,
                "permissions": perms,
                "sync_folders": sync_folders,
                "sync_keywords": existing.get("sync_keywords") or [],
                "assigned_shots": existing.get("assigned_shots") or [],
                "removed": False,
            }
            remote["users"] = users
            studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
            self.studio_remote_cache = remote
            self._sync_tracker_users_for_mapped_projects(users)
            self.refresh_admin_panel()
            self._admin_reset_user_form()
            self.status_label.setText(f"Saved Studio user '{uname}'!")
            self.status_label.setStyleSheet("color: #4CAF50;")
        except Exception as e:
            QMessageBox.warning(self, "Save User Error", f"Could not save user '{uname}':\n{e}")
            self.status_label.setText("Failed to save user.")
            self.status_label.setStyleSheet("color: #F56C6C;")

    def _admin_delete_user(self, uname):
        if not self.is_studio_admin or uname.lower() == self.locked_username.lower():
            QMessageBox.warning(self, "Cannot Delete", "You cannot delete the currently signed-in Admin user.")
            return
        if QMessageBox.question(self, "Delete Studio User", f"Remove user '{uname}' from Studio?\nThey will be logged out on next sync.", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        wurl = self.studio_cfg.get("webapp_url")
        fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link")
        try:
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            users = dict(remote.get("users") or {})
            if uname in users and isinstance(users[uname], dict):
                users[uname]["removed"] = True
            remote["users"] = users
            studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
            self.studio_remote_cache = remote
            self._sync_tracker_users_for_mapped_projects(users)
            self.refresh_admin_panel()
            self.status_label.setText(f"Removed user '{uname}' from Studio.")
            self.status_label.setStyleSheet("color: #f59e0b;")
        except Exception as e:
            QMessageBox.warning(self, "Delete User Error", f"Could not remove user '{uname}':\n{e}")

    def _admin_save_project_restrictions(self):
        if not self.is_studio_admin or not (self.studio_cfg or {}).get("configured"):
            return
        checks_by_proj = getattr(self, "_admin_proj_user_checks", {})
        wurl = self.studio_cfg.get("webapp_url")
        fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link")
        self.status_label.setText("Saving project restrictions to Studio...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()
        try:
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            projects = dict(remote.get("projects") or {})
            for pname, u_checks in checks_by_proj.items():
                if pname in projects and isinstance(projects[pname], dict):
                    projects[pname]["assigned_users"] = [u for u, cb in u_checks.items() if cb.isChecked()]
            remote["projects"] = projects
            studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
            self.studio_remote_cache = remote
            self.refresh_admin_panel()
            self.status_label.setText("Saved project access restrictions!")
            self.status_label.setStyleSheet("color: #4CAF50;")
        except Exception as e:
            QMessageBox.warning(self, "Save Restrictions Error", f"Could not save project restrictions:\n{e}")
            self.status_label.setText("Failed to save project restrictions.")
            self.status_label.setStyleSheet("color: #F56C6C;")

    def refresh_admin_panel(self):
        if not hasattr(self, "admin_users_layout"):
            return
        self._clear_layout(self.admin_users_layout)
        self._clear_layout(self.admin_proj_restrict_layout)
        self._admin_proj_user_checks = {}

        remote = self.studio_remote_cache or {}
        users = remote.get("users") or {}
        active_users = {k: v for k, v in users.items() if isinstance(v, dict) and not v.get("removed")}

        if not active_users:
            empty_u = QLabel("No Studio users loaded yet. Click 'Refresh Cloud' above.")
            empty_u.setStyleSheet("color: #64748b; font-size: 12px; padding: 10px;")
            self.admin_users_layout.addWidget(empty_u)
        else:
            for uname, urec in active_users.items():
                card = QFrame()
                card.setStyleSheet("QFrame { background-color: #202735; border: 1px solid #2e384b; border-radius: 8px; }")
                cl = QVBoxLayout(card)
                cl.setContentsMargins(12, 8, 12, 8)
                cl.setSpacing(4)

                top = QHBoxLayout()
                dname = urec.get("display_name") or uname
                dept = urec.get("department") or "FX"
                lbl = QLabel(f"{dname} (@{uname})")
                lbl.setStyleSheet("color: #f8fafc; font-size: 12px; font-weight: bold; border: none;")
                top.addWidget(lbl)

                dept_b = QLabel("ADMIN" if urec.get("is_admin") else dept)
                dept_b.setStyleSheet(f"background-color: {'#5b21b6' if urec.get('is_admin') else '#134e8a'}; color: #ffffff; font-size: 10px; font-weight: bold; padding: 1px 6px; border-radius: 4px; border: none;")
                top.addWidget(dept_b)
                top.addStretch()

                ebtn = QPushButton("Edit")
                ebtn.setFixedHeight(22)
                ebtn.setStyleSheet("background-color: #293244; color: #e2e8f0; border: 1px solid #3b475e; border-radius: 4px; padding: 0px 8px; font-size: 10px;")
                ebtn.clicked.connect(lambda _=False, u=uname, r=urec: self._admin_load_user_into_form(u, r))
                top.addWidget(ebtn)

                if uname.lower() != self.locked_username.lower():
                    dbtn = QPushButton("Del")
                    dbtn.setFixedHeight(22)
                    dbtn.setStyleSheet("background-color: #7f1d1d; color: #fecaca; border: none; border-radius: 4px; padding: 0px 8px; font-size: 10px;")
                    dbtn.clicked.connect(lambda _=False, u=uname: self._admin_delete_user(u))
                    top.addWidget(dbtn)
                cl.addLayout(top)

                sf = urec.get("sync_folders") or []
                scope_txt = "Sync Scope: " + (", ".join(sf) if sf else ("All Shot Folders" if urec.get("is_admin") else "None selected"))
                sub = QLabel(scope_txt)
                sub.setWordWrap(True)
                sub.setStyleSheet("color: #94a3b8; font-size: 10px; border: none;")
                cl.addWidget(sub)
                self.admin_users_layout.addWidget(card)
        self.admin_users_layout.addStretch()

        # Project Restrictions cards
        projects = remote.get("projects") or {}
        if not projects:
            empty_p = QLabel("No Studio projects found in cloud config.")
            empty_p.setStyleSheet("color: #64748b; font-size: 12px; padding: 10px;")
            self.admin_proj_restrict_layout.addWidget(empty_p)
        else:
            for pname, pinfo in projects.items():
                if not isinstance(pinfo, dict):
                    continue
                assigned = set(str(u).lower() for u in (pinfo.get("assigned_users") or []))
                pcard = QFrame()
                pcard.setStyleSheet("QFrame { background-color: #202735; border: 1px solid #2e384b; border-radius: 8px; }")
                pl = QVBoxLayout(pcard)
                pl.setContentsMargins(14, 10, 14, 10)
                pl.setSpacing(6)

                ph = QLabel(f"Project: {pname}")
                ph.setStyleSheet("color: #f8fafc; font-size: 13px; font-weight: bold; border: none;")
                pl.addWidget(ph)

                ugrid = QGridLayout()
                ugrid.setSpacing(6)
                self._admin_proj_user_checks[pname] = {}
                for ui, (uname, urec) in enumerate(active_users.items()):
                    cb = QCheckBox(f"{urec.get('display_name') or uname} (@{uname})")
                    cb.setStyleSheet("color: #cbd5e1; font-size: 11px;")
                    cb.setChecked(uname.lower() in assigned)
                    self._admin_proj_user_checks[pname][uname] = cb
                    ugrid.addWidget(cb, ui // 3, ui % 3)
                pl.addLayout(ugrid)
                self.admin_proj_restrict_layout.addWidget(pcard)
        self.admin_proj_restrict_layout.addStretch()

    def generate_project_structure(self, proj_data):
        try:
            os.makedirs(proj_data["path"], exist_ok=True)

            for seq_name, shots_list in proj_data["sequences"].items():
                seq_path = os.path.join(proj_data["path"], seq_name)
                os.makedirs(seq_path, exist_ok=True)
                os.makedirs(os.path.join(seq_path, "sequence_ref_edit"), exist_ok=True)

                for shot in shots_list:
                    shot_path = os.path.join(seq_path, shot)
                    os.makedirs(shot_path, exist_ok=True)

                    subfolders = [
                        os.path.join("Houdini", "fbook"),
                        os.path.join("nuke", "render", "mov"),
                        os.path.join("nuke", "render", "exr"),
                        "cam", "alembic", "usd", "plate",
                        "plate_mov", "texture", "mic", "roto", "ref"
                    ]
                    for folder in subfolders:
                        os.makedirs(os.path.join(shot_path, folder), exist_ok=True)

            info_file = os.path.join(proj_data["path"], "project_info.json")
            save_info = {k: v for k, v in proj_data.items() if k != "frame_ranges"}
            studio_config.write_json_safe(info_file, save_info, indent=4, hide=True)

            self._ensure_project_storage_config(proj_data.get("name", ""), proj_data["path"])
            frame_ranges = proj_data.get("frame_ranges") or {}
            if frame_ranges:
                self._sync_project_frame_ranges_to_tracker(proj_data["path"], frame_ranges)
            studio_config.hide_project_internal_items(proj_data["path"])
            return True
        except Exception as e:
            QMessageBox.critical(self, "Directory Error", f"Could not build structure:\n{e}")
            return False

    def _sync_project_frame_ranges_to_tracker(self, proj_path, frame_ranges):
        """Writes imported/generated shot frame ranges into .projectconfig/tracker.json and Google Drive if configured."""
        cfg_dir = os.path.join(proj_path, ".projectconfig")
        os.makedirs(cfg_dir, exist_ok=True)
        studio_config.hide_path_windows(cfg_dir)
        tracker_file = os.path.join(cfg_dir, "tracker.json")
        db = {}
        if os.path.isfile(tracker_file):
            try:
                with open(tracker_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    db = loaded
            except Exception:
                db = {}

        for seq_name, shots_map in (frame_ranges or {}).items():
            if not isinstance(shots_map, dict):
                continue
            seq_db = db.setdefault(seq_name, {})
            for shot_name, f_pair in shots_map.items():
                if not (isinstance(f_pair, (list, tuple)) and len(f_pair) == 2):
                    continue
                fs, fe = int(f_pair[0]), int(f_pair[1])
                rec = seq_db.get(shot_name) if isinstance(seq_db.get(shot_name), dict) else {}
                rec.setdefault("status", "Not Started")
                rec.setdefault("assigned_to", "")
                rec.setdefault("departments", {})
                rec.setdefault("notes", "")
                rec["frame_start"] = fs
                rec["frame_end"] = fe
                seq_db[shot_name] = rec

        with open(tracker_file, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2)

        storage_file = os.path.join(cfg_dir, "storage_config.json")
        if os.path.isfile(storage_file):
            try:
                with open(storage_file, "r", encoding="utf-8") as f:
                    scfg = json.load(f)
                if isinstance(scfg, dict) and scfg.get("mode") in ("gdrive", "gdrive_link"):
                    wurl = (scfg.get("webapp_url") or "").strip()
                    fid = studio_config.extract_gdrive_folder_id(scfg.get("gdrive_folder_link") or scfg.get("gdrive_folder_id") or "")
                    pname = (scfg.get("project_name") or os.path.basename(os.path.abspath(proj_path))).strip()
                    tfile = studio_config.get_project_tracker_filename(pname)
                    if wurl and fid:
                        studio_root_fid = studio_config.extract_gdrive_folder_id(
                            (self.studio_cfg or {}).get("gdrive_folder_id") or (self.studio_cfg or {}).get("gdrive_folder_link") or ""
                        )

                        def _push_frame_ranges():
                            target_fid = fid
                            # Never write project .projectconfig into the Studio root folder — resolve Projects/<pname> first
                            if studio_root_fid and target_fid == studio_root_fid and pname:
                                resolved_fid = studio_config.try_ensure_project_gdrive_folder(
                                    pname, webapp_url=wurl, folder_id=studio_root_fid
                                )
                                if resolved_fid and resolved_fid != studio_root_fid:
                                    target_fid = resolved_fid
                                else:
                                    return
                            studio_config.studio_cloud_request(
                                "write_json",
                                {"file": tfile, "data": db},
                                webapp_url=wurl,
                                folder_id=target_fid,
                                timeout=20,
                            )

                        threading.Thread(target=_push_frame_ranges, daemon=True).start()
            except Exception:
                pass

    def add_new_project(self):
        if self.studio_cfg.get("configured") and not self.is_studio_admin:
            QMessageBox.warning(self, "Admin Only", "Only a Studio Admin can create new Studio projects.")
            return

        dialog = ProjectDialog(mode="new", parent=self)
        if dialog.exec():
            new_proj = dialog.get_data()
            if new_proj["name"] and new_proj["path"]:
                if self.generate_project_structure(new_proj):
                    save_data = {
                        "name": new_proj["name"],
                        "path": new_proj["path"],
                        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                    }
                    if self.studio_cfg.get("configured"):
                        save_data["studio_assigned"] = True
                        save_data["studio_name"] = self.studio_cfg.get("studio_name") or ""
                        save_data["studio_id"] = self.studio_cfg.get("studio_id") or ""
                    self.projects_data = [p for p in self.projects_data if p.get("path") != new_proj["path"]]
                    self.projects_data.append(save_data)
                    self.save_json(PROJECTS_FILE, self.projects_data)
                    self.refresh_projects_combo()

                    index = self.proj_combo.findText(new_proj["name"])
                    if index >= 0:
                        self.proj_combo.setCurrentIndex(index)

                    # Register new project in Google Drive Studio config when Admin creates it
                    if self.studio_cfg.get("configured") and self.is_studio_admin:
                        threading.Thread(
                            target=self._register_project_in_studio_cloud,
                            args=(new_proj["name"], new_proj.get("sequences", {}), new_proj.get("path", "")),
                            daemon=True,
                        ).start()

                    self.status_label.setText(f"Project '{new_proj['name']}' created!")
                    self.status_label.setStyleSheet("color: #4CAF50;")
            else:
                QMessageBox.warning(self, "Invalid Data", "Project Name and Base Directory are required!")

    def _register_project_in_studio_cloud(self, proj_name, sequences, proj_path=""):
        try:
            wurl = self.studio_cfg.get("webapp_url")
            fid = self.studio_cfg.get("gdrive_folder_id") or self.studio_cfg.get("gdrive_folder_link")
            studio_config.ensure_studio_drive_layout(webapp_url=wurl, folder_id=fid, timeout=20)
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
            proj_fid = studio_config.try_ensure_project_gdrive_folder(proj_name, webapp_url=wurl, folder_id=fid)
            projects = dict(remote.get("projects") or {}) if isinstance(remote.get("projects"), dict) else {}
            existing = projects.get(proj_name) if isinstance(projects.get(proj_name), dict) else {}
            final_proj_fid = proj_fid or existing.get("gdrive_folder_id") or fid
            projects[proj_name] = {
                "name": proj_name,
                "gdrive_folder_id": final_proj_fid,
                "sequences": sequences or existing.get("sequences") or {},
                "assigned_users": existing.get("assigned_users") or [self.locked_username],
                "created_at": existing.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            remote["projects"] = projects
            studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
            self.studio_remote_cache = remote
            if proj_path and os.path.isdir(proj_path):
                self._ensure_project_storage_config(proj_name, proj_path)
        except Exception as e:
            print(f"Could not register project in Studio Cloud: {e}")

    def modify_active_project(self):
        if self.studio_cfg.get("configured") and not self.is_studio_admin:
            QMessageBox.warning(self, "Admin Only", "Only a Studio Admin can modify Studio projects.")
            return
        active_proj_path = self.proj_combo.currentData()
        active_proj_name = self.proj_combo.currentText()

        if not active_proj_path or not os.path.exists(active_proj_path):
            QMessageBox.warning(self, "No Project", "Please select a valid active project to modify.")
            return

        info_file = os.path.join(active_proj_path, "project_info.json")
        existing_data = {"name": active_proj_name, "path": active_proj_path, "sequences": {}}

        if os.path.exists(info_file):
            try:
                with open(info_file, 'r') as f:
                    existing_data = json.load(f)
            except Exception as e:
                print(f"Error reading local project_info.json: {e}")

        dialog = ProjectDialog(mode="modify", existing_data=existing_data, parent=self)
        if dialog.exec():
            updated_proj = dialog.get_data()

            if self.generate_project_structure(updated_proj):
                self.on_project_changed()
                self.status_label.setText(f"Project '{updated_proj['name']}' updated!")
                self.status_label.setStyleSheet("color: #4CAF50;")

    def launch_app(self, app_data):

        name = app_data["name"]
        exe_path = app_data["path"]

        proj_path = self.proj_combo.currentData()
        seq_name = self.seq_combo.currentData()
        shot_name = self.shot_combo.currentData()

        self.status_label.setText(f"Launching {name}...")
        self.status_label.setStyleSheet("color: #E6A23C;")
        QApplication.processEvents()

        if not os.path.exists(exe_path):
            self.status_label.setText(f"Error: {name} not found!")
            self.status_label.setStyleSheet("color: #F56C6C;")
            QMessageBox.warning(self, "Path Error", f"Could not find executable:\n{exe_path}\n\nClick the ⚙ button next to {name} to update its path.")
            return

        try:
            env = self.build_tool_env()
            cwd = proj_path if (proj_path and os.path.exists(proj_path)) else None
            cmd_args = [exe_path]
            exe_low = os.path.basename(exe_path).lower()
            name_low = name.lower()

            # Launch Nuke in NukeX mode (--nukex) unless explicitly configured for Studio/Hiero/Assist
            is_nuke_app = (
                not exe_low.endswith((".py", ".bat", ".cmd"))
                and (
                    bool(re.match(r"^nuke\d+(?:\.\d+)*(?:\.exe)?$", exe_low))
                    or ("nuke" in name_low and "nuke" in exe_low)
                )
                and not any(x in name_low for x in ("studio", "hiero", "assist"))
            )
            if is_nuke_app:
                cmd_args.append("--nukex")

            # Always launch Houdini GUI in Manual update mode (-n) so heavy shots don't auto-cook on open
            is_houdini_app = (
                not exe_low.endswith((".py", ".bat", ".cmd"))
                and (
                    exe_low in ("houdini", "houdini.exe", "houdinifx", "houdinifx.exe", "houdinicore", "houdinicore.exe", "hindie", "hindie.exe", "happrentice", "happrentice.exe")
                    or ("houdini" in name_low and "houdini" in exe_low and "hython" not in exe_low and "hrender" not in exe_low)
                )
            )
            if is_houdini_app:
                cmd_args.append("-n")

            if proj_path and seq_name and shot_name:
                shot_cwd = os.path.join(proj_path, seq_name, shot_name)
                if os.path.exists(shot_cwd):
                    cwd = shot_cwd

            # Inject pipe/nuke_tools into NUKE_PATH so Nuke loads menu.py and Jarvis Pipe tools automatically
            os.makedirs(NUKE_TOOLS_DIR, exist_ok=True)
            existing_nuke_path = env.get("NUKE_PATH", "")
            env["NUKE_PATH"] = f"{NUKE_TOOLS_DIR}{os.pathsep}{existing_nuke_path}" if existing_nuke_path else NUKE_TOOLS_DIR

            # Inject pipe/houdini_tools via Houdini Packages (HOUDINI_PACKAGE_DIR) instead of overriding HOUDINI_PATH,
            # so the user's Documents/houdiniXX.X/ (houdini.env, packages, config, otls, shelves, desktops, presets)
            # all load normally alongside the Jarvis Pipe toolset.
            os.makedirs(HOUDINI_TOOLS_DIR, exist_ok=True)
            h_pkg_dir = os.path.join(HOUDINI_TOOLS_DIR, "packages")
            os.makedirs(h_pkg_dir, exist_ok=True)
            h_pkg_json = os.path.join(h_pkg_dir, "jarvis_pipe.json")
            try:
                with open(h_pkg_json, "w", encoding="utf-8") as _pf:
                    json.dump(
                        {
                            "enable": True,
                            "path": "$HOUDINI_PACKAGE_PATH/..",
                            "env": [
                                {"JARVIS_HOUDINI_TOOLS": "$HOUDINI_PACKAGE_PATH/.."},
                                {"PYTHONPATH": {"value": "$HOUDINI_PACKAGE_PATH/..", "method": "prepend"}},
                            ],
                        },
                        _pf,
                        indent=2,
                    )
            except Exception:
                pass
            clean_h_tools = HOUDINI_TOOLS_DIR.replace("\\", "/")
            clean_h_pkg = h_pkg_dir.replace("\\", "/")
            # On Windows, if HOME is set (e.g. by Git Bash / VS Code) to USERPROFILE, Houdini looks in
            # %USERPROFILE%\houdiniXX.X instead of %USERPROFILE%\Documents\houdiniXX.X!
            # Remove HOME (when HOUDINI_USER_PREF_DIR isn't explicitly set) so Houdini resolves Documents\houdiniXX.X.
            if os.name == "nt" and not env.get("HOUDINI_USER_PREF_DIR"):
                h_env = (env.get("HOME") or "").strip()
                if h_env and not h_env.lower().rstrip("\\/").endswith("documents"):
                    env.pop("HOME", None)
            # HOUDINI_PACKAGE_DIR is an additive list of extra package dirs (it does NOT use '&').
            # Houdini automatically scans $HOUDINI_USER_PREF_DIR/packages, $HSITE, $HOUDINI_PACKAGE_DIR, and $HFS/packages.
            existing_pkg_dir = (env.get("HOUDINI_PACKAGE_DIR") or "").strip()
            if existing_pkg_dir:
                pkg_parts = [p for p in existing_pkg_dir.split(os.pathsep) if p and p != "&"]
                if clean_h_pkg not in pkg_parts:
                    pkg_parts.append(clean_h_pkg)
                env["HOUDINI_PACKAGE_DIR"] = os.pathsep.join(pkg_parts)
            else:
                env["HOUDINI_PACKAGE_DIR"] = clean_h_pkg

            existing_pypath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{clean_h_tools}{os.pathsep}{existing_pypath}" if existing_pypath else clean_h_tools

            if cwd and os.path.exists(cwd):
                clean_proj = proj_path.replace('\\', '/')
                clean_seq = os.path.join(proj_path, seq_name).replace('\\', '/') if seq_name else ""
                clean_shot = cwd.replace('\\', '/')

                show_name = os.path.basename(os.path.normpath(proj_path)) if proj_path else ""

                env["VFX_PROJECT"] = clean_proj
                env["VFX_SEQ"] = seq_name or ""
                env["VFX_SHOT"] = shot_name or ""
                env["JOB"] = clean_proj
                env["SHOT_PATH"] = clean_shot

                env["SHOW"] = show_name
                env["SHOWPATH"] = clean_proj
                env["SEQ"] = seq_name or ""
                env["SEQPATH"] = clean_seq
                env["SHOT"] = shot_name or ""
                env["SHOTPATH"] = clean_shot

                latest_file = None
                highest_version = 0

                if "nuke" in name.lower() and shot_name:
                    search_dir = os.path.join(cwd, "nuke")
                    if os.path.exists(search_dir):
                        pattern = re.compile(rf"^{re.escape(shot_name)}(?:_.*)?_v(\d+)\.nk$", re.IGNORECASE)
                        for filename in os.listdir(search_dir):
                            match = pattern.match(filename)
                            if match:
                                version = int(match.group(1))
                                if version > highest_version:
                                    highest_version = version
                                    latest_file = os.path.join(search_dir, filename)

                elif "houdini" in name.lower() and shot_name:
                    search_dir = os.path.join(cwd, "Houdini")
                    if os.path.exists(search_dir):
                        pattern = re.compile(rf"^{re.escape(shot_name)}(?:_.*)?_v(\d+)\.hip$", re.IGNORECASE)
                        for filename in os.listdir(search_dir):
                            match = pattern.match(filename)
                            if match:
                                version = int(match.group(1))
                                if version > highest_version:
                                    highest_version = version
                                    latest_file = os.path.join(search_dir, filename)

                elif "blender" in name.lower() and shot_name:
                    search_dir = os.path.join(cwd, "blender")
                    if os.path.exists(search_dir):
                        pattern = re.compile(rf"^{re.escape(shot_name)}(?:_.*)?_v(\d+)\.blend$", re.IGNORECASE)
                        for filename in os.listdir(search_dir):
                            match = pattern.match(filename)
                            if match:
                                version = int(match.group(1))
                                if version > highest_version:
                                    highest_version = version
                                    latest_file = os.path.join(search_dir, filename)

                if latest_file:
                    cmd_args.append(latest_file)

            # Inject Jarvis Pipe startup script when launching Blender
            os.makedirs(BLENDER_TOOLS_DIR, exist_ok=True)
            blender_startup = os.path.join(BLENDER_TOOLS_DIR, "jarvis_startup.py")
            if ("blender" in name_low or "blender" in exe_low) and os.path.isfile(blender_startup):
                cmd_args.extend(["--python", blender_startup])

            if exe_path.lower().endswith('.py'):
                cmd_args = self._tool_cmd(*cmd_args)

            subprocess.Popen(cmd_args, cwd=cwd, env=env)

            msg = f"{name} launched!"
            if shot_name:
                msg += f" (Shot: {shot_name})"
            elif cwd:
                msg += f" (Proj: {os.path.basename(cwd)})"

            self.status_label.setText(msg)
            self.status_label.setStyleSheet("color: #67C23A;")
        except Exception as e:
            self.status_label.setText(f"Error launching {name}")
            self.status_label.setStyleSheet("color: #F56C6C;")
            QMessageBox.critical(self, "Launch Error", f"Failed to launch {name}.\nError: {str(e)}")

    def closeEvent(self, event):
        if (
            not getattr(self, "_force_quit", False)
            and getattr(self, "tray_icon", None) is not None
            and self.tray_icon.isVisible()
        ):
            event.ignore()
            self.hide()
            if not getattr(self, "_tray_notified", False):
                self._tray_notified = True
                self.tray_icon.showMessage(
                    "Jarvis VFX Pipeline",
                    "Jarvis is still running in the background (Relay & Services active). Right-click the tray icon to Quit.",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return
        self.terminate_all_subprocesses()
        event.accept()


DARK_STYLESHEET = """
QWidget { background-color: #12161f; color: #e2e8f0; font-family: "Segoe UI"; }
QLineEdit, QComboBox { background-color: #202735; border: 1px solid #2e384b; border-radius: 6px; padding: 5px 8px; color: #f1f5f9; }
QLineEdit:focus, QComboBox:focus { border: 1px solid #0b84f3; }
QComboBox::drop-down { border-left: 1px solid #2e384b; }
QComboBox QAbstractItemView { background-color: #171c26; border: 1px solid #2e384b; selection-background-color: #134e8a; color: #f1f5f9; }
QDialog { background-color: #151a24; }
QMenu { background-color: #171c26; color: #e2e8f0; border: 1px solid #2e384b; }
QMenu::item:selected { background-color: #134e8a; }
"""

if __name__ == '__main__':
    # Allow frozen JarvisPipe.exe to execute local pipeline scripts using its bundled Python
    if len(sys.argv) >= 3 and sys.argv[1] == "--run-tool":
        import runpy
        tool_script = sys.argv[2]
        sys.argv = [tool_script] + sys.argv[3:]
        tool_dir = os.path.dirname(os.path.abspath(tool_script))
        if tool_dir not in sys.path:
            sys.path.insert(0, tool_dir)
        runpy.run_path(tool_script, run_name="__main__")
        sys.exit(0)

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("JarvisVFX.Pipe.Launcher")
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_STYLESHEET)

    _SINGLE_KEY = "JarvisVFXLauncherSingleInstance"
    _probe_sock = QLocalSocket()
    _probe_sock.connectToServer(_SINGLE_KEY)
    if _probe_sock.waitForConnected(400):
        if "--background" not in sys.argv:
            _probe_sock.write(b"SHOW\n")
            _probe_sock.waitForBytesWritten(300)
        _probe_sock.disconnectFromServer()
        sys.exit(0)

    for _ico_cand in (
        os.path.join(BASE_DIR, "icon", "jarvis_pipe.ico"),
        os.path.join(BASE_DIR, "icon", "jarvis_logo.png"),
    ):
        if os.path.isfile(_ico_cand):
            app.setWindowIcon(QIcon(_ico_cand))
            break

    scfg = studio_config.load_studio_config()
    if scfg.get("configured") and not scfg.get("session_valid", True):
        login_dlg = StudioLoginDialog(scfg, reason="Please sign in to your Studio to continue.")
        if not login_dlg.exec():
            sys.exit(0)

    is_bg = "--background" in sys.argv
    if QSystemTrayIcon.isSystemTrayAvailable():
        app.setQuitOnLastWindowClosed(False)

    window = VFXLauncher()
    QLocalServer.removeServer(_SINGLE_KEY)
    _single_srv = QLocalServer(window)
    if _single_srv.listen(_SINGLE_KEY):
        def _on_second_instance():
            while _single_srv.hasPendingConnections():
                conn = _single_srv.nextPendingConnection()
                if conn:
                    conn.waitForReadyRead(200)
                    msg = bytes(conn.readAll()).decode("utf-8", errors="ignore")
                    conn.close()
                    if "SHOW" in msg:
                        window.show_from_tray()
        _single_srv.newConnection.connect(_on_second_instance)
        window._single_instance_server = _single_srv

    if not is_bg:
        window.show()
    sys.exit(app.exec())