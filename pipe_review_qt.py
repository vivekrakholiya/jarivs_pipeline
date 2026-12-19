import os
import re
import sys
import glob
import json
import math
import struct
import time
import uuid
import base64
import shutil
import hashlib
import datetime
import mimetypes
import threading
import subprocess
import urllib.parse
import urllib.request
import urllib.error
from collections import OrderedDict

from PySide6.QtCore import (
    Qt, QTimer, QRectF, QPointF, QUrl, QObject, Signal, QRunnable, QThreadPool, QThread, QSize
)
from PySide6.QtGui import (
    QImage, QImageReader, QPixmap, QPainter, QColor, QPen, QBrush, QFont, QIcon,
    QKeySequence, QShortcut, QCursor, QAction, QIntValidator
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QSplitter,
    QLabel, QPushButton, QComboBox, QListWidget, QListWidgetItem, QTreeWidget,
    QTreeWidgetItem, QLineEdit, QSlider, QSpinBox, QCheckBox, QFrame,
    QScrollArea, QTextEdit, QColorDialog, QMessageBox, QInputDialog, QMenu,
    QSizePolicy, QToolButton, QProgressBar, QStyledItemDelegate, QStyle,
    QFileDialog, QDialog, QFormLayout
)

try:
    from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput, QVideoSink
    HAS_MULTIMEDIA = True
except Exception:
    HAS_MULTIMEDIA = False

try:
    from PySide6.QtOpenGLWidgets import QOpenGLWidget
    from PySide6.QtOpenGL import QOpenGLShaderProgram, QOpenGLShader, QOpenGLTexture, QOpenGLBuffer
    from PySide6.QtGui import QOpenGLFunctions
    HAS_OPENGL = True
except Exception:
    QOpenGLWidget = QWidget
    HAS_OPENGL = False

_PIPE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
if _PIPE_DIR not in sys.path:
    sys.path.insert(0, _PIPE_DIR)

try:
    import studio_config
except Exception:
    studio_config = None

try:
    import color_management
except Exception:
    color_management = None


NO_WINDOW = 0x08000000 if os.name == "nt" else 0
VALID_MEDIA_EXTS = {".mp4", ".mov", ".jpg", ".jpeg", ".png", ".exr", ".tiff", ".tif"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".exr", ".tiff", ".tif"}
HDR_EXTS = {".exr", ".tiff", ".tif"}


def _enable_dark_title_bar(window):
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = int(window.winId())
        val = ctypes.c_int(1)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


def _find_ffmpeg():
    for pat in (
        os.path.join(_PIPE_DIR, "ffmpeg-*", "bin", "ffmpeg.exe"),
        os.path.join(_PIPE_DIR, "ffmpeg", "bin", "ffmpeg.exe"),
        os.path.join(_PIPE_DIR, "ffmpeg.exe"),
    ):
        matches = glob.glob(pat)
        if matches and os.path.isfile(matches[0]):
            return matches[0]
    return shutil.which("ffmpeg")


FFMPEG_BIN = _find_ffmpeg()


def _natural_sort_key(text):
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", str(text))]


def _media_key(m):
    if not isinstance(m, dict):
        return ""
    if m.get("type") == "video":
        return f"v:{m.get('path', '')}"
    frames = m.get("frames") or []
    return f"s:{frames[0] if frames else m.get('name', '')}"


# =============================================================================
# PROJECT MEDIA SCANNER & STUDIO/TRACKER BACKEND
# =============================================================================
class ProjectBackend:
    def __init__(self, project_dir):
        self.project_dir = os.path.abspath(project_dir)
        if studio_config is not None:
            studio_config.hide_project_internal_items(self.project_dir)
        self._user_map_cache = None
        self._cloud_cfg_cache = None
        self.color_cfg = color_management.load_color_config() if color_management is not None else {}

    def get_active_color_state(self):
        if color_management is None:
            return "", "", "off"
        return color_management.resolve_active_lut(self.color_cfg)

    def current_user(self):
        return (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()

    def is_studio_mode(self):
        if studio_config is None:
            return False
        try:
            scfg = studio_config.load_studio_config(base_dir=_PIPE_DIR)
            return bool(scfg.get("configured"))
        except Exception:
            return False

    def get_relay_base_url(self):
        rurl = (os.environ.get("JARVIS_RELAY_URL") or "").strip().rstrip("/")
        if not rurl and studio_config is not None:
            try:
                rurl = (studio_config.get_relay_url() or "").strip().rstrip("/")
            except Exception:
                pass
        return rurl

    def get_cloud_cfg(self):
        if getattr(self, "_cloud_cfg_cache", None) is not None:
            return self._cloud_cfg_cache
        wurl = ""
        fid = ""
        proj_name = os.path.basename(os.path.normpath(self.project_dir))
        scfg_path = os.path.join(self.project_dir, ".projectconfig", "storage_config.json")
        if os.path.isfile(scfg_path) and studio_config is not None:
            try:
                with open(scfg_path, "r", encoding="utf-8") as f:
                    scfg = json.load(f)
                if isinstance(scfg, dict):
                    if scfg.get("project_name"):
                        proj_name = str(scfg["project_name"]).strip() or proj_name
                    if scfg.get("mode") in ("gdrive", "gdrive_link"):
                        wurl = (scfg.get("webapp_url") or "").strip()
                        fid = studio_config.extract_gdrive_folder_id(
                            scfg.get("gdrive_folder_link") or scfg.get("gdrive_folder_id") or ""
                        )
            except Exception:
                pass

        # In Studio mode, ALWAYS resolve Google Drive project folder (Projects/<proj_name>)
        # even if local storage_config.json is missing or still points at the Studio root folder.
        # In Local Studio (LAN) mode, project files are already on the local network so skip Drive sync.
        if studio_config is not None:
            try:
                st_cfg = studio_config.load_studio_config(base_dir=_PIPE_DIR)
                if st_cfg.get("configured") and studio_config.is_local_studio(st_cfg):
                    self._cloud_cfg_cache = ("", "")
                    return "", ""
                if st_cfg.get("configured"):
                    st_wurl = (st_cfg.get("webapp_url") or "").strip()
                    st_root_fid = studio_config.extract_gdrive_folder_id(
                        st_cfg.get("gdrive_folder_id") or st_cfg.get("gdrive_folder_link") or ""
                    )
                    wurl = st_wurl or wurl
                    if wurl and st_root_fid and (not fid or fid == st_root_fid):
                        resolved_fid = ""
                        try:
                            remote = studio_config.fetch_remote_studio_config(
                                webapp_url=wurl, folder_id=st_root_fid, timeout=12, base_dir=_PIPE_DIR
                            )
                            r_projs = (remote.get("projects") or {}) if isinstance(remote, dict) else {}
                            if isinstance(r_projs, dict):
                                pk = next((k for k in r_projs.keys() if str(k).lower() == proj_name.lower()), None)
                                if pk and isinstance(r_projs.get(pk), dict):
                                    pf = studio_config.extract_gdrive_folder_id(r_projs[pk].get("gdrive_folder_id") or "")
                                    if pf and pf != st_root_fid:
                                        resolved_fid = pf
                        except Exception:
                            pass
                        if not resolved_fid and proj_name:
                            ensured = studio_config.try_ensure_project_gdrive_folder(
                                proj_name, webapp_url=wurl, folder_id=st_root_fid, base_dir=_PIPE_DIR
                            )
                            if ensured and ensured != st_root_fid:
                                resolved_fid = ensured
                        fid = resolved_fid or fid or st_root_fid
            except Exception:
                pass

        if wurl and fid:
            self._cloud_cfg_cache = (wurl, fid)
            return wurl, fid
        return "", ""

    def load_users_raw(self):
        local_users = os.path.join(self.project_dir, ".projectconfig", "tracker_users.json")
        users_db = {}
        if os.path.isfile(local_users):
            try:
                with open(local_users, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    users_db = raw.get("users") if isinstance(raw.get("users"), dict) else raw
            except Exception:
                pass
        if not users_db:
            wurl, fid = self.get_cloud_cfg()
            if wurl and fid and studio_config is not None:
                try:
                    res = studio_config.studio_cloud_request(
                        "read_json", {"file": "tracker_users.json"},
                        webapp_url=wurl, folder_id=fid, timeout=10
                    )
                    raw = res.get("data")
                    if isinstance(raw, dict):
                        users_db = raw.get("users") if isinstance(raw.get("users"), dict) else raw
                except Exception:
                    pass
        return users_db if isinstance(users_db, dict) else {}

    def load_user_designations(self):
        if self._user_map_cache is not None:
            return self._user_map_cache
        users_db = self.load_users_raw()
        out = {}
        for uname, rec in (users_db or {}).items():
            if not isinstance(rec, dict):
                continue
            role = (rec.get("role") or rec.get("designation") or "").strip()
            is_adm = bool(rec.get("is_admin", False))
            if is_adm and (not role or role.lower() == "admin"):
                desig = "Admin"
            elif is_adm:
                desig = f"{role} • Admin"
            elif role:
                rlow = role.lower()
                if any(k in rlow for k in ("artist", "supervisor", "admin", "lead", "td", "director")):
                    desig = role
                else:
                    desig = f"{role} Artist"
            else:
                desig = "Artist"
            out[str(uname).strip().lower()] = desig
        self._user_map_cache = out
        return out

    def can_share_client_link(self):
        user = self.current_user()
        users_raw = self.load_users_raw()
        u_rec = next((v for k, v in users_raw.items() if k.lower() == user.lower() and isinstance(v, dict)), {})
        role = (u_rec.get("role") or "").strip().lower()
        is_adm = bool(u_rec.get("is_admin", False))
        return is_adm or any(k in role for k in ("admin", "supervisor", "supe", "production", "prod"))

    def can_manage_any_playlist(self):
        """Standalone users, Admin, Supervisor, and Production can remove any playlist or playlist item."""
        if not self.is_studio_mode():
            return True
        return self.can_share_client_link()

    def can_modify_playlist(self, pl):
        if self.can_manage_any_playlist():
            return True
        creator = (pl.get("created_by") or "").strip().lower()
        return bool(creator) and creator == self.current_user().lower()

    @staticmethod
    def _resolve_designation(username, user_map, fallback_dept=""):
        u = (username or "").strip().lower()
        if u and u in user_map:
            return user_map[u]
        if fallback_dept:
            return f"{fallback_dept.upper()} Artist" if fallback_dept.lower() in ("fx", "mm") else f"{fallback_dept.title()} Artist"
        return "Artist"

    _NON_USER_TOKENS = {
        "fx", "comp", "anim", "animation", "light", "lighting", "roto", "mm",
        "matchmove", "track", "render", "layout", "model", "modelling", "rig",
        "rigging", "prep", "paint", "dmp", "cfx", "crowd", "lookdev", "tex",
        "texture", "mov", "mp4", "exr", "jpg", "jpeg", "png", "tif", "tiff",
        "plate", "plate_mov", "fbook", "flipbook", "final", "wip", "test", "vfx",
        "out", "output", "main", "master", "edit", "seq", "shot", "ref", "proxy",
        "houdini", "nuke", "blender", "sequence_ref_edit", "seq_edit",
    }

    _USER_PARENT_ANCHORS = {"fbook", "flipbook", "render", "mov", "exr", "jpg", "png", "roto"}

    def _extract_creator_and_time(self, full_path, user_map=None, shot_assignments=None):
        fname = os.path.splitext(os.path.basename(full_path))[0]
        parent = os.path.basename(os.path.dirname(full_path))
        creator = ""
        dept_hint = ""
        known_users = {k.lower(): k for k in (user_map or {}).keys()}

        # Collect directory segments inside the shot/project tree (e.g. ['Houdini', 'fbook', 'vivek', 'fx', 'v003'])
        norm_full = str(full_path).replace("\\", "/")
        try:
            rel_path = os.path.relpath(full_path, self.project_dir).replace("\\", "/")
            dir_parts = [p for p in os.path.dirname(rel_path).split("/") if p and p != "."]
            # Strip leading seq/shot segments if present (keep sub-tree under shot: Houdini/fbook/vivek/fx/v003)
            if len(dir_parts) > 2:
                sub_parts = dir_parts[2:]
            else:
                sub_parts = list(dir_parts)
        except Exception:
            sub_parts = [p for p in os.path.dirname(norm_full).split("/") if p][-5:]

        # 1. Explicit creator folder immediately after anchor folders (e.g. Houdini/fbook/<user>/fx/v003)
        for i, seg in enumerate(sub_parts):
            if seg.lower() in self._USER_PARENT_ANCHORS and i + 1 < len(sub_parts):
                nxt = sub_parts[i + 1].strip()
                if (
                    nxt
                    and nxt.lower() not in self._NON_USER_TOKENS
                    and not re.match(r"^v\d+$", nxt, re.IGNORECASE)
                    and not nxt.isdigit()
                ):
                    creator = nxt
                    # Also capture department hint from the segment after creator if present (e.g. 'fx')
                    if i + 2 < len(sub_parts) and sub_parts[i + 2].lower() in self._NON_USER_TOKENS:
                        dept_hint = sub_parts[i + 2]
                    break

        # 2. Match any known studio username folder in the path (e.g. .../vivek/fx/v003)
        if not creator and known_users:
            for seg in reversed(sub_parts):
                if seg.lower() in known_users and seg.lower() not in self._NON_USER_TOKENS:
                    creator = seg
                    break

        # 3. Explicit <dept>_<user>_v### pattern in filename or parent folder
        if not creator:
            for candidate in (fname, parent):
                m = re.search(
                    r"_(fx|comp|anim|light|lighting|roto|mm|track|render|layout|model|rig|prep|paint|dmp)_([a-zA-Z0-9]+)_v\d+",
                    candidate, re.IGNORECASE,
                )
                if m:
                    dept_hint = dept_hint or m.group(1)
                    cand_u = m.group(2)
                    if cand_u.lower() not in self._NON_USER_TOKENS and not cand_u.isdigit():
                        creator = cand_u
                        break

        # 4. Match any known studio username token inside filename or parent folder
        if not creator and known_users:
            for candidate in (fname, parent):
                tokens = [t for t in re.split(r"[^a-zA-Z0-9]+", candidate) if t]
                for tok in tokens:
                    if tok.lower() in known_users and tok.lower() not in self._NON_USER_TOKENS:
                        creator = tok
                        break
                if creator:
                    break

        # 5. Fallback _<token>_v### ONLY if token is NOT a department/format keyword or pure digits
        if not creator:
            for candidate in (fname, parent):
                m2 = re.search(r"_([a-zA-Z][a-zA-Z0-9]+)_v\d+", candidate, re.IGNORECASE)
                if m2:
                    cand_u = m2.group(1)
                    if cand_u.lower() in self._NON_USER_TOKENS:
                        if not dept_hint:
                            dept_hint = cand_u
                    else:
                        creator = cand_u
                        break

        # 6. Never misattribute a version to another user from Shot Tracker assignments; fall back to Unknown
        if not creator:
            creator = "Unknown"

        try:
            ts = float(os.path.getmtime(full_path))
            created_at = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        except Exception:
            ts = 0.0
            created_at = ""
        return creator, dept_hint, created_at, ts

    def get_media_from_dir(self, base_dir, user_map, shot_assignments=None):
        media_list = []
        if not os.path.isdir(base_dir):
            return media_list
        for root, _, files in os.walk(base_dir):
            files_by_ext = {}
            for f in files:
                ext = os.path.splitext(f)[1].lower()
                if ext in VALID_MEDIA_EXTS:
                    files_by_ext.setdefault(ext, []).append(f)

            folder_name = os.path.basename(root)
            for ext in (".mp4", ".mov"):
                for f in sorted(files_by_ext.get(ext, []), key=_natural_sort_key):
                    full_f = os.path.join(root, f)
                    rel = os.path.relpath(full_f, self.project_dir).replace("\\", "/")
                    creator, dept_hint, created_at, ts = self._extract_creator_and_time(full_f, user_map, shot_assignments)
                    desig = self._resolve_designation(creator, user_map, dept_hint)
                    media_list.append({
                        "type": "video",
                        "path": rel,
                        "name": f"{folder_name} ({f})",
                        "creator": creator,
                        "creator_designation": desig,
                        "created_at": created_at,
                        "mtime": ts,
                    })

            for ext in (".jpg", ".jpeg", ".png", ".exr", ".tiff", ".tif"):
                imgs = sorted(files_by_ext.get(ext, []), key=_natural_sort_key)
                if not imgs:
                    continue
                frames = [
                    os.path.relpath(os.path.join(root, f), self.project_dir).replace("\\", "/")
                    for f in imgs
                ]
                first_full = os.path.join(root, imgs[0])
                last_full = os.path.join(root, imgs[-1])
                creator, dept_hint, created_at, ts = self._extract_creator_and_time(first_full, user_map, shot_assignments)
                try:
                    ts = max(ts, float(os.path.getmtime(last_full)))
                    created_at = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass
                desig = self._resolve_designation(creator, user_map, dept_hint)
                # Extract numeric frame range label if possible
                m_start = re.search(r"(\d+)(?=\.[^.]+$)", imgs[0])
                m_end = re.search(r"(\d+)(?=\.[^.]+$)", imgs[-1])
                if m_start and m_end and len(imgs) > 1:
                    rng = f"{m_start.group(1)}-{m_end.group(1)} {ext[1:].upper()}"
                else:
                    rng = f"{len(imgs)}f {ext[1:].upper()}"
                media_list.append({
                    "type": "sequence",
                    "frames": frames,
                    "name": f"{folder_name} ({rng})",
                    "creator": creator,
                    "creator_designation": desig,
                    "created_at": created_at,
                    "mtime": ts,
                })
        return media_list

    _SEQ_EDIT_NAMES = {"seq_edit", "sequence_edit", "sequence edit", "seqedit", "edit", "edits"}

    @classmethod
    def _is_seq_edit_folder(cls, name):
        low = (name or "").strip().lower()
        return low in cls._SEQ_EDIT_NAMES or "edit" in low

    def _find_seq_edit_media(self, seq, user_map):
        found = []
        seen_keys = set()
        search_roots = [os.path.join(self.project_dir, seq), self.project_dir]
        for root in search_roots:
            if not os.path.isdir(root):
                continue
            try:
                for entry in os.listdir(root):
                    if self._is_seq_edit_folder(entry):
                        cand = os.path.join(root, entry)
                        if os.path.isdir(cand):
                            for m in self.get_media_from_dir(cand, user_map):
                                k = _media_key(m)
                                if k not in seen_keys:
                                    seen_keys.add(k)
                                    found.append(m)
            except Exception:
                pass
        return found

    def scan_project(self):
        project_data = {}
        user_map = self.load_user_designations()
        info_file = os.path.join(self.project_dir, "project_info.json")
        sequences = {}
        if os.path.isfile(info_file):
            try:
                with open(info_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                sequences = data.get("sequences", {}) if isinstance(data, dict) else {}
            except Exception:
                sequences = {}

        if not sequences:
            for item in sorted(os.listdir(self.project_dir), key=_natural_sort_key):
                if item.startswith(".") or self._is_seq_edit_folder(item):
                    continue
                item_path = os.path.join(self.project_dir, item)
                if os.path.isdir(item_path):
                    shots = [
                        s for s in sorted(os.listdir(item_path), key=_natural_sort_key)
                        if not s.startswith(".")
                        and not self._is_seq_edit_folder(s)
                        and os.path.isdir(os.path.join(item_path, s))
                    ]
                    if shots:
                        sequences[item] = shots

        # Read local tracker assignments once to help attribute versions whose filenames lack a username
        local_tracker = {}
        lt_path = os.path.join(self.project_dir, ".projectconfig", "tracker.json")
        if os.path.isfile(lt_path):
            try:
                with open(lt_path, "r", encoding="utf-8") as tf:
                    d = json.load(tf)
                if isinstance(d, dict):
                    local_tracker = d
            except Exception:
                pass

        for seq, shots in sequences.items():
            project_data[seq] = {}
            seq_edits = self._find_seq_edit_media(seq, user_map)
            project_data[seq]["__seq_edit__"] = list(seq_edits)
            for shot in shots:
                if self._is_seq_edit_folder(shot):
                    continue
                shot_root = os.path.join(self.project_dir, seq, shot)
                s_rec = (local_tracker.get(seq) or {}).get(shot) if isinstance(local_tracker.get(seq), dict) else {}
                s_asg = s_rec.get("assignments") if isinstance(s_rec, dict) else None
                project_data[seq][shot] = {
                    "fbook": self.get_media_from_dir(os.path.join(shot_root, "Houdini", "fbook"), user_map, s_asg),
                    "render": self.get_media_from_dir(os.path.join(shot_root, "nuke", "render"), user_map, s_asg),
                    "roto": self.get_media_from_dir(os.path.join(shot_root, "roto"), user_map, s_asg),
                    "plate": self.get_media_from_dir(os.path.join(shot_root, "plate"), user_map, s_asg),
                    "plate_mov": self.get_media_from_dir(os.path.join(shot_root, "plate_mov"), user_map, s_asg),
                    "ref": self.get_media_from_dir(os.path.join(shot_root, "ref"), user_map, s_asg),
                }
        return project_data

    def get_hdr_proxy_path(self, rel_path):
        clean_rel = rel_path.replace("\\", "/").lstrip("/")
        src_path = os.path.abspath(os.path.join(self.project_dir, clean_rel))
        if os.path.commonpath([self.project_dir, src_path]) != self.project_dir or not os.path.isfile(src_path):
            return ""
        ext = os.path.splitext(src_path)[1].lower()
        if ext not in HDR_EXTS:
            return src_path
        if not FFMPEG_BIN:
            return src_path

        st = os.stat(src_path)
        cfg_dir = os.path.join(self.project_dir, ".projectconfig")
        cache_dir = os.path.join(cfg_dir, "_review_proxy")
        os.makedirs(cache_dir, exist_ok=True)
        if studio_config is not None:
            studio_config.hide_path_windows(cfg_dir)
        lut_path, _badge, color_key = self.get_active_color_state()
        key = hashlib.sha1(f"{clean_rel}|{st.st_mtime_ns}|{st.st_size}|rgba|{color_key}".encode("utf-8")).hexdigest()
        # Use fast RGBA PNG for EXR so alpha channel is preserved for 'A' key inspection!
        proxy_ext = ".png" if ext == ".exr" else ".jpg"
        proxy_out = os.path.join(cache_dir, f"{key}{proxy_ext}")
        if os.path.isfile(proxy_out) and os.path.getsize(proxy_out) > 0:
            return proxy_out

        # Escape path for FFmpeg lut3d filter on Windows (C\:/path/to/file.cube)
        vf_args = []
        if lut_path and os.path.isfile(lut_path):
            esc_lut = lut_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
            vf_args = ["-vf", f"lut3d=file='{esc_lut}'"]

        cmds = []
        if ext == ".exr":
            if vf_args:
                # Linear EXR -> direct float32 3D LUT / ACES transform (no premature sRGB TRC!)
                cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src_path, *vf_args, "-frames:v", "1", "-compression_level", "1", proxy_out])
            cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-apply_trc", "iec61966_2_1", "-i", src_path, "-frames:v", "1", "-compression_level", "1", proxy_out])
            cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src_path, "-frames:v", "1", "-compression_level", "1", proxy_out])
        else:
            if vf_args:
                cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src_path, *vf_args, "-frames:v", "1", "-q:v", "3", proxy_out])
            cmds.append([FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src_path, "-frames:v", "1", "-q:v", "3", proxy_out])
        for cmd in cmds:
            try:
                res = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW, timeout=15)
                if res.returncode == 0 and os.path.isfile(proxy_out) and os.path.getsize(proxy_out) > 0:
                    return proxy_out
            except Exception:
                pass
        return src_path

    def load_playlists(self):
        pl_file = os.path.join(self.project_dir, ".projectconfig", "playlists.json")
        if os.path.isfile(pl_file):
            try:
                with open(pl_file, "r", encoding="utf-8") as pf:
                    loaded = json.load(pf)
                if isinstance(loaded, dict) and isinstance(loaded.get("playlists"), list):
                    return loaded["playlists"]
            except Exception:
                pass
        return []

    def save_playlists(self, playlists):
        cfg_dir = os.path.join(self.project_dir, ".projectconfig")
        os.makedirs(cfg_dir, exist_ok=True)
        if studio_config is not None:
            studio_config.hide_path_windows(cfg_dir)
        with open(os.path.join(cfg_dir, "playlists.json"), "w", encoding="utf-8") as pf:
            json.dump({"playlists": playlists}, pf, indent=2)

    def load_tracker_db(self):
        cfg_dir = os.path.join(self.project_dir, ".projectconfig")
        local_tracker = os.path.join(cfg_dir, "tracker.json")
        wurl, fid = self.get_cloud_cfg()
        if wurl and fid and studio_config is not None:
            try:
                tfile = studio_config.get_project_tracker_filename(os.path.basename(self.project_dir))
                candidates = [tfile, "tracker.json"] if tfile != "tracker.json" else ["tracker.json"]
                best_data = None
                best_mt = -1
                for fname in candidates:
                    try:
                        res = studio_config.studio_cloud_request(
                            "read_json", {"file": fname}, webapp_url=wurl, folder_id=fid, timeout=12
                        )
                        d = res.get("data")
                        if isinstance(d, dict) and d:
                            mt = res.get("mtime") or 0
                            if best_data is None or mt > best_mt:
                                best_data = d
                                best_mt = mt
                    except Exception:
                        pass
                if isinstance(best_data, dict):
                    os.makedirs(cfg_dir, exist_ok=True)
                    studio_config.hide_path_windows(cfg_dir)
                    with open(local_tracker, "w", encoding="utf-8") as tf:
                        json.dump(best_data, tf, indent=2)
                    return best_data
            except Exception:
                pass
        if os.path.isfile(local_tracker):
            try:
                with open(local_tracker, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}

    def get_comments(self, seq, shot):
        db = self.load_tracker_db()
        user_map = self.load_user_designations()
        rec = (db.get(seq) or {}).get(shot) if isinstance(db.get(seq), dict) else {}
        history = list(rec.get("note_history") or []) if isinstance(rec, dict) else []
        if not history and isinstance(rec, dict) and str(rec.get("notes") or "").strip():
            history = [{
                "author": "legacy", "author_display": "legacy",
                "timestamp": rec.get("updated_at", ""),
                "text": str(rec.get("notes")).strip(),
                "attachment": "",
            }]
        out = []
        for item in history:
            if isinstance(item, dict):
                row = dict(item)
                auth = row.get("author") or row.get("author_display") or ""
                row["author_designation"] = self._resolve_designation(auth, user_map)
                out.append(row)
        return out

    def get_attachment_path(self, fname):
        if not fname:
            return ""
        clean = os.path.basename(str(fname))
        att_dir = os.path.join(self.project_dir, ".projectconfig", "attachments")
        att_path = os.path.join(att_dir, clean)
        if os.path.isfile(att_path):
            return att_path
        wurl, fid = self.get_cloud_cfg()
        if wurl and fid and studio_config is not None:
            try:
                res = studio_config.studio_cloud_request(
                    "get_media", {"subfolder": "attachments", "filename": clean},
                    webapp_url=wurl, folder_id=fid, timeout=15
                )
                b64 = res.get("base64_data") or ""
                if b64:
                    os.makedirs(att_dir, exist_ok=True)
                    with open(att_path, "wb") as af:
                        af.write(base64.b64decode(b64))
                    return att_path
            except Exception:
                pass
        return ""

    def post_comment(self, seq, shot, text, frame_label="", png_bytes=None, progress_cb=None):
        def _prog(pct, msg):
            if progress_cb is not None:
                try:
                    progress_cb(int(pct), str(msg))
                except Exception:
                    pass

        user = self.current_user()
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        att_filename = ""
        cfg_dir = os.path.join(self.project_dir, ".projectconfig")
        os.makedirs(cfg_dir, exist_ok=True)
        if studio_config is not None:
            studio_config.hide_path_windows(cfg_dir)

        _prog(10, "Connecting to Google Drive...")
        wurl, fid = self.get_cloud_cfg()
        if png_bytes:
            _prog(25, "Saving annotated frame...")
            att_filename = f"review_{re.sub(r'[^a-zA-Z0-9_-]', '_', seq)}_{re.sub(r'[^a-zA-Z0-9_-]', '_', shot)}_{uuid.uuid4().hex[:8]}.png"
            att_dir = os.path.join(cfg_dir, "attachments")
            os.makedirs(att_dir, exist_ok=True)
            with open(os.path.join(att_dir, att_filename), "wb") as af:
                af.write(png_bytes)
            if wurl and fid and studio_config is not None:
                _prog(45, "Uploading annotation image to Google Drive...")
                try:
                    studio_config.studio_cloud_request(
                        "upload_media",
                        {
                            "subfolder": "attachments",
                            "filename": att_filename,
                            "mime_type": "image/png",
                            "base64_data": base64.b64encode(png_bytes).decode("ascii"),
                        },
                        webapp_url=wurl, folder_id=fid, timeout=30,
                    )
                except Exception as e:
                    print(f"[PipeReview] Annotation upload warning: {e}")

        _prog(68, "Syncing with Shot Tracker...")
        db = self.load_tracker_db()
        seq_map = db.setdefault(seq, {})
        rec = seq_map.get(shot) if isinstance(seq_map.get(shot), dict) else {}
        rec.setdefault("status", "Not Started")
        rec.setdefault("frame_start", 1001)
        rec.setdefault("frame_end", 1100)
        rec.setdefault("assigned_to", "")
        rec.setdefault("assignments", [])
        rec.setdefault("due_date", "")
        rec.setdefault("thumbnail", "")
        rec.setdefault("activity_log", [])
        history = rec.get("note_history") if isinstance(rec.get("note_history"), list) else []
        history.append({
            "id": uuid.uuid4().hex[:10],
            "author": user,
            "author_display": user,
            "target_user": "",
            "mentions": [],
            "timestamp": now_str,
            "text": text,
            "attachment": att_filename,
            "attachment_caption": frame_label if att_filename else "",
        })
        rec["note_history"] = history
        rec["notes"] = text
        rec["updated_at"] = now_str
        rec["updated_by"] = user
        seq_map[shot] = rec

        with open(os.path.join(cfg_dir, "tracker.json"), "w", encoding="utf-8") as tf:
            json.dump(db, tf, indent=2)

        cloud_synced = False
        if wurl and fid and studio_config is not None:
            _prog(85, "Updating Shot Tracker on Google Drive...")
            tfile = studio_config.get_project_tracker_filename(os.path.basename(self.project_dir))
            try:
                studio_config.studio_cloud_request(
                    "patch_shot", {"file": tfile, "seq": seq, "shot": shot, "record": rec},
                    webapp_url=wurl, folder_id=fid, timeout=20,
                )
                cloud_synced = True
            except Exception:
                try:
                    studio_config.studio_cloud_request(
                        "write_json", {"file": tfile, "data": db},
                        webapp_url=wurl, folder_id=fid, timeout=20,
                    )
                    cloud_synced = True
                except Exception as e2:
                    print(f"[PipeReview] Cloud note sync error: {e2}")
        _prog(100, "Synced to Google Drive" if cloud_synced else "Saved locally")
        return cloud_synced, bool(att_filename)


# =============================================================================
# MULTI-THREADED RAM FRAME CACHE (ZERO-STUTTER SEQUENCE PLAYBACK)
# =============================================================================
class _FrameLoadSignals(QObject):
    loaded = Signal(int, str, QImage)  # session_id, rel_path, QImage


class _FrameLoadTask(QRunnable):
    def __init__(self, session_id, rel_path, backend, signals, max_width=1920):
        super().__init__()
        self.session_id = session_id
        self.rel_path = rel_path
        self.backend = backend
        self.signals = signals
        self.max_width = max(320, int(max_width or 1920))

    def run(self):
        try:
            full_path = self.backend.get_hdr_proxy_path(self.rel_path)
            if not full_path or not os.path.isfile(full_path):
                return
            # Adaptive scaled decode (1920px for 1-2 streams, 960px for 3-4 grid streams, 640px for 5-6)
            reader = QImageReader(full_path)
            reader.setAutoTransform(True)
            sz = reader.size()
            if sz.isValid() and sz.width() > self.max_width:
                ratio = float(self.max_width) / sz.width()
                reader.setScaledSize(QSize(self.max_width, max(1, int(sz.height() * ratio))))
            img = reader.read()
            if not img.isNull():
                # Preserve alpha channel for 'A' key alpha inspection!
                if img.hasAlphaChannel():
                    if img.format() != QImage.Format.Format_ARGB32:
                        img = img.convertToFormat(QImage.Format.Format_ARGB32)
                elif img.format() != QImage.Format.Format_RGB32:
                    img = img.convertToFormat(QImage.Format.Format_RGB32)
                # Tag EXR/HDR proxies that already have the active FFmpeg 3D LUT baked in so viewport won't double-apply;
                # tag 8-bit JPG/PNG/TIFF frames as display media so linear ACES presets don't double-gamma them.
                ext_low = os.path.splitext(self.rel_path)[1].lower()
                if ext_low in HDR_EXTS:
                    _lp, _bdg, ckey = self.backend.get_active_color_state()
                    if ckey and ckey != "off":
                        img.setText("jarvis_lut_baked", ckey)
                else:
                    img.setText("jarvis_is_display_media", "1")
                self.signals.loaded.emit(self.session_id, self.rel_path, img)
        except Exception:
            pass


class FrameCacheManager(QObject):
    cache_progress = Signal(int, int)   # loaded_count, total_count
    frame_ready = Signal(str)           # rel_path

    def __init__(self, backend, max_frames=300):
        super().__init__()
        self.backend = backend
        self.max_frames = max_frames
        self._cache = OrderedDict()  # (rel_path, max_w) -> QImage
        self._pending = set()
        self._active_max_w = 1920
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(min(8, max(4, (os.cpu_count() or 4))))
        self._signals = _FrameLoadSignals()
        self._signals.loaded.connect(self._on_frame_loaded)
        self._session_id = 0
        self._session_total = 0
        self._session_done = 0

    def clear_cache(self):
        self._session_id += 1
        self._cache.clear()
        self._pending.clear()

    def get(self, rel_path, max_width=None):
        mw = int(max_width or self._active_max_w)
        key = (rel_path, mw)
        img = self._cache.get(key)
        if img is not None:
            self._cache.move_to_end(key)
            return img
        # Fallback: return any cached resolution for this frame so playback never flashes blank
        for w_cand in (1920, 960, 640):
            img2 = self._cache.get((rel_path, w_cand))
            if img2 is not None:
                return img2
        return None

    def set_max_frames(self, count):
        self.max_frames = max(30, int(count))
        while len(self._cache) > self.max_frames:
            self._cache.popitem(last=False)

    def preload_sequence(self, frames, max_width=1920):
        self._session_id += 1
        sid = self._session_id
        self._active_max_w = max(320, int(max_width or 1920))
        self._pending.clear()
        to_load = list(frames[: self.max_frames])
        self._session_total = len(to_load)
        self._session_done = 0
        if not to_load:
            self.cache_progress.emit(0, 0)
            return
        for fp in to_load:
            ck = (fp, self._active_max_w)
            if ck in self._cache:
                self._session_done += 1
            else:
                self._pending.add(ck)
                self._pool.start(_FrameLoadTask(sid, fp, self.backend, self._signals, max_width=self._active_max_w))
        self.cache_progress.emit(self._session_done, self._session_total)

    def request_immediate(self, rel_path, max_width=None):
        mw = max(320, int(max_width or self._active_max_w))
        ck = (rel_path, mw)
        if ck in self._cache or ck in self._pending:
            return
        self._pending.add(ck)
        self._pool.start(_FrameLoadTask(self._session_id, rel_path, self.backend, self._signals, max_width=mw))

    def _on_frame_loaded(self, sid, rel_path, img):
        mw = self._active_max_w
        ck = (rel_path, mw)
        self._pending.discard(ck)
        self._cache[ck] = img
        self._cache.move_to_end(ck)
        while len(self._cache) > self.max_frames:
            self._cache.popitem(last=False)
        if sid == self._session_id:
            self._session_done = min(self._session_total, self._session_done + 1)
            self.cache_progress.emit(self._session_done, self._session_total)
        self.frame_ready.emit(rel_path)


class _ThumbSignals(QObject):
    ready = Signal(str, QImage)  # media_key, QImage (76x44)


class _ThumbTask(QRunnable):
    THUMB_W = 116
    THUMB_H = 66

    def __init__(self, mkey, media_obj, backend, signals):
        super().__init__()
        self.mkey = mkey
        self.media_obj = media_obj
        self.backend = backend
        self.signals = signals

    @classmethod
    def _compose_thumb(cls, src_img: QImage) -> QImage:
        canvas = QImage(cls.THUMB_W, cls.THUMB_H, QImage.Format.Format_ARGB32)
        canvas.fill(QColor("#0b0f17"))
        p = QPainter(canvas)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        if not src_img.isNull():
            scaled = src_img.scaled(
                cls.THUMB_W - 2, cls.THUMB_H - 2,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (cls.THUMB_W - scaled.width()) // 2
            y = (cls.THUMB_H - scaled.height()) // 2
            p.drawImage(x, y, scaled)
        p.setPen(QPen(QColor("#2e3a50"), 1.0))
        p.drawRect(0, 0, cls.THUMB_W - 1, cls.THUMB_H - 1)
        p.end()
        return canvas

    @classmethod
    def make_placeholder(cls, label="MEDIA") -> QImage:
        canvas = QImage(cls.THUMB_W, cls.THUMB_H, QImage.Format.Format_ARGB32)
        canvas.fill(QColor("#111722"))
        p = QPainter(canvas)
        p.setPen(QPen(QColor("#2e3a50"), 1.0))
        p.drawRect(0, 0, cls.THUMB_W - 1, cls.THUMB_H - 1)
        p.setPen(QColor("#64748b"))
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        p.drawText(QRectF(0, 0, cls.THUMB_W, cls.THUMB_H), Qt.AlignmentFlag.AlignCenter, label)
        p.end()
        return canvas

    def run(self):
        try:
            mtype = self.media_obj.get("type")
            if mtype == "sequence":
                frames = self.media_obj.get("frames") or []
                if not frames:
                    return
                rel = frames[0]
                full = self.backend.get_hdr_proxy_path(rel)
                if not full or not os.path.isfile(full):
                    return
                reader = QImageReader(full)
                reader.setAutoTransform(True)
                sz = reader.size()
                if sz.isValid() and sz.width() > 0 and sz.height() > 0:
                    ratio = min((self.THUMB_W * 2) / sz.width(), (self.THUMB_H * 2) / sz.height())
                    if ratio < 1.0:
                        reader.setScaledSize(QSize(max(1, int(sz.width() * ratio)), max(1, int(sz.height() * ratio))))
                img = reader.read()
                if not img.isNull():
                    self.signals.ready.emit(self.mkey, self._compose_thumb(img))
            elif mtype == "video":
                rel = self.media_obj.get("path") or ""
                src = os.path.abspath(os.path.join(self.backend.project_dir, rel))
                if not os.path.isfile(src):
                    return
                if FFMPEG_BIN:
                    st = os.stat(src)
                    cfg_dir = os.path.join(self.backend.project_dir, ".projectconfig")
                    cache_dir = os.path.join(cfg_dir, "_review_proxy")
                    os.makedirs(cache_dir, exist_ok=True)
                    if studio_config is not None:
                        studio_config.hide_path_windows(cfg_dir)
                    key = hashlib.sha1(f"vthumb|{rel}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()
                    out_jpg = os.path.join(cache_dir, f"th_{key}.jpg")
                    if not os.path.isfile(out_jpg) or os.path.getsize(out_jpg) == 0:
                        subprocess.run(
                            [FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src, "-frames:v", "1", "-vf", "scale=160:-1", "-q:v", "5", out_jpg],
                            capture_output=True, creationflags=NO_WINDOW, timeout=10
                        )
                    if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 0:
                        img = QImage(out_jpg)
                        if not img.isNull():
                            self.signals.ready.emit(self.mkey, self._compose_thumb(img))
                            return
                ext = os.path.splitext(src)[1].lstrip(".").upper() or "VID"
                self.signals.ready.emit(self.mkey, self.make_placeholder(f"▶ {ext}"))
        except Exception:
            pass


class ThumbnailLoader(QObject):
    thumb_ready = Signal(str, QImage)

    def __init__(self, backend, parent=None):
        super().__init__(parent)
        self.backend = backend
        self._cache = {}  # media_key -> QImage
        self._pending = set()
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(4)
        self._signals = _ThumbSignals()
        self._signals.ready.connect(self._on_ready)

    def clear_cache(self):
        self._cache.clear()
        self._pending.clear()

    def get_or_request(self, mkey, media_obj):
        if mkey in self._cache:
            return self._cache[mkey]
        if mkey not in self._pending:
            self._pending.add(mkey)
            self._pool.start(_ThumbTask(mkey, media_obj, self.backend, self._signals))
        lbl = "▶ VID" if media_obj.get("type") == "video" else "IMG"
        return _ThumbTask.make_placeholder(lbl)

    def _on_ready(self, mkey, img):
        self._pending.discard(mkey)
        self._cache[mkey] = img
        self.thumb_ready.emit(mkey, img)


# =============================================================================
# NATIVE HARDWARE VIDEO STREAM (QMediaPlayer + QVideoSink -> QImage)
# =============================================================================
class VideoStream(QObject):
    frame_updated = Signal()
    duration_ready = Signal(int)  # duration_ms

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_image = QImage()
        self.duration_ms = 0
        self.source_path = ""
        self._player = None
        self._sink = None
        self._audio = None
        if HAS_MULTIMEDIA:
            self._player = QMediaPlayer(self)
            self._audio = QAudioOutput(self)
            self._audio.setVolume(0.0)
            self._player.setAudioOutput(self._audio)
            self._sink = QVideoSink(self)
            self._player.setVideoSink(self._sink)
            self._sink.videoFrameChanged.connect(self._on_video_frame)
            self._player.durationChanged.connect(self._on_duration)

    def load(self, abs_path):
        self.source_path = abs_path
        self.current_image = QImage()
        self.duration_ms = 0
        if self._player is not None and abs_path and os.path.isfile(abs_path):
            self._player.stop()
            self._player.setSource(QUrl.fromLocalFile(abs_path))
            self._player.pause()
            self._player.setPosition(0)

    def stop(self):
        if self._player is not None:
            self._player.stop()

    def seek_ms(self, ms):
        if self._player is not None:
            self._player.setPosition(max(0, int(ms)))

    def position_ms(self):
        if self._player is not None:
            return int(self._player.position())
        return 0

    def is_playing(self):
        if self._player is not None:
            return self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        return False

    def play(self):
        if self._player is not None:
            self._player.play()

    def pause(self):
        if self._player is not None:
            self._player.pause()

    def set_rate(self, rate):
        if self._player is not None:
            try:
                self._player.setPlaybackRate(float(rate))
            except Exception:
                pass

    def set_muted(self, muted: bool):
        if self._audio is not None:
            try:
                self._audio.setVolume(0.0 if muted else 1.0)
            except Exception:
                pass

    def _on_duration(self, dur):
        self.duration_ms = int(dur or 0)
        self.duration_ready.emit(self.duration_ms)

    def _on_video_frame(self, vframe):
        if vframe.isValid():
            img = vframe.toImage()
            if not img.isNull():
                # Tag display-referred video frames so linear ACES/OCIO presets never double-gamma MP4s
                img.setText("jarvis_is_display_media", "1")
                self.current_image = img
                self.frame_updated.emit()


# =============================================================================
# GPU-ACCELERATED REVIEW VIEWPORT (OPENGL GLSL 3D LUT, EXPOSURE, ALPHA, GRID)
# =============================================================================
_GL_VERT_SRC = """
#version 120
attribute vec2 a_pos;
attribute vec2 a_uv;
uniform vec4 u_rect;
varying vec2 v_uv;
void main() {
    vec2 p = mix(u_rect.xy, u_rect.zw, a_pos);
    gl_Position = vec4(p, 0.0, 1.0);
    v_uv = a_uv;
}
"""

_GL_FRAG_SRC = """
#version 120
uniform sampler2D u_tex;
uniform sampler2D u_lut;
uniform float u_lut_size;
uniform int u_apply_lut;
uniform float u_exposure;
uniform float u_contrast;
uniform int u_alpha_mode;
varying vec2 v_uv;

vec3 sampleLut3D(vec3 rgb, float sz) {
    vec3 c = clamp(rgb, 0.0, 1.0);
    float max_i = sz - 1.0;
    float b_scaled = c.b * max_i;
    float b0 = floor(b_scaled);
    float b1 = min(max_i, b0 + 1.0);
    float bf = b_scaled - b0;

    float inv_w = 1.0 / (sz * sz);
    float inv_h = 1.0 / sz;
    float r_pos = c.r * max_i + 0.5;
    float g_pos = (c.g * max_i + 0.5) * inv_h;

    vec2 uv0 = vec2((b0 * sz + r_pos) * inv_w, g_pos);
    vec2 uv1 = vec2((b1 * sz + r_pos) * inv_w, g_pos);
    vec3 col0 = texture2D(u_lut, uv0).rgb;
    vec3 col1 = texture2D(u_lut, uv1).rgb;
    return mix(col0, col1, bf);
}

void main() {
    vec4 texel = texture2D(u_tex, v_uv);
    if (u_alpha_mode == 1) {
        gl_FragColor = vec4(texel.aaa, 1.0);
        return;
    }
    vec3 rgb = texel.rgb * texel.a;
    if (u_apply_lut == 1 && u_lut_size > 1.5) {
        rgb = sampleLut3D(rgb, u_lut_size);
    }
    rgb = clamp(((rgb * u_exposure - 0.5) * u_contrast) + 0.5, 0.0, 1.0);
    gl_FragColor = vec4(rgb, 1.0);
}
"""


class ReviewViewport(QOpenGLWidget if HAS_OPENGL else QWidget):
    view_changed = Signal(bool)         # immediate
    stroke_finished = Signal(dict)      # stroke dict (normalized to media rect)
    wipe_changed = Signal(int)          # 0..100

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(320, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.images = []          # list of (QImage, label_str)
        self.compare_mode = "single"  # single | side | wipe
        self.wipe_percent = 50
        self.scale = 1.0
        self.pan_x = 0.0
        self.pan_y = 0.0
        self.exposure = 1.0
        self.contrast = 1.0

        self.draw_mode = "none"   # none | draw | arrow
        self.draw_color = "#ff2d2d"
        self.draw_width = 3.0
        self.current_frame = 0
        self.stored_strokes = []  # [{"type": "draw"|"arrow", "color": "#...", "frame": int, "points": [[nx, ny], ...]}]
        self._live_stroke = None
        self._last_live_push = 0.0
        self._saved_view = None   # saved (scale, pan_x, pan_y) for F toggle revert

        self._is_panning = False
        self._is_dragging_wipe = False
        self._pan_start = QPointF()
        self._pan_origin = QPointF()

        self.hud_title = ""
        self.hud_meta = ""
        self.room_health_text = ""
        self.channel_mode = "RGB"   # "RGB" | "ALPHA"
        self.color_badge_text = ""  # active LUT / OCIO badge
        self.active_lut = None      # CubeLUT3D or None
        self.active_lut_key = "off"
        self.color_hdr_only = True  # when True, skip OCIO/ACES on display-referred MP4/MOV/JPG
        self.is_playing_fast = False
        self._pixmap_cache = OrderedDict()

        # GPU OpenGL state
        self._gl_ready = False
        self._gl_prog = None
        self._gl_vbo = None
        self._gl_funcs = None
        self._gl_tex_cache = OrderedDict()  # image.cacheKey() -> QOpenGLTexture
        self._gl_lut_tex = None
        self._gl_lut_size = 0.0
        self._gl_lut_dirty = False

    def clear_pixmap_cache(self):
        self._pixmap_cache.clear()
        if self._gl_ready and self._gl_tex_cache:
            try:
                self.makeCurrent()
                for tex in self._gl_tex_cache.values():
                    tex.destroy()
                self._gl_tex_cache.clear()
                self.doneCurrent()
            except Exception:
                self._gl_tex_cache.clear()

    def set_color_lut(self, lut_path, badge_text="", lut_key="off", hdr_only=True):
        self.color_badge_text = badge_text or ""
        self.active_lut_key = lut_key or "off"
        self.color_hdr_only = bool(hdr_only)
        if lut_path and color_management is not None and lut_path.lower().endswith(".cube"):
            lut = color_management.CubeLUT3D(lut_path)
            self.active_lut = lut if lut.valid else None
        else:
            self.active_lut = None
        self._gl_lut_dirty = True
        self._pixmap_cache.clear()
        self.update()

    def initializeGL(self):
        if not HAS_OPENGL:
            return
        try:
            self._gl_funcs = QOpenGLFunctions(self.context())
            self._gl_funcs.initializeOpenGLFunctions()
            prog = QOpenGLShaderProgram(self)
            ok_v = prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, _GL_VERT_SRC)
            ok_f = prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, _GL_FRAG_SRC)
            if ok_v and ok_f and prog.link():
                self._gl_prog = prog
                # Static quad VBO: (a_pos.x, a_pos.y, a_uv.x, a_uv.y) for TRIANGLE_STRIP
                verts = struct.pack(
                    "16f",
                    0.0, 0.0, 0.0, 1.0,
                    1.0, 0.0, 1.0, 1.0,
                    0.0, 1.0, 0.0, 0.0,
                    1.0, 1.0, 1.0, 0.0,
                )
                vbo = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
                vbo.create()
                vbo.bind()
                vbo.allocate(verts, len(verts))
                vbo.release()
                self._gl_vbo = vbo
                self._gl_ready = True
                self._gl_lut_dirty = True
        except Exception as e:
            print(f"[PipeReview] OpenGL shader init fallback to CPU: {e}")
            self._gl_ready = False

    def _sync_gl_lut_texture(self):
        if not self._gl_lut_dirty or not self._gl_ready:
            return
        self._gl_lut_dirty = False
        if self._gl_lut_tex is not None:
            try:
                self._gl_lut_tex.destroy()
            except Exception:
                pass
            self._gl_lut_tex = None
        self._gl_lut_size = 0.0
        if self.active_lut is not None and self.active_lut.valid:
            w, h, rgba = self.active_lut.build_gpu_atlas_rgba()
            if w > 0 and h > 0 and rgba:
                atlas_img = QImage(rgba, w, h, w * 4, QImage.Format.Format_RGBA8888).copy()
                tex = QOpenGLTexture(atlas_img, QOpenGLTexture.MipMapGeneration.DontGenerateMipMaps)
                tex.setMinMagFilters(QOpenGLTexture.Filter.Linear, QOpenGLTexture.Filter.Linear)
                tex.setWrapMode(QOpenGLTexture.WrapMode.ClampToEdge)
                self._gl_lut_tex = tex
                self._gl_lut_size = float(self.active_lut.size)

    def _get_gl_texture(self, img: QImage):
        ck = img.cacheKey()
        tex = self._gl_tex_cache.get(ck)
        if tex is not None:
            self._gl_tex_cache.move_to_end(ck)
            return tex
        rgba = img if img.format() == QImage.Format.Format_RGBA8888 else img.convertToFormat(QImage.Format.Format_RGBA8888)
        tex = QOpenGLTexture(rgba, QOpenGLTexture.MipMapGeneration.DontGenerateMipMaps)
        filt = QOpenGLTexture.Filter.Nearest if (self.is_playing_fast and len(self.images) >= 2) else QOpenGLTexture.Filter.Linear
        tex.setMinMagFilters(filt, filt)
        tex.setWrapMode(QOpenGLTexture.WrapMode.ClampToEdge)
        self._gl_tex_cache[ck] = tex
        while len(self._gl_tex_cache) > 160:
            _, old_t = self._gl_tex_cache.popitem(last=False)
            try:
                old_t.destroy()
            except Exception:
                pass
        return tex

    def _should_apply_gpu_lut(self, img: QImage) -> bool:
        if self._gl_lut_tex is None or self._gl_lut_size < 1.5:
            return False
        if img.text("jarvis_lut_baked") == self.active_lut_key:
            return False
        if self.color_hdr_only and img.text("jarvis_is_display_media") == "1":
            return False
        return True

    def _draw_gl_quad(self, img: QImage, rect_widget: QRectF, target_w: float, target_h: float, scissor_x0=None, scissor_x1=None):
        if img.isNull() or not self._gl_ready or self._gl_prog is None:
            return
        f = self._gl_funcs
        # Transform widget-space rect by pan & scale into NDC (-1..1)
        cx, cy = target_w / 2.0, target_h / 2.0
        sx0 = (rect_widget.left() - cx) * self.scale + cx + self.pan_x
        sy0 = (rect_widget.top() - cy) * self.scale + cy + self.pan_y
        sx1 = (rect_widget.right() - cx) * self.scale + cx + self.pan_x
        sy1 = (rect_widget.bottom() - cy) * self.scale + cy + self.pan_y

        ndc_x0 = (sx0 / max(1.0, target_w)) * 2.0 - 1.0
        ndc_x1 = (sx1 / max(1.0, target_w)) * 2.0 - 1.0
        ndc_y0 = 1.0 - (sy1 / max(1.0, target_h)) * 2.0
        ndc_y1 = 1.0 - (sy0 / max(1.0, target_h)) * 2.0

        GL_SCISSOR_TEST = 0x0C11
        GL_TRIANGLE_STRIP = 0x0005
        GL_FLOAT = 0x1406
        dpr = float(self.devicePixelRatioF())
        if scissor_x0 is not None and scissor_x1 is not None:
            sc_x0 = (scissor_x0 - cx) * self.scale + cx + self.pan_x
            sc_x1 = (scissor_x1 - cx) * self.scale + cx + self.pan_x
            px0 = max(0, int(round(min(sc_x0, sc_x1) * dpr)))
            px1 = max(px0, int(round(max(sc_x0, sc_x1) * dpr)))
            f.glEnable(GL_SCISSOR_TEST)
            f.glScissor(px0, 0, max(0, px1 - px0), int(round(target_h * dpr)))

        tex = self._get_gl_texture(img)
        apply_lut = 1 if self._should_apply_gpu_lut(img) else 0
        self._gl_prog.bind()
        self._gl_vbo.bind()
        tex.bind(0)
        self._gl_prog.setUniformValue1i("u_tex", 0)
        if apply_lut and self._gl_lut_tex is not None:
            self._gl_lut_tex.bind(1)
            self._gl_prog.setUniformValue1i("u_lut", 1)
            self._gl_prog.setUniformValue1f("u_lut_size", float(self._gl_lut_size))
        else:
            self._gl_prog.setUniformValue1f("u_lut_size", 0.0)
        self._gl_prog.setUniformValue1i("u_apply_lut", apply_lut)
        self._gl_prog.setUniformValue1f("u_exposure", float(self.exposure))
        self._gl_prog.setUniformValue1f("u_contrast", float(self.contrast))
        self._gl_prog.setUniformValue1i("u_alpha_mode", 1 if self.channel_mode == "ALPHA" else 0)
        self._gl_prog.setUniformValue(self._gl_prog.uniformLocation("u_rect"), ndc_x0, ndc_y0, ndc_x1, ndc_y1)

        pos_loc = self._gl_prog.attributeLocation("a_pos")
        uv_loc = self._gl_prog.attributeLocation("a_uv")
        self._gl_prog.enableAttributeArray(pos_loc)
        self._gl_prog.enableAttributeArray(uv_loc)
        self._gl_prog.setAttributeBuffer(pos_loc, GL_FLOAT, 0, 2, 16)
        self._gl_prog.setAttributeBuffer(uv_loc, GL_FLOAT, 8, 2, 16)
        f.glDrawArrays(GL_TRIANGLE_STRIP, 0, 4)
        self._gl_prog.disableAttributeArray(pos_loc)
        self._gl_prog.disableAttributeArray(uv_loc)
        tex.release(0)
        if apply_lut and self._gl_lut_tex is not None:
            self._gl_lut_tex.release(1)
        self._gl_vbo.release()
        self._gl_prog.release()
        if scissor_x0 is not None and scissor_x1 is not None:
            f.glDisable(GL_SCISSOR_TEST)

    def _apply_lut_to_image(self, img: QImage) -> QImage:
        if self.active_lut is None or not self.active_lut.valid:
            return img
        out = img.convertToFormat(QImage.Format.Format_ARGB32 if img.hasAlphaChannel() else QImage.Format.Format_RGB32)
        buf = bytearray(out.bits())
        self.active_lut.apply_to_bgra_bytes(buf)
        return QImage(bytes(buf), out.width(), out.height(), out.bytesPerLine(), out.format()).copy()

    def _extract_alpha_image(self, img: QImage) -> QImage:
        src = img.convertToFormat(QImage.Format.Format_ARGB32)
        w, h = src.width(), src.height()
        bpl = src.bytesPerLine()
        raw = bytearray(src.bits())
        # Format_ARGB32 is BGRA in little-endian memory; byte 3 is Alpha
        alpha_bytes = raw[3::4]
        out = bytearray(len(raw))
        out[0::4] = alpha_bytes
        out[1::4] = alpha_bytes
        out[2::4] = alpha_bytes
        out[3::4] = b"\xff" * len(alpha_bytes)
        return QImage(bytes(out), w, h, bpl, QImage.Format.Format_RGB32).copy()

    def _to_cached_pixmap(self, img: QImage) -> QPixmap:
        if img.isNull():
            return QPixmap()
        exp_k = round(self.exposure, 2)
        con_k = round(self.contrast, 2)
        lut_baked = img.text("jarvis_lut_baked") == self.active_lut_key
        eff_lut_k = "baked" if lut_baked else self.active_lut_key
        ck = (img.cacheKey(), exp_k, con_k, self.channel_mode, eff_lut_k)
        pm = self._pixmap_cache.get(ck)
        if pm is not None:
            self._pixmap_cache.move_to_end(ck)
            return pm
        proc = img
        if self.channel_mode == "ALPHA":
            proc = self._extract_alpha_image(proc)
        else:
            if not lut_baked and self.active_lut is not None and self.active_lut.valid:
                proc = self._apply_lut_to_image(proc)
            if abs(self.exposure - 1.0) >= 0.01 or abs(self.contrast - 1.0) >= 0.01:
                proc = self._apply_color_adjust(proc)
        pm = QPixmap.fromImage(proc)
        self._pixmap_cache[ck] = pm
        while len(self._pixmap_cache) > 260:
            self._pixmap_cache.popitem(last=False)
        return pm

    def set_frames(self, items, compare_mode="single"):
        self.images = items or []
        self.compare_mode = compare_mode
        self.update()

    def set_hud(self, title, meta):
        self.hud_title = title or ""
        self.hud_meta = meta or ""
        self.update()

    def reset_view(self, emit=True):
        self.scale = 1.0
        self.pan_x = 0.0
        self.pan_y = 0.0
        self.update()
        if emit:
            self.view_changed.emit(True)

    def reset_view_toggle(self, emit=True):
        """F hotkey: resets zoom/pan to fit; pressing F again restores previous zoom/pan."""
        is_default = (abs(self.scale - 1.0) < 0.01 and abs(self.pan_x) < 1.0 and abs(self.pan_y) < 1.0)
        if not is_default:
            self._saved_view = (self.scale, self.pan_x, self.pan_y)
            self.reset_view(emit=emit)
        elif self._saved_view is not None:
            self.scale, self.pan_x, self.pan_y = self._saved_view
            self._saved_view = None
            self.update()
            if emit:
                self.view_changed.emit(True)

    def set_current_frame(self, frame_idx):
        self.current_frame = int(frame_idx)
        self.update()

    def clear_strokes(self):
        self.stored_strokes = []
        self._live_stroke = None
        self.update()

    def clear_current_frame_strokes(self):
        self.stored_strokes = [
            st for st in self.stored_strokes
            if st.get("frame") is not None and int(st.get("frame")) != self.current_frame
        ]
        self._live_stroke = None
        self.update()

    def get_media_content_rect(self):
        """Returns QRectF of the aspect-fitted primary media inside UNSCALED viewport coordinates."""
        cw = float(max(1, self.width()))
        ch = float(max(1, self.height()))
        if self.compare_mode == "side" and len(self.images) > 1:
            return QRectF(0.0, 0.0, cw, ch)
        if self.images and not self.images[0][0].isNull():
            im = self.images[0][0]
            nw, nh = float(im.width()), float(im.height())
            if nw > 0 and nh > 0:
                ratio = min(cw / nw, ch / nh)
                dw, dh = nw * ratio, nh * ratio
                return QRectF((cw - dw) / 2.0, (ch - dh) / 2.0, dw, dh)
        return QRectF(0.0, 0.0, cw, ch)

    def _widget_to_unscaled(self, pt: QPointF) -> QPointF:
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        ux = (pt.x() - cx - self.pan_x) / max(0.01, self.scale) + cx
        uy = (pt.y() - cy - self.pan_y) / max(0.01, self.scale) + cy
        return QPointF(ux, uy)

    def _to_norm(self, pt: QPointF):
        u = self._widget_to_unscaled(pt)
        mr = self.get_media_content_rect()
        nx = (u.x() - mr.x()) / max(1.0, mr.width())
        ny = (u.y() - mr.y()) / max(1.0, mr.height())
        return [nx, ny]

    def _apply_color_adjust(self, img: QImage) -> QImage:
        if abs(self.exposure - 1.0) < 0.01 and abs(self.contrast - 1.0) < 0.01:
            return img
        # Fast LUT adjustment on 8-bit RGB32 copy
        out = img.convertToFormat(QImage.Format.Format_RGB32)
        exp = self.exposure
        con = self.contrast
        lut = bytes(
            max(0, min(255, int(((v * exp - 128.0) * con) + 128.0)))
            for v in range(256)
        )
        # Apply LUT using Python bytearray over QImage bits (fast for preview)
        ptr = out.bits()
        buf = bytearray(ptr)
        # Format_RGB32 is BGRA in little-endian memory
        for i in range(0, len(buf), 4):
            buf[i] = lut[buf[i]]
            buf[i + 1] = lut[buf[i + 1]]
            buf[i + 2] = lut[buf[i + 2]]
        out_img = QImage(bytes(buf), out.width(), out.height(), out.bytesPerLine(), QImage.Format.Format_RGB32)
        return out_img.copy()

    def _paint_scene(self, painter: QPainter, target_w: int, target_h: int, include_hud=True, gpu_drawn=False):
        # Fast GPU blit during multi-stream Grid playback for smooth real-time 24fps; smooth filtering when paused/single
        smooth = not (self.is_playing_fast and len(self.images) >= 2)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, smooth)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, smooth)
        if not gpu_drawn:
            painter.fillRect(0, 0, target_w, target_h, QColor("#0d1017"))

        if not self.images:
            painter.setPen(QColor("#64748b"))
            painter.setFont(QFont("Segoe UI", 11))
            painter.drawText(QRectF(0, 0, target_w, target_h), Qt.AlignmentFlag.AlignCenter, "Select a shot & version to begin review")
            return

        cx, cy = target_w / 2.0, target_h / 2.0
        painter.save()
        painter.translate(cx + self.pan_x, cy + self.pan_y)
        painter.scale(self.scale, self.scale)
        painter.translate(-cx, -cy)

        if self.compare_mode == "side" and len(self.images) >= 2:
            count = min(6, len(self.images))
            cols = 2 if count <= 4 else 3
            rows = 1 if count <= 2 else 2
            pad = 4.0
            cell_w = (target_w - pad * (cols + 1)) / cols
            cell_h = (target_h - pad * (rows + 1)) / rows
            for idx in range(count):
                r, c = divmod(idx, cols)
                rect = QRectF(pad + c * (cell_w + pad), pad + r * (cell_h + pad), cell_w, cell_h)
                if not gpu_drawn:
                    painter.fillRect(rect, QColor("#111520"))
                painter.setPen(QPen(QColor("#263042"), 1.0))
                painter.drawRect(rect)
                im, lbl = self.images[idx]
                if not gpu_drawn and not im.isNull():
                    pm = self._to_cached_pixmap(im)
                    ratio = min(rect.width() / max(1, pm.width()), rect.height() / max(1, pm.height()))
                    dw, dh = pm.width() * ratio, pm.height() * ratio
                    dst = QRectF(rect.x() + (rect.width() - dw) / 2.0, rect.y() + (rect.height() - dh) / 2.0, dw, dh)
                    painter.fillRect(dst, QColor("#000000"))
                    painter.drawPixmap(dst, pm, QRectF(0, 0, pm.width(), pm.height()))
                # Tile badge
                if lbl:
                    b_rect = QRectF(rect.x() + 6, rect.y() + 6, min(rect.width() - 12, 240), 20)
                    painter.fillRect(b_rect, QColor(12, 15, 23, 195))
                    painter.setPen(QColor("#f8fafc"))
                    painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                    painter.drawText(b_rect.adjusted(6, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, lbl)

        elif self.compare_mode == "wipe" and len(self.images) >= 2:
            mr = self.get_media_content_rect()
            split_x = target_w * (self.wipe_percent / 100.0)
            if not gpu_drawn:
                pm_a = self._to_cached_pixmap(self.images[0][0]) if not self.images[0][0].isNull() else QPixmap()
                pm_b = self._to_cached_pixmap(self.images[1][0]) if not self.images[1][0].isNull() else QPixmap()
                if not pm_a.isNull():
                    painter.fillRect(mr, QColor("#000000"))
                    painter.drawPixmap(mr, pm_a, QRectF(0, 0, pm_a.width(), pm_a.height()))
                if not pm_b.isNull():
                    painter.save()
                    painter.setClipRect(QRectF(split_x, 0, target_w - split_x, target_h))
                    painter.fillRect(mr, QColor("#000000"))
                    painter.drawPixmap(mr, pm_b, QRectF(0, 0, pm_b.width(), pm_b.height()))
                    painter.restore()
            painter.setPen(QPen(QColor("#1e293b"), 1.0 / max(0.25, self.scale)))
            painter.drawRect(mr)
            painter.setPen(QPen(QColor("#ef4444"), 2.0 / max(0.25, self.scale)))
            painter.drawLine(QPointF(split_x, 0), QPointF(split_x, target_h))
        else:
            im = self.images[0][0]
            if not im.isNull():
                mr = self.get_media_content_rect()
                if not gpu_drawn:
                    pm = self._to_cached_pixmap(im)
                    painter.fillRect(mr, QColor("#000000"))
                    painter.drawPixmap(mr, pm, QRectF(0, 0, pm.width(), pm.height()))
                painter.setPen(QPen(QColor("#1e293b"), 1.0 / max(0.25, self.scale)))
                painter.drawRect(mr)

        # Draw ONLY strokes belonging to self.current_frame (per-frame annotations!)
        mr = self.get_media_content_rect()
        all_strokes = [
            st for st in self.stored_strokes
            if st.get("frame") is None or int(st.get("frame")) == self.current_frame
        ]
        if self._live_stroke is not None:
            all_strokes.append(self._live_stroke)
        for st in all_strokes:
            pts = st.get("points") or []
            if not pts:
                continue
            col = QColor(st.get("color") or "#ff2d2d")
            sw = float(st.get("width") or 3.0)
            pen = QPen(col, sw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            if st.get("type") == "arrow" and len(pts) >= 2:
                p0, p1 = pts[0], pts[-1]
                sx, sy = mr.x() + p0[0] * mr.width(), mr.y() + p0[1] * mr.height()
                ex, ey = mr.x() + p1[0] * mr.width(), mr.y() + p1[1] * mr.height()
                painter.drawLine(QPointF(sx, sy), QPointF(ex, ey))
                hl = max(12.0, sw * 4.5)
                ang = math.atan2(ey - sy, ex - sx)
                painter.drawLine(QPointF(ex, ey), QPointF(ex - hl * math.cos(ang - math.pi / 6), ey - hl * math.sin(ang - math.pi / 6)))
                painter.drawLine(QPointF(ex, ey), QPointF(ex - hl * math.cos(ang + math.pi / 6), ey - hl * math.sin(ang + math.pi / 6)))
            else:
                for i in range(1, len(pts)):
                    p0, p1 = pts[i - 1], pts[i]
                    painter.drawLine(
                        QPointF(mr.x() + p0[0] * mr.width(), mr.y() + p0[1] * mr.height()),
                        QPointF(mr.x() + p1[0] * mr.width(), mr.y() + p1[1] * mr.height()),
                    )

        painter.restore()

        # Crisp bottom-left HUD overlay (unscaled)
        if include_hud and self.hud_title:
            hud_rect = QRectF(12, target_h - 54, min(target_w - 24, 460), 42)
            painter.setBrush(QColor(15, 20, 30, 210))
            painter.setPen(QPen(QColor("#2e3a50"), 1.0))
            painter.drawRoundedRect(hud_rect, 6, 6)
            painter.setPen(QColor("#f8fafc"))
            painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            painter.drawText(hud_rect.adjusted(10, 4, -10, -20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.hud_title)
            painter.setPen(QColor("#94a3b8"))
            painter.setFont(QFont("Segoe UI", 8))
            painter.drawText(hud_rect.adjusted(10, 22, -10, -4), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.hud_meta)

        if include_hud and self.room_health_text:
            hr = QRectF(target_w - 210, 12, 198, 28)
            painter.setBrush(QColor(15, 20, 30, 215))
            painter.setPen(QPen(QColor("#16a34a"), 1.0))
            painter.drawRoundedRect(hr, 6, 6)
            painter.setPen(QColor("#4ade80"))
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            painter.drawText(hr.adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.room_health_text)

        # Top-left Channel (ALPHA) & Active Color/LUT indicator badges
        if include_hud and (self.channel_mode == "ALPHA" or self.color_badge_text):
            bx = 12.0
            if self.channel_mode == "ALPHA":
                ar = QRectF(bx, 12, 74, 24)
                painter.setBrush(QColor(180, 83, 9, 225))
                painter.setPen(QPen(QColor("#f59e0b"), 1.0))
                painter.drawRoundedRect(ar, 5, 5)
                painter.setPen(QColor("#fef3c7"))
                painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                painter.drawText(ar, Qt.AlignmentFlag.AlignCenter, "ALPHA (A)")
                bx += 82.0
            if self.color_badge_text:
                bw = min(260.0, max(96.0, len(self.color_badge_text) * 6.8 + 20.0))
                cr = QRectF(bx, 12, bw, 24)
                painter.setBrush(QColor(15, 23, 42, 215))
                painter.setPen(QPen(QColor("#38bdf8"), 1.0))
                painter.drawRoundedRect(cr, 5, 5)
                painter.setPen(QColor("#7dd3fc"))
                painter.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                painter.drawText(cr.adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.color_badge_text)

    def paintGL(self):
        if not HAS_OPENGL or not self._gl_ready or self._gl_funcs is None:
            painter = QPainter(self)
            self._paint_scene(painter, self.width(), self.height(), include_hud=True, gpu_drawn=False)
            painter.end()
            return

        w, h = float(max(1, self.width())), float(max(1, self.height()))
        f = self._gl_funcs
        GL_COLOR_BUFFER_BIT = 0x00004000
        f.glClearColor(13.0 / 255.0, 16.0 / 255.0, 23.0 / 255.0, 1.0)
        f.glClear(GL_COLOR_BUFFER_BIT)
        self._sync_gl_lut_texture()

        if self.images:
            if self.compare_mode == "side" and len(self.images) >= 2:
                count = min(6, len(self.images))
                cols = 2 if count <= 4 else 3
                rows = 1 if count <= 2 else 2
                pad = 4.0
                cell_w = (w - pad * (cols + 1)) / cols
                cell_h = (h - pad * (rows + 1)) / rows
                for idx in range(count):
                    r, c = divmod(idx, cols)
                    rect = QRectF(pad + c * (cell_w + pad), pad + r * (cell_h + pad), cell_w, cell_h)
                    im = self.images[idx][0]
                    if not im.isNull():
                        ratio = min(rect.width() / max(1, im.width()), rect.height() / max(1, im.height()))
                        dw, dh = im.width() * ratio, im.height() * ratio
                        dst = QRectF(rect.x() + (rect.width() - dw) / 2.0, rect.y() + (rect.height() - dh) / 2.0, dw, dh)
                        self._draw_gl_quad(im, dst, w, h)
            elif self.compare_mode == "wipe" and len(self.images) >= 2:
                mr = self.get_media_content_rect()
                split_x = w * (self.wipe_percent / 100.0)
                if not self.images[0][0].isNull():
                    self._draw_gl_quad(self.images[0][0], mr, w, h, scissor_x0=0.0, scissor_x1=split_x)
                if not self.images[1][0].isNull():
                    self._draw_gl_quad(self.images[1][0], mr, w, h, scissor_x0=split_x, scissor_x1=w)
            else:
                im = self.images[0][0]
                if not im.isNull():
                    self._draw_gl_quad(im, self.get_media_content_rect(), w, h)

        # Draw crisp vector overlays (annotations, HUD, tile badges, wipe line) on top of GPU quads
        painter = QPainter(self)
        self._paint_scene(painter, self.width(), self.height(), include_hud=True, gpu_drawn=True)
        painter.end()

    def paintEvent(self, event):
        if HAS_OPENGL:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        self._paint_scene(painter, self.width(), self.height(), include_hud=True, gpu_drawn=False)
        painter.end()

    def capture_annotated_png(self) -> bytes:
        from PySide6.QtCore import QBuffer, QIODevice
        if HAS_OPENGL and self._gl_ready:
            img = self.grabFramebuffer()
        else:
            img = QImage(max(1, self.width()), max(1, self.height()), QImage.Format.Format_ARGB32)
            p = QPainter(img)
            self._paint_scene(p, img.width(), img.height(), include_hud=False, gpu_drawn=False)
            p.end()
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        img.save(buf, "PNG")
        return bytes(buf.data())

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        factor = 1.15 if delta > 0 else (1.0 / 1.15)
        self.scale = max(0.1, min(15.0, self.scale * factor))
        self.update()
        self.view_changed.emit(False)
        event.accept()

    def mousePressEvent(self, event):
        pos = event.position()
        # Middle-click OR Alt+Left-click -> Pan
        if event.button() == Qt.MouseButton.MiddleButton or (
            event.button() == Qt.MouseButton.LeftButton and (event.modifiers() & Qt.KeyboardModifier.AltModifier)
        ):
            self._is_panning = True
            self._pan_start = pos
            self._pan_origin = QPointF(self.pan_x, self.pan_y)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return

        # Wipe drag if near split line in wipe mode & not drawing
        if event.button() == Qt.MouseButton.LeftButton and self.compare_mode == "wipe" and self.draw_mode == "none":
            u = self._widget_to_unscaled(pos)
            split_x = self.width() * (self.wipe_percent / 100.0)
            if abs(u.x() - split_x) < 18:
                self._is_dragging_wipe = True
                self.setCursor(Qt.CursorShape.SplitHCursor)
                event.accept()
                return

        if event.button() == Qt.MouseButton.LeftButton and self.draw_mode in ("draw", "arrow"):
            npt = self._to_norm(pos)
            self._live_stroke = {
                "type": self.draw_mode,
                "color": self.draw_color,
                "width": float(self.draw_width),
                "frame": self.current_frame,
                "points": [npt],
            }
            self._last_live_push = time.time()
            self.update()
            event.accept()

    def mouseMoveEvent(self, event):
        pos = event.position()
        if self._is_panning:
            self.pan_x = self._pan_origin.x() + (pos.x() - self._pan_start.x())
            self.pan_y = self._pan_origin.y() + (pos.y() - self._pan_start.y())
            self.update()
            self.view_changed.emit(False)
            return

        if self._is_dragging_wipe:
            u = self._widget_to_unscaled(pos)
            pct = max(0, min(100, int(round((u.x() / max(1.0, self.width())) * 100.0))))
            self.wipe_percent = pct
            self.update()
            self.wipe_changed.emit(pct)
            return

        if self._live_stroke is not None:
            npt = self._to_norm(pos)
            if self._live_stroke["type"] == "arrow":
                if len(self._live_stroke["points"]) == 1:
                    self._live_stroke["points"].append(npt)
                else:
                    self._live_stroke["points"][-1] = npt
            else:
                self._live_stroke["points"].append(npt)
                now = time.time()
                if now - self._last_live_push > 0.09 and len(self._live_stroke["points"]) >= 2:
                    self._last_live_push = now
                    chunk = {
                        "type": "draw",
                        "color": self._live_stroke["color"],
                        "width": float(self._live_stroke.get("width") or self.draw_width),
                        "frame": self.current_frame,
                        "points": list(self._live_stroke["points"]),
                    }
                    self.stored_strokes.append(chunk)
                    self.stroke_finished.emit(chunk)
                    self._live_stroke["points"] = [self._live_stroke["points"][-1]]
            self.update()

    def mouseReleaseEvent(self, event):
        if self._is_panning:
            self._is_panning = False
            self.setCursor(Qt.CursorShape.CrossCursor if self.draw_mode != "none" else Qt.CursorShape.ArrowCursor)
            self.view_changed.emit(True)
            return

        if self._is_dragging_wipe:
            self._is_dragging_wipe = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            return

        if self._live_stroke is not None:
            st = self._live_stroke
            self._live_stroke = None
            if len(st["points"]) >= 2:
                self.stored_strokes.append(st)
                self.stroke_finished.emit(st)
            self.update()


# =============================================================================
# LIVE SCREENING ROOM CLIENT + HOST MEDIA BRIDGE (100% COMPATIBLE WITH RELAY)
# =============================================================================
class RelayRoomClient(QObject):
    room_update = Signal(dict)      # {"members": ..., "state": ..., "strokes": ..., "rtt_ms": int}
    room_status = Signal(str, bool) # status_text, is_connected

    def __init__(self, backend: ProjectBackend, parent=None):
        super().__init__(parent)
        self.backend = backend
        self.client_id = "qt_" + uuid.uuid4().hex[:8]
        self.room_id = ""
        self.last_seq = -1
        self._stop_evt = threading.Event()
        self._bridge_stop = None

    def _opener(self, base):
        if "127.0.0.1" in base or "localhost" in base:
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener()

    def _post(self, path, payload, timeout=10):
        base = self.backend.get_relay_base_url()
        if not base:
            return {"ok": False, "error": "Relay URL is not configured in Jarvis VFX Launcher."}
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(base + path, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with self._opener(base).open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error": f"HTTP {e.code}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def create_room(self, initial_state):
        self.leave_room()
        payload = {
            "client_id": self.client_id,
            "user": self.backend.current_user(),
            "state": initial_state,
            "users": self.backend.load_users_raw(),
        }
        res = self._post("/relay/review/create", payload)
        if res.get("ok") and res.get("room_id"):
            self.room_id = res["room_id"]
            self.last_seq = int(res.get("seq", 0))
            self._start_media_bridge(self.room_id)
            self._start_poll()
            self.room_status.emit(f"Room {self.room_id} (Host)", True)
        return res

    def join_room(self, room_id):
        self.leave_room()
        rid = (room_id or "").strip().upper()
        if not rid:
            return {"ok": False, "error": "Enter a Room ID."}
        res = self._post("/relay/review/join", {
            "room_id": rid, "client_id": self.client_id, "user": self.backend.current_user()
        })
        if res.get("ok"):
            self.room_id = res.get("room_id", rid)
            self.last_seq = int(res.get("seq", 0))
            self._start_poll()
            self.room_status.emit(f"Room {self.room_id} (Live)", True)
        return res

    def leave_room(self):
        rid = self.room_id
        self.room_id = ""
        self._stop_evt.set()
        if self._bridge_stop is not None:
            self._bridge_stop.set()
            self._bridge_stop = None
        if rid:
            threading.Thread(
                target=self._post,
                args=("/relay/review/leave", {"room_id": rid, "client_id": self.client_id}),
                daemon=True,
            ).start()
        self.room_status.emit("Disconnected", False)

    def push_async(self, opts):
        if not self.room_id:
            return
        payload = dict(opts)
        payload["room_id"] = self.room_id
        payload["client_id"] = self.client_id
        payload["user"] = self.backend.current_user()

        def _work():
            res = self._post("/relay/review/push", payload, timeout=8)
            if isinstance(res, dict) and res.get("seq", 0) > self.last_seq:
                self.last_seq = res["seq"]

        threading.Thread(target=_work, daemon=True).start()

    def _start_poll(self):
        self._stop_evt = threading.Event()
        stop_evt = self._stop_evt
        rid = self.room_id

        def _loop():
            base = self.backend.get_relay_base_url()
            opener = self._opener(base)
            user_q = urllib.parse.quote(self.backend.current_user())
            while not stop_evt.is_set() and self.room_id == rid:
                t0 = time.perf_counter()
                try:
                    url = f"{base}/relay/review/poll?room_id={urllib.parse.quote(rid)}&client_id={urllib.parse.quote(self.client_id)}&since={self.last_seq}&user={user_q}"
                    with opener.open(url, timeout=18) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                    rtt = int((time.perf_counter() - t0) * 1000)
                    if stop_evt.is_set():
                        break
                    if res.get("ok"):
                        if res.get("seq", 0) > self.last_seq:
                            self.last_seq = res["seq"]
                        res["rtt_ms"] = rtt
                        self.room_update.emit(res)
                except Exception:
                    if stop_evt.is_set():
                        break
                    time.sleep(0.8)

        threading.Thread(target=_loop, daemon=True).start()

    def _start_media_bridge(self, room_id):
        base = self.backend.get_relay_base_url()
        if not base:
            return
        stop_evt = threading.Event()
        self._bridge_stop = stop_evt

        def _worker():
            opener = self._opener(base)
            while not stop_evt.is_set():
                try:
                    poll_url = f"{base}/relay/review/media_poll?room_id={urllib.parse.quote(room_id)}"
                    with opener.open(poll_url, timeout=20) as resp:
                        if resp.status == 204:
                            continue
                        job = json.loads(resp.read().decode("utf-8"))
                    req_id = job.get("req_id") or ""
                    rel_path = (job.get("path") or "").replace("\\", "/").lstrip("/")
                    src_path = os.path.abspath(os.path.join(self.backend.project_dir, rel_path))
                    status = 200
                    ctype = "application/octet-stream"
                    body = b""
                    if os.path.commonpath([self.backend.project_dir, src_path]) != self.backend.project_dir or not os.path.isfile(src_path):
                        status = 404
                    else:
                        ext = os.path.splitext(src_path)[1].lower()
                        if ext in HDR_EXTS:
                            proxy = self.backend.get_hdr_proxy_path(rel_path)
                            if proxy and os.path.isfile(proxy):
                                with open(proxy, "rb") as pf:
                                    body = pf.read()
                                ctype = "image/jpeg"
                            else:
                                status = 500
                        else:
                            ctype = mimetypes.guess_type(src_path)[0] or "application/octet-stream"
                            with open(src_path, "rb") as mf:
                                body = mf.read()
                    r_req = urllib.request.Request(
                        f"{base}/relay/review/media_reply",
                        data=body,
                        headers={
                            "X-Room-Id": room_id,
                            "X-Req-Id": req_id,
                            "X-Reply-Status": str(status),
                            "X-Reply-Content-Type": ctype,
                        },
                        method="POST",
                    )
                    opener.open(r_req, timeout=20).close()
                except Exception:
                    if stop_evt.is_set():
                        break
                    time.sleep(0.5)

        for _ in range(4):
            threading.Thread(target=_worker, daemon=True).start()


# =============================================================================
# MAIN NATIVE QT PIPEREVIEW WINDOW
# =============================================================================
DARK_QSS = """
QMainWindow, QWidget { background-color: #0f141e; color: #e2e8f0; font-family: "Segoe UI", sans-serif; font-size: 12px; }
QLabel { background-color: transparent; color: #cbd5e1; border: none; }
QFrame#panel { background-color: #161c28; border: 1px solid #263042; border-radius: 8px; }
QFrame#toolbar { background-color: #161c28; border-bottom: 1px solid #263042; }
QFrame#playbar { background-color: #161c28; border-top: 1px solid #263042; }
QPushButton { background-color: #242e40; color: #e2e8f0; border: 1px solid #334155; border-radius: 5px; padding: 4px 10px; font-weight: 600; }
QPushButton:hover { background-color: #314059; color: #ffffff; }
QPushButton:checked { background-color: #0284c7; color: #ffffff; border-color: #38bdf8; }
QPushButton#primary { background-color: #0284c7; color: #ffffff; border: none; }
QPushButton#primary:hover { background-color: #0369a1; }
QPushButton#danger { background-color: #7f1d1d; color: #fecaca; border: 1px solid #991b1b; }
QPushButton#danger:hover { background-color: #dc2626; color: #ffffff; }
QPushButton#amber { background-color: #b45309; color: #ffffff; border: 1px solid #f59e0b; }
QPushButton#amber:hover { background-color: #d97706; }
QComboBox, QLineEdit, QSpinBox, QTextEdit {
    background-color: #0b0f17; color: #f8fafc; border: 1px solid #334155; border-radius: 5px; padding: 3px 6px;
}
QLineEdit:focus, QComboBox:focus, QTextEdit:focus { border-color: #38bdf8; }
QListWidget, QTreeWidget { background-color: #0d111a; border: 1px solid #263042; border-radius: 6px; outline: none; }
QListWidget::item, QTreeWidget::item { padding: 5px 6px; border-radius: 4px; margin: 1px 2px; }
QListWidget::item:selected { background-color: #134e8a; color: #ffffff; }
QTreeWidget::item:selected { background-color: #1a2d47; }
QListWidget::item:hover, QTreeWidget::item:hover { background-color: #1e293b; }
QSlider::groove:horizontal { height: 6px; background: #0b0f17; border-radius: 3px; border: 1px solid #263042; }
QSlider::handle:horizontal { width: 12px; margin: -4px 0; border-radius: 6px; background: #38bdf8; }
QSlider::sub-page:horizontal { background: #0284c7; border-radius: 3px; }
"""


class _PreserveColorDelegate(QStyledItemDelegate):
    """Keeps Approved (green), Omit (red strikethrough), and Hold (red) text colors visible even when selected."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        fg = index.data(Qt.ItemDataRole.ForegroundRole)
        if fg is not None:
            col = fg.color() if hasattr(fg, "color") else QColor(fg)
            if col.isValid():
                option.palette.setColor(option.palette.ColorRole.HighlightedText, col)
                option.palette.setColor(option.palette.ColorRole.Text, col)


class RangeTimelineSlider(QWidget):
    """Pro VFX Frame-Ruler Timeline with real frame numbers, tick marks, cache bar, In/Out range & instant scrubbing."""
    sliderMoved = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._min = 0
        self._max = 0
        self._val = 0
        self.start_frame = 1
        self.in_frame = None
        self.out_frame = None
        self.cache_ratio = 0.0
        self._dragging = False
        self.setMinimumHeight(34)
        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def minimum(self):
        return self._min

    def maximum(self):
        return self._max

    def value(self):
        return self._val

    def setRange(self, lo, hi):
        self._min = int(lo)
        self._max = max(self._min, int(hi))
        self._val = max(self._min, min(self._val, self._max))
        self.update()

    def setValue(self, val):
        v = max(self._min, min(int(val), self._max))
        if v != self._val:
            self._val = v
            self.update()

    def set_start_frame(self, sf):
        self.start_frame = max(0, int(sf))
        self.update()

    def set_cache_ratio(self, ratio):
        self.cache_ratio = max(0.0, min(1.0, float(ratio)))
        self.update()

    def set_in_out(self, in_f, out_f):
        self.in_frame = in_f
        self.out_frame = out_f
        self.update()

    def _x_to_val(self, x: float) -> int:
        pad = 10.0
        usable = max(1.0, float(self.width()) - pad * 2.0)
        ratio = max(0.0, min(1.0, (x - pad) / usable))
        return int(round(self._min + ratio * max(0, self._max - self._min)))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._max > self._min:
            self._dragging = True
            v = self._x_to_val(event.position().x())
            self._val = v
            self.update()
            self.sliderMoved.emit(v)
            event.accept()

    def mouseMoveEvent(self, event):
        if self._dragging and self._max > self._min:
            v = self._x_to_val(event.position().x())
            if v != self._val:
                self._val = v
                self.update()
                self.sliderMoved.emit(v)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self._dragging:
            self._dragging = False
            event.accept()

    def paintEvent(self, event):
        w = float(max(1, self.width()))
        h = float(max(1, self.height()))
        pad = 10.0
        usable = max(1.0, w - pad * 2.0)
        span = max(1, self._max - self._min)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Dark studio ruler track background
        p.fillRect(QRectF(0, 0, w, h), QColor("#0b0f17"))
        p.setPen(QPen(QColor("#1e293b"), 1.0))
        p.drawLine(QPointF(0, 0.5), QPointF(w, 0.5))
        p.drawLine(QPointF(0, h - 0.5), QPointF(w, h - 0.5))

        # Baseline rail & integrated green RAM cache bar
        rail_y = h - 5.0
        p.fillRect(QRectF(pad, rail_y, usable, 3.0), QColor("#1e293b"))
        if self.cache_ratio > 0.0:
            p.fillRect(QRectF(pad, rail_y, usable * self.cache_ratio, 3.0), QColor("#22c55e"))

        # Amber In/Out highlight band
        if self.in_frame is not None or self.out_frame is not None:
            lo = max(self._min, min(self.in_frame if self.in_frame is not None else self._min, self._max))
            hi = max(lo, min(self.out_frame if self.out_frame is not None else self._max, self._max))
            x1 = pad + ((lo - self._min) / span) * usable
            x2 = pad + ((hi - self._min) / span) * usable
            p.fillRect(QRectF(x1, 1.0, max(2.0, x2 - x1), rail_y - 1.0), QColor(245, 158, 11, 45))
            p.fillRect(QRectF(x1, rail_y, max(2.0, x2 - x1), 3.0), QColor("#f59e0b"))
            p.setPen(QPen(QColor("#fbbf24"), 2.0))
            if self.in_frame is not None:
                p.drawLine(QPointF(x1, 2.0), QPointF(x1, h - 2.0))
            if self.out_frame is not None:
                p.drawLine(QPointF(x2, 2.0), QPointF(x2, h - 2.0))

        # Dynamic frame tick marks + readable frame numbers (1001, 1005, 1009...)
        total_frames = (self._max - self._min) + 1
        if total_frames >= 2:
            px_per_frame = usable / span
            # Choose nice major step so labels are ~64-110px apart and never collide
            nice_steps = (1, 2, 4, 5, 10, 20, 25, 50, 100, 200, 500)
            major_step = nice_steps[-1]
            for stp in nice_steps:
                if stp * px_per_frame >= 62.0:
                    major_step = stp
                    break
            minor_step = 1 if px_per_frame >= 7.0 else max(1, major_step // 4)

            p.setFont(QFont("Consolas", 8))
            for idx in range(0, total_frames, minor_step):
                fx = pad + (idx / span) * usable
                is_major = (idx % major_step == 0) or (idx == 0)
                if is_major:
                    p.setPen(QPen(QColor("#475569"), 1.0))
                    p.drawLine(QPointF(fx, 3.0), QPointF(fx, rail_y - 1.0))
                    fnum = self.start_frame + idx
                    p.setPen(QColor("#94a3b8"))
                    p.drawText(QRectF(fx + 3.0, 2.0, 56.0, 14.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, str(fnum))
                else:
                    p.setPen(QPen(QColor("#334155"), 1.0))
                    p.drawLine(QPointF(fx, rail_y - 7.0), QPointF(fx, rail_y - 1.0))

        # Playhead vertical needle + glowing handle cap
        if self._max >= self._min:
            px = pad + (((self._val - self._min) / span) * usable if self._max > self._min else 0.0)
            p.setPen(QPen(QColor("#38bdf8"), 2.0))
            p.drawLine(QPointF(px, 1.0), QPointF(px, h - 1.0))
            p.setBrush(QColor("#38bdf8"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(QRectF(px - 4.0, 1.0, 8.0, 5.0), 2.0, 2.0)

        p.end()


class PipeReviewWindow(QMainWindow):
    def __init__(self, project_dir):
        super().__init__()
        self.backend = ProjectBackend(project_dir)
        self.proj_name = os.path.basename(self.backend.project_dir)
        self.setWindowTitle(f"Jarvis PipeReview — {self.proj_name}")
        self.resize(1440, 860)
        self.setStyleSheet(DARK_QSS)

        ico_files = glob.glob(os.path.join(_PIPE_DIR, "icon", "*.ico"))
        if ico_files:
            self.setWindowIcon(QIcon(ico_files[0]))

        self.project_data = {}
        self.playlists = []
        self.active_seq = ""
        self.active_shot = ""
        self.active_medias = []        # up to 6 items for single/side/wipe
        self.is_cut_mode = False
        self.cut_segments = []         # [{"seq", "shot", "media", "start", "end", "len", "video_idx"}]
        self.compare_mode = "single"

        self.fps = 24
        self.play_mode = "loop"        # loop | bounce | once
        self.play_dir = 1
        self.is_playing = False
        self.max_frames = 0
        self.cur_frame = 0
        self.in_frame = None
        self.out_frame = None
        self._applying_remote = False

        self.cache = FrameCacheManager(self.backend, max_frames=300)
        self.cache.frame_ready.connect(self._on_cache_frame_ready)
        self.cache.cache_progress.connect(self._on_cache_progress)

        self.thumbs = ThumbnailLoader(self.backend, self)
        self.thumbs.thumb_ready.connect(self._on_thumb_ready)
        self._version_items_by_key = {}

        # Up to 6 reusable native video streams (coalesced repaint timer prevents 4-up MP4 repaint storms)
        self._video_repaint_timer = QTimer(self)
        self._video_repaint_timer.setSingleShot(True)
        self._video_repaint_timer.timeout.connect(self._refresh_viewport_images)
        self.video_streams = [VideoStream(self) for _ in range(6)]
        for vs in self.video_streams:
            vs.frame_updated.connect(self._schedule_video_repaint)
            vs.duration_ready.connect(self._on_video_duration_ready)

        self.play_timer = QTimer(self)
        self.play_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.play_timer.timeout.connect(self._on_play_tick)

        self._room_push_timer = QTimer(self)
        self._room_push_timer.setSingleShot(True)
        self._room_push_timer.timeout.connect(self._push_room_state_now)

        self.room = RelayRoomClient(self.backend, self)
        self.room.room_update.connect(self._on_room_update)
        self.room.room_status.connect(self._on_room_status)

        self._build_ui()
        self._setup_shortcuts()
        self._apply_active_color_config(reload_frames=False)
        _enable_dark_title_bar(self)

        # Load project data & playlists immediately
        self.reload_project()

    def _schedule_video_repaint(self):
        if len(self.active_medias) <= 1:
            self._refresh_viewport_images()
        elif not self._video_repaint_timer.isActive():
            self._video_repaint_timer.start(16)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        main_lay = QVBoxLayout(root)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # --- TOP TOOLBAR ---
        tb = QFrame()
        tb.setObjectName("toolbar")
        tb.setFixedHeight(46)
        self.toolbar_frame = tb
        tbl = QHBoxLayout(tb)
        tbl.setContentsMargins(12, 6, 12, 6)
        tbl.setSpacing(6)

        self.lbl_context = QLabel(f"🎬 {self.proj_name}")
        self.lbl_context.setStyleSheet("font-weight: 700; color: #38bdf8; font-size: 13px;")
        tbl.addWidget(self.lbl_context)

        tbl.addSpacing(8)
        self.btn_compare = QToolButton()
        self.btn_compare.setText("⊞ Compare: Single")
        self.btn_compare.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_compare.setToolTip("Compare Modes (Shortcuts: 1=Single, 2=Side-by-Side, 3=A/B Wipe, C=Cycle)")
        self.btn_compare.setStyleSheet("""
            QToolButton {
                background-color: #242e40; color: #f8fafc; border: 1px solid #334155;
                border-radius: 5px; padding: 4px 10px; font-weight: 600;
            }
            QToolButton:hover { background-color: #314059; border-color: #38bdf8; }
            QToolButton::menu-indicator { image: none; }
        """)
        cmp_menu = QMenu(self)
        self._cmp_actions = {}
        for mode, lbl in (("single", "Single  (1)"), ("side", "Side-by-Side  (2)"), ("wipe", "A/B Wipe  (3)")):
            act = cmp_menu.addAction(lbl)
            act.setCheckable(True)
            act.setChecked(mode == "single")
            act.triggered.connect(lambda _=False, m=mode: self.set_compare_mode(m))
            self._cmp_actions[mode] = act
        self.btn_compare.setMenu(cmp_menu)
        tbl.addWidget(self.btn_compare)

        tbl.addSpacing(6)
        tbl.addWidget(QLabel("Draw:"))
        self.btn_draw = QPushButton("✎")
        self.btn_draw.setCheckable(True)
        self.btn_draw.setFixedWidth(34)
        self.btn_draw.clicked.connect(lambda: self.set_draw_mode("none" if self.viewport.draw_mode == "draw" else "draw"))
        tbl.addWidget(self.btn_draw)

        self.btn_arrow = QPushButton("↗")
        self.btn_arrow.setCheckable(True)
        self.btn_arrow.setFixedWidth(34)
        self.btn_arrow.clicked.connect(lambda: self.set_draw_mode("none" if self.viewport.draw_mode == "arrow" else "arrow"))
        tbl.addWidget(self.btn_arrow)

        self.btn_color = QPushButton("")
        self.btn_color.setFixedSize(26, 26)
        self.btn_color.setStyleSheet("background-color: #ff2d2d; border: 1px solid #94a3b8; border-radius: 4px;")
        self.btn_color.clicked.connect(self._pick_draw_color)
        tbl.addWidget(self.btn_color)

        self.cmb_stroke_size = QComboBox()
        self.cmb_stroke_size.addItems(["1px", "2px", "3px", "5px", "8px", "12px", "16px"])
        self.cmb_stroke_size.setCurrentText("3px")
        self.cmb_stroke_size.setFixedWidth(60)
        self.cmb_stroke_size.setToolTip("Pen & Arrow Thickness")
        self.cmb_stroke_size.currentTextChanged.connect(
            lambda t: setattr(self.viewport, "draw_width", float(t.replace("px", "") or 3))
        )
        tbl.addWidget(self.cmb_stroke_size)

        btn_clear_draw = QPushButton("🗑")
        btn_clear_draw.setFixedWidth(34)
        btn_clear_draw.setToolTip("Clear Current Frame Annotations")
        btn_clear_draw.clicked.connect(self._clear_annotations_local)
        tbl.addWidget(btn_clear_draw)

        tbl.addSpacing(8)
        tbl.addWidget(QLabel("Exp:"))
        self.sl_exp = QSlider(Qt.Orientation.Horizontal)
        self.sl_exp.setRange(20, 250)
        self.sl_exp.setValue(100)
        self.sl_exp.setFixedWidth(72)
        self.sl_exp.valueChanged.connect(self._on_color_slider)
        tbl.addWidget(self.sl_exp)

        tbl.addWidget(QLabel("Con:"))
        self.sl_con = QSlider(Qt.Orientation.Horizontal)
        self.sl_con.setRange(20, 250)
        self.sl_con.setValue(100)
        self.sl_con.setFixedWidth(72)
        self.sl_con.valueChanged.connect(self._on_color_slider)
        tbl.addWidget(self.sl_con)

        btn_reset_col = QPushButton("Reset")
        btn_reset_col.setToolTip("Reset Exposure, Contrast, Zoom & Pan (F)")
        btn_reset_col.clicked.connect(self._reset_all_view)
        tbl.addWidget(btn_reset_col)

        self.btn_alpha = QPushButton("A")
        self.btn_alpha.setCheckable(True)
        self.btn_alpha.setFixedWidth(28)
        self.btn_alpha.setToolTip("Toggle Alpha Channel / RGB (Hotkey: A)")
        self.btn_alpha.clicked.connect(self._toggle_alpha_channel)
        tbl.addWidget(self.btn_alpha)

        self.btn_color_cfg = QPushButton("🎨 Color: Off")
        self.btn_color_cfg.setToolTip(
            "Left-click: Toggle Color Management ON / OFF\n"
            "Right-click: Open Color / ACES / OCIO / LUT Settings (remembered across all projects)"
        )
        self.btn_color_cfg.clicked.connect(self._toggle_color_management)
        self.btn_color_cfg.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_color_cfg.customContextMenuRequested.connect(lambda _pos: self._open_color_settings_dialog())
        tbl.addWidget(self.btn_color_cfg)

        tbl.addStretch()

        tbl.addWidget(QLabel("FPS:"))
        self.ed_fps = QLineEdit("24")
        self.ed_fps.setValidator(QIntValidator(1, 240, self))
        self.ed_fps.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ed_fps.setFixedSize(46, 26)
        self.ed_fps.editingFinished.connect(self._on_fps_edited)
        tbl.addWidget(self.ed_fps)

        self.cmb_playmode = QComboBox()
        self.cmb_playmode.addItems(["Loop", "Bounce", "Once"])
        self.cmb_playmode.setFixedWidth(78)
        self.cmb_playmode.currentTextChanged.connect(lambda t: setattr(self, "play_mode", t.lower()))
        tbl.addWidget(self.cmb_playmode)

        tbl.addWidget(QLabel("Cache:"))
        self.ed_cache = QLineEdit("300")
        self.ed_cache.setValidator(QIntValidator(30, 5000, self))
        self.ed_cache.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ed_cache.setFixedSize(56, 26)
        self.ed_cache.editingFinished.connect(self._on_cache_edited)
        tbl.addWidget(self.ed_cache)

        self.btn_notes_toggle = QPushButton("📝 Notes")
        self.btn_notes_toggle.setCheckable(True)
        self.btn_notes_toggle.clicked.connect(self._toggle_notes_drawer)
        tbl.addWidget(self.btn_notes_toggle)

        btn_refresh = QPushButton("↻")
        btn_refresh.setFixedWidth(32)
        btn_refresh.setToolTip("Rescan Project Media")
        btn_refresh.clicked.connect(self.reload_project)
        tbl.addWidget(btn_refresh)

        main_lay.addWidget(tb)

        # --- MAIN 4-PANE SPLITTER (freely resizable!) ---
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter = splitter
        splitter.setHandleWidth(5)
        splitter.setStyleSheet("""
            QSplitter::handle { background-color: #1e2636; }
            QSplitter::handle:hover { background-color: #38bdf8; }
        """)

        # 1. LEFT EXPLORER (Projects, Expandable Sequence/Shot Tree, Playlists, Live Screening Room)
        left_w = QWidget()
        self.left_pane = left_w
        left_w.setMinimumWidth(160)
        ll = QVBoxLayout(left_w)
        ll.setContentsMargins(8, 8, 4, 8)
        ll.setSpacing(6)

        proj_row = QHBoxLayout()
        proj_row.addWidget(QLabel("Project:"))
        self.cmb_project = QComboBox()
        self.cmb_project.currentIndexChanged.connect(self._on_project_switched)
        proj_row.addWidget(self.cmb_project, stretch=1)
        ll.addLayout(proj_row)

        left_vsplit = QSplitter(Qt.Orientation.Vertical)
        left_vsplit.setHandleWidth(5)
        left_vsplit.setStyleSheet("""
            QSplitter::handle { background-color: #1e2636; }
            QSplitter::handle:hover { background-color: #38bdf8; }
        """)

        self.tree_shots = QTreeWidget()
        self.tree_shots.setHeaderHidden(True)
        self.tree_shots.setIndentation(14)
        self.tree_shots.setAnimated(True)
        self.tree_shots.setItemDelegate(_PreserveColorDelegate(self.tree_shots))
        self.tree_shots.currentItemChanged.connect(self._on_tree_item_selected)
        self.tree_shots.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree_shots.customContextMenuRequested.connect(self._tree_context_menu)
        left_vsplit.addWidget(self.tree_shots)

        # Playlists panel (vertically resizable)
        pl_wrap = QWidget()
        pl_vlay = QVBoxLayout(pl_wrap)
        pl_vlay.setContentsMargins(0, 4, 0, 0)
        pl_vlay.setSpacing(4)
        pl_hdr = QHBoxLayout()
        pl_lbl = QLabel("Playlists")
        pl_lbl.setStyleSheet("font-weight: 700; color: #94a3b8;")
        pl_hdr.addWidget(pl_lbl)
        pl_hdr.addStretch()
        btn_new_pl = QPushButton("+ New")
        btn_new_pl.setObjectName("primary")
        btn_new_pl.setFixedHeight(22)
        btn_new_pl.clicked.connect(self._create_playlist)
        pl_hdr.addWidget(btn_new_pl)
        pl_vlay.addLayout(pl_hdr)

        self.list_playlists = QListWidget()
        self.list_playlists.itemClicked.connect(self._on_playlist_clicked)
        self.list_playlists.itemDoubleClicked.connect(self._play_playlist_item)
        self.list_playlists.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_playlists.customContextMenuRequested.connect(self._playlist_context_menu)
        pl_vlay.addWidget(self.list_playlists, stretch=1)
        left_vsplit.addWidget(pl_wrap)
        left_vsplit.setSizes([420, 140])
        ll.addWidget(left_vsplit, stretch=1)

        # Live Screening Room Box (visible ONLY in Studio Mode; hidden for Standalone artists)
        room_box = QFrame()
        self.room_box = room_box
        room_box.setObjectName("panel")
        room_box.setVisible(self.backend.is_studio_mode())
        rbl = QVBoxLayout(room_box)
        rbl.setContentsMargins(8, 8, 8, 8)
        rbl.setSpacing(5)
        r_hdr = QLabel("Live Screening Room")
        r_hdr.setStyleSheet("font-weight: 700; color: #38bdf8; border: none;")
        rbl.addWidget(r_hdr)

        self.lbl_room_status = QLabel("Disconnected")
        self.lbl_room_status.setStyleSheet("color: #94a3b8; font-size: 11px; border: none;")
        rbl.addWidget(self.lbl_room_status)

        r_join_row = QHBoxLayout()
        self.ed_room_id = QLineEdit()
        self.ed_room_id.setPlaceholderText("Room ID (RV-...)")
        r_join_row.addWidget(self.ed_room_id, stretch=1)
        self.btn_room_join = QPushButton("Join")
        self.btn_room_join.clicked.connect(self._join_room)
        r_join_row.addWidget(self.btn_room_join)
        rbl.addLayout(r_join_row)

        r_act_row = QHBoxLayout()
        self.btn_room_host = QPushButton("Host Room")
        self.btn_room_host.setObjectName("primary")
        self.btn_room_host.clicked.connect(self._create_room)
        r_act_row.addWidget(self.btn_room_host)

        self.btn_room_leave = QPushButton("Leave")
        self.btn_room_leave.setObjectName("danger")
        self.btn_room_leave.setVisible(False)
        self.btn_room_leave.clicked.connect(self.room.leave_room)
        r_act_row.addWidget(self.btn_room_leave)
        rbl.addLayout(r_act_row)

        self.btn_share_link = QPushButton("🔗 Share Client Link")
        self.btn_share_link.setObjectName("amber")
        self.btn_share_link.setVisible(False)
        self.btn_share_link.clicked.connect(self._copy_client_link)
        rbl.addWidget(self.btn_share_link)

        ll.addWidget(room_box)
        splitter.addWidget(left_w)

        # 2. VERSIONS COLUMN (freely resizable!)
        ver_w = QWidget()
        self.ver_pane = ver_w
        ver_w.setMinimumWidth(180)
        vl = QVBoxLayout(ver_w)
        vl.setContentsMargins(6, 8, 6, 8)
        vl.setSpacing(6)

        cat_row = QHBoxLayout()
        cat_row.setSpacing(6)
        self.cmb_cat = QComboBox()
        self.cmb_cat.addItems(["All", "Flipbook", "Nuke", "Roto", "Plate", "Plate Mov", "Ref"])
        self.cmb_cat.currentTextChanged.connect(self._populate_versions_list)
        cat_row.addWidget(self.cmb_cat, stretch=1)

        self.cmb_dept = QComboBox()
        self.cmb_dept.addItems(["All Depts", "FX", "Lighting", "Animation", "Comp", "DMP", "Roto", "Prep / Paint"])
        self.cmb_dept.currentTextChanged.connect(self._populate_versions_list)
        cat_row.addWidget(self.cmb_dept, stretch=1)
        vl.addLayout(cat_row)

        self.ed_ver_filter = QLineEdit()
        self.ed_ver_filter.setPlaceholderText("Filter versions...")
        self.ed_ver_filter.textChanged.connect(self._populate_versions_list)
        vl.addWidget(self.ed_ver_filter)

        self.list_versions = QListWidget()
        self.list_versions.setIconSize(QSize(116, 66))
        self.list_versions.setSpacing(4)
        self.list_versions.itemClicked.connect(self._on_version_clicked)
        self.list_versions.itemChanged.connect(self._on_version_check_changed)
        self.list_versions.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_versions.customContextMenuRequested.connect(self._version_context_menu)
        vl.addWidget(self.list_versions, stretch=1)
        splitter.addWidget(ver_w)

        # 3. CENTER VIEWPORT + CUT BAR + PLAYBAR
        center_w = QWidget()
        cl = QVBoxLayout(center_w)
        cl.setContentsMargins(4, 4, 4, 0)
        cl.setSpacing(0)

        # Compact Live Cut Strip (visible only in Cut mode; lets user switch filter & version per shot live)
        self.cut_bar = QFrame()
        self.cut_bar.setObjectName("toolbar")
        self.cut_bar.setFixedHeight(38)
        self.cut_bar.setVisible(False)
        cbl = QHBoxLayout(self.cut_bar)
        cbl.setContentsMargins(10, 4, 10, 4)
        cbl.setSpacing(8)
        self.lbl_cut_shot = QLabel("🎞 Cut")
        self.lbl_cut_shot.setStyleSheet("color: #f59e0b; font-weight: 700;")
        cbl.addWidget(self.lbl_cut_shot)

        cbl.addWidget(QLabel("Shot Filter:"))
        self.cmb_cut_filter = QComboBox()
        self.cmb_cut_filter.addItems(["All", "Nuke", "Flipbook", "Roto", "Plate", "Plate Mov", "Ref"])
        self.cmb_cut_filter.setFixedWidth(92)
        self.cmb_cut_filter.currentTextChanged.connect(self._on_cut_shot_filter_changed)
        cbl.addWidget(self.cmb_cut_filter)

        cbl.addWidget(QLabel("Dept:"))
        self.cmb_cut_dept = QComboBox()
        self.cmb_cut_dept.addItems(["All Depts", "FX", "Lighting", "Animation", "Comp", "DMP", "Roto", "Prep / Paint"])
        self.cmb_cut_dept.setFixedWidth(104)
        self.cmb_cut_dept.currentTextChanged.connect(self._on_cut_shot_filter_changed)
        cbl.addWidget(self.cmb_cut_dept)

        cbl.addWidget(QLabel("Shot Version:"))
        self.cmb_cut_ver = QComboBox()
        self.cmb_cut_ver.setMinimumWidth(200)
        self.cmb_cut_ver.currentIndexChanged.connect(self._on_cut_shot_version_changed)
        cbl.addWidget(self.cmb_cut_ver, stretch=1)

        btn_exit_cut = QPushButton("✕ Exit Cut")
        btn_exit_cut.setObjectName("danger")
        btn_exit_cut.setFixedHeight(26)
        btn_exit_cut.clicked.connect(self._exit_cut_mode)
        cbl.addWidget(btn_exit_cut)
        cl.addWidget(self.cut_bar)

        self.viewport = ReviewViewport()
        self.viewport.view_changed.connect(self._on_viewport_view_changed)
        self.viewport.stroke_finished.connect(self._on_viewport_stroke_finished)
        self.viewport.wipe_changed.connect(self._on_viewport_wipe_changed)
        cl.addWidget(self.viewport, stretch=1)

        # Pro Frame-Ruler Playbar (Full-width numbered frame ruler + centered studio transport controls)
        pb = QFrame()
        pb.setObjectName("playbar")
        pb.setFixedHeight(78)
        pbl = QVBoxLayout(pb)
        pbl.setContentsMargins(0, 0, 0, 4)
        pbl.setSpacing(2)

        self.sl_timeline = RangeTimelineSlider()
        self.sl_timeline.setRange(0, 0)
        self.sl_timeline.sliderMoved.connect(lambda v: self.seek_frame(v, push=True))
        pbl.addWidget(self.sl_timeline)

        # Keep hidden compatibility QProgressBar reference (cache bar is now drawn directly in the frame ruler!)
        self.cache_bar = QProgressBar()
        self.cache_bar.setRange(0, 1000)
        self.cache_bar.setVisible(False)

        ctrl = QHBoxLayout()
        ctrl.setContentsMargins(10, 2, 10, 2)
        ctrl.setSpacing(6)

        icon_btn_qss = (
            "QPushButton { background: transparent; color: #cbd5e1; border: 1px solid transparent; "
            "border-radius: 5px; padding: 2px 6px; font-size: 13px; font-weight: 700; }"
            "QPushButton:hover { background-color: #1e293b; color: #ffffff; border-color: #334155; }"
            "QPushButton:checked { background-color: #0c4a6e; color: #38bdf8; border-color: #38bdf8; }"
        )

        # Left utility group: Audio Mute, Fit View, Zoom 100%
        self._audio_muted = True
        self.btn_mute = QPushButton("🔇")
        self.btn_mute.setCheckable(True)
        self.btn_mute.setChecked(True)
        self.btn_mute.setFixedSize(30, 28)
        self.btn_mute.setToolTip("Toggle Video Audio Mute / Unmute")
        self.btn_mute.setStyleSheet(icon_btn_qss)
        self.btn_mute.clicked.connect(self._toggle_audio_mute)
        ctrl.addWidget(self.btn_mute)

        btn_fit = QPushButton("⤢")
        btn_fit.setFixedSize(30, 28)
        btn_fit.setToolTip("Fit / Reset Zoom & Pan (Hotkey: F)")
        btn_fit.setStyleSheet(icon_btn_qss)
        btn_fit.clicked.connect(lambda: self.viewport.reset_view_toggle(emit=True))
        ctrl.addWidget(btn_fit)

        ctrl.addStretch(1)

        # Center transport group: First, Prev, Big Play/Pause, Next, Last, Loop Cycle
        self.btn_first = QPushButton("|◀")
        self.btn_prev = QPushButton("◀|")
        self.btn_play = QPushButton("▶")
        self.btn_play.setFixedSize(34, 34)
        self.btn_play.setStyleSheet(
            "QPushButton { background-color: #0284c7; color: #ffffff; border: none; border-radius: 17px; font-size: 13px; font-weight: 700; }"
            "QPushButton:hover { background-color: #0ea5e9; }"
        )
        self.btn_next = QPushButton("|▶")
        self.btn_last = QPushButton("▶|")
        self.btn_loop_cycle = QPushButton("🔁")
        self.btn_loop_cycle.setToolTip("Cycle Playback Mode: Loop / Bounce / Once")

        for b in (self.btn_first, self.btn_prev, self.btn_next, self.btn_last, self.btn_loop_cycle):
            b.setFixedSize(30, 28)
            b.setStyleSheet(icon_btn_qss)

        self.btn_first.setToolTip("First Frame (Home)")
        self.btn_prev.setToolTip("Previous Frame (Left Arrow)")
        self.btn_play.setToolTip("Play / Pause (Space)")
        self.btn_next.setToolTip("Next Frame (Right Arrow)")
        self.btn_last.setToolTip("Last Frame (End)")

        self.btn_first.clicked.connect(lambda: self.seek_frame(self._play_bounds()[0], push=True))
        self.btn_prev.clicked.connect(lambda: self.step_frame(-1))
        self.btn_play.clicked.connect(self.toggle_play)
        self.btn_next.clicked.connect(lambda: self.step_frame(1))
        self.btn_last.clicked.connect(lambda: self.seek_frame(self._play_bounds()[1], push=True))
        self.btn_loop_cycle.clicked.connect(self._cycle_play_mode)

        for b in (self.btn_first, self.btn_prev, self.btn_play, self.btn_next, self.btn_last, self.btn_loop_cycle):
            ctrl.addWidget(b)

        ctrl.addStretch(1)

        # Right group: In/Out shortcuts, In/Out badge, stacked FPS + Frame Readout, Fullscreen
        btn_set_in = QPushButton("[")
        btn_set_in.setFixedSize(26, 28)
        btn_set_in.setToolTip("Set In Point (Hotkey: I)")
        btn_set_in.setStyleSheet(icon_btn_qss)
        btn_set_in.clicked.connect(self._set_in_point)
        ctrl.addWidget(btn_set_in)

        btn_set_out = QPushButton("]")
        btn_set_out.setFixedSize(26, 28)
        btn_set_out.setToolTip("Set Out Point (Hotkey: O)")
        btn_set_out.setStyleSheet(icon_btn_qss)
        btn_set_out.clicked.connect(self._set_out_point)
        ctrl.addWidget(btn_set_out)

        self.btn_inout_badge = QPushButton("")
        self.btn_inout_badge.setVisible(False)
        self.btn_inout_badge.setFixedHeight(22)
        self.btn_inout_badge.setToolTip("Click (or press Shift+X) to clear In/Out range")
        self.btn_inout_badge.setStyleSheet("QPushButton { background-color: #78350f; color: #fde68a; border: 1px solid #f59e0b; border-radius: 4px; padding: 0px 7px; font-size: 10px; font-weight: 700; } QPushButton:hover { background-color: #b45309; }")
        self.btn_inout_badge.clicked.connect(self._clear_in_out)
        ctrl.addWidget(self.btn_inout_badge)

        self.lbl_counter = QLabel("24 FPS\n0 / 0")
        self.lbl_counter.setStyleSheet("font-family: Consolas; font-size: 10px; font-weight: 700; color: #cbd5e1; min-width: 84px; line-height: 1.1;")
        self.lbl_counter.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        ctrl.addWidget(self.lbl_counter)

        btn_fs = QPushButton("⛶")
        btn_fs.setFixedSize(30, 28)
        btn_fs.setToolTip("Toggle Viewport Fullscreen (Ctrl+F)")
        btn_fs.setStyleSheet(icon_btn_qss)
        btn_fs.clicked.connect(self._toggle_viewport_fullscreen)
        ctrl.addWidget(btn_fs)

        pbl.addLayout(ctrl)
        cl.addWidget(pb)
        splitter.addWidget(center_w)

        # 4. RIGHT COLLAPSIBLE SHOT CHAT / NOTES DRAWER (freely resizable!)
        self.notes_drawer = QFrame()
        self.notes_drawer.setObjectName("panel")
        self.notes_drawer.setMinimumWidth(220)
        self.notes_drawer.setVisible(False)
        ndl = QVBoxLayout(self.notes_drawer)
        ndl.setContentsMargins(10, 10, 10, 10)
        ndl.setSpacing(8)

        n_hdr_row = QHBoxLayout()
        n_hdr = QLabel("💬 Shot Review Chat")
        n_hdr.setStyleSheet("font-weight: 700; color: #38bdf8; font-size: 13px; border: none;")
        n_hdr_row.addWidget(n_hdr)
        n_hdr_row.addStretch()
        btn_reload_notes = QPushButton("↻")
        btn_reload_notes.setFixedSize(26, 24)
        btn_reload_notes.setToolTip("Refresh Shot Chat")
        btn_reload_notes.clicked.connect(self._load_notes)
        n_hdr_row.addWidget(btn_reload_notes)
        ndl.addLayout(n_hdr_row)

        self.notes_scroll = QScrollArea()
        self.notes_scroll.setWidgetResizable(True)
        self.notes_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.notes_scroll.setStyleSheet("QScrollArea { background-color: #0b0f17; border: 1px solid #263042; border-radius: 8px; }")
        self.notes_chat_container = QWidget()
        self.notes_chat_container.setStyleSheet("background-color: #0b0f17;")
        self.notes_chat_layout = QVBoxLayout(self.notes_chat_container)
        self.notes_chat_layout.setContentsMargins(8, 10, 8, 10)
        self.notes_chat_layout.setSpacing(8)
        self.notes_chat_layout.addStretch()
        self.notes_scroll.setWidget(self.notes_chat_container)
        ndl.addWidget(self.notes_scroll, stretch=1)

        composer = QFrame()
        composer.setStyleSheet("QFrame { background-color: #121722; border: 1px solid #263042; border-radius: 8px; }")
        comp_lay = QVBoxLayout(composer)
        comp_lay.setContentsMargins(8, 8, 8, 8)
        comp_lay.setSpacing(6)

        self.ed_note = QTextEdit()
        self.ed_note.setPlaceholderText("Type a review message for this shot...")
        self.ed_note.setMaximumHeight(68)
        self.ed_note.setStyleSheet("QTextEdit { background-color: #0b0f17; color: #f8fafc; border: 1px solid #2e3a50; border-radius: 6px; padding: 5px 8px; }")
        comp_lay.addWidget(self.ed_note)

        self.note_upload_wrap = QWidget()
        self.note_upload_wrap.setVisible(False)
        self.note_upload_wrap.setStyleSheet("background: transparent; border: none;")
        nu_lay = QVBoxLayout(self.note_upload_wrap)
        nu_lay.setContentsMargins(0, 2, 0, 2)
        nu_lay.setSpacing(3)
        self.lbl_note_upload = QLabel("Uploading...")
        self.lbl_note_upload.setStyleSheet("color: #38bdf8; font-size: 10px; font-weight: 600; border: none;")
        nu_lay.addWidget(self.lbl_note_upload)
        self.pb_note_upload = QProgressBar()
        self.pb_note_upload.setRange(0, 100)
        self.pb_note_upload.setValue(0)
        self.pb_note_upload.setTextVisible(False)
        self.pb_note_upload.setFixedHeight(6)
        self.pb_note_upload.setStyleSheet(
            "QProgressBar { background-color: #0b0f17; border: 1px solid #263042; border-radius: 3px; }"
            "QProgressBar::chunk { background-color: #38bdf8; border-radius: 3px; }"
        )
        nu_lay.addWidget(self.pb_note_upload)
        comp_lay.addWidget(self.note_upload_wrap)

        comp_btm = QHBoxLayout()
        comp_btm.setSpacing(6)
        self.chk_attach_frame = QCheckBox("📎 Attach frame")
        self.chk_attach_frame.setChecked(True)
        self.chk_attach_frame.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        comp_btm.addWidget(self.chk_attach_frame)
        comp_btm.addStretch()

        self.btn_post_note = QPushButton("Send ➤")
        self.btn_post_note.setObjectName("primary")
        self.btn_post_note.setFixedHeight(28)
        self.btn_post_note.clicked.connect(self._post_note)
        comp_btm.addWidget(self.btn_post_note)
        comp_lay.addLayout(comp_btm)
        ndl.addWidget(composer)

        splitter.addWidget(self.notes_drawer)
        splitter.setSizes([230, 260, 950, 0])
        main_lay.addWidget(splitter, stretch=1)

    def _setup_shortcuts(self):
        self._viewport_fullscreen = False
        self._saved_notes_vis = False
        QShortcut(QKeySequence(Qt.Key.Key_Space), self, self.toggle_play)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self, lambda: self.step_frame(-1))
        QShortcut(QKeySequence(Qt.Key.Key_Right), self, lambda: self.step_frame(1))
        QShortcut(QKeySequence("Shift+Left"), self, lambda: self.step_frame(-10))
        QShortcut(QKeySequence("Shift+Right"), self, lambda: self.step_frame(10))
        QShortcut(QKeySequence(Qt.Key.Key_Home), self, lambda: self.seek_frame(self._play_bounds()[0], push=True))
        QShortcut(QKeySequence(Qt.Key.Key_End), self, lambda: self.seek_frame(self._play_bounds()[1], push=True))
        # In / Out playback range hotkeys
        QShortcut(QKeySequence("I"), self, self._set_in_point)
        QShortcut(QKeySequence("O"), self, self._set_out_point)
        QShortcut(QKeySequence("Shift+X"), self, self._clear_in_out)
        QShortcut(QKeySequence("Alt+X"), self, self._clear_in_out)
        # Exact user hotkeys (all toggle / revert cleanly)
        QShortcut(QKeySequence("F"), self, lambda: self.viewport.reset_view_toggle(emit=True))
        QShortcut(QKeySequence("Ctrl+F"), self, self._toggle_viewport_fullscreen)
        QShortcut(QKeySequence("Ctrl+Shift+F"), self, self._toggle_app_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, self._exit_any_fullscreen)
        # Compare tool shortcuts
        QShortcut(QKeySequence("1"), self, lambda: self.set_compare_mode("single"))
        QShortcut(QKeySequence("2"), self, lambda: self.set_compare_mode("side"))
        QShortcut(QKeySequence("3"), self, lambda: self.set_compare_mode("wipe"))
        QShortcut(QKeySequence("C"), self, self._cycle_compare_mode)
        QShortcut(QKeySequence("A"), self, self._toggle_alpha_channel)

    def _toggle_alpha_channel(self):
        new_mode = "RGB" if self.viewport.channel_mode == "ALPHA" else "ALPHA"
        self.viewport.channel_mode = new_mode
        if hasattr(self, "btn_alpha"):
            self.btn_alpha.setChecked(new_mode == "ALPHA")
        self.viewport.update()

    def _toggle_color_management(self):
        """One-click toggle for viewport Color Management (ON / OFF). Right-click opens full settings."""
        if color_management is None:
            return
        cfg = dict(self.backend.color_cfg or color_management.load_color_config())
        cfg["enabled"] = not bool(cfg.get("enabled", False))
        # If turning ON with no mode/LUT configured yet, default cleanly to built-in ACEScg -> sRGB (or $OCIO if present)
        if cfg["enabled"]:
            mode = (cfg.get("mode") or "").lower()
            if mode == "lut" and not (cfg.get("lut_path") and os.path.isfile(cfg.get("lut_path", ""))):
                cfg["mode"] = "preset"
                cfg["preset"] = cfg.get("preset") or "aces_srgb"
            elif mode == "ocio" and not (cfg.get("ocio_path") and os.path.isfile(cfg.get("ocio_path", ""))):
                env_p = color_management.get_env_ocio_path()
                if env_p:
                    cfg["ocio_path"] = env_p
                else:
                    cfg["mode"] = "preset"
                    cfg["preset"] = cfg.get("preset") or "aces_srgb"
        self.backend.color_cfg = color_management.save_color_config(cfg)
        self._apply_active_color_config(reload_frames=True)

    def _apply_active_color_config(self, reload_frames=True):
        if color_management is None:
            return
        cfg = self.backend.color_cfg or {}
        hdr_only = bool(cfg.get("hdr_only", (cfg.get("mode") or "ocio") != "lut"))
        lut_path, badge, color_key = self.backend.get_active_color_state()
        self.viewport.set_color_lut(lut_path, badge_text=badge, lut_key=color_key, hdr_only=hdr_only)
        if hasattr(self, "btn_color_cfg"):
            if badge:
                short_b = badge if len(badge) <= 22 else (badge[:20] + "…")
                self.btn_color_cfg.setText(f"🎨 {short_b}")
                self.btn_color_cfg.setStyleSheet(
                    "QPushButton { background-color: #0c4a6e; color: #e0f2fe; border: 1px solid #38bdf8; border-radius: 5px; padding: 4px 9px; font-weight: 600; }"
                    "QPushButton:hover { background-color: #0369a1; }"
                )
            else:
                self.btn_color_cfg.setText("🎨 Color: Off")
                self.btn_color_cfg.setStyleSheet("")
        if reload_frames and self.active_medias:
            # Clear cached EXR/HDR frames so FFmpeg regenerates proxies with the new LUT/OCIO transform
            has_hdr = any(
                m.get("type") == "sequence" and m.get("frames")
                and os.path.splitext(m["frames"][0])[1].lower() in HDR_EXTS
                for m in self.active_medias
            )
            if has_hdr:
                self.cache.clear_cache()
                self.load_medias(list(self.active_medias), cut_mode=self.is_cut_mode, push=False)
            else:
                self._refresh_viewport_images()

    def _open_color_settings_dialog(self):
        if color_management is None:
            QMessageBox.warning(self, "Color Management", "color_management.py module not available.")
            return
        cfg = dict(self.backend.color_cfg or color_management.load_color_config())
        env_ocio = color_management.get_env_ocio_path()

        dlg = QDialog(self)
        dlg.setWindowTitle("Color Management — ACES / OCIO & 3D LUT")
        dlg.setMinimumWidth(520)
        dlg.setStyleSheet(DARK_QSS)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        chk_enable = QCheckBox("Enable Viewport Color Management (remembered across ALL projects)")
        chk_enable.setChecked(bool(cfg.get("enabled", False)))
        chk_enable.setStyleSheet("font-weight: 700; color: #38bdf8; font-size: 12px;")
        lay.addWidget(chk_enable)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Color Mode:"))
        cmb_mode = QComboBox()
        cmb_mode.addItem("ACES / OpenColorIO (.ocio config)", "ocio")
        cmb_mode.addItem("Custom 3D LUT (.cube / .3dl)", "lut")
        cmb_mode.addItem("Built-in ACES / Linear Preset", "preset")
        cur_m = (cfg.get("mode") or "ocio").lower()
        idx_m = cmb_mode.findData(cur_m)
        cmb_mode.setCurrentIndex(idx_m if idx_m >= 0 else 0)
        mode_row.addWidget(cmb_mode, stretch=1)
        lay.addLayout(mode_row)

        # --- OCIO / ACES PANEL ---
        ocio_box = QFrame()
        ocio_box.setObjectName("panel")
        ol = QFormLayout(ocio_box)
        ol.setContentsMargins(12, 10, 12, 10)
        ol.setSpacing(8)

        env_lbl = QLabel(f"Detected $OCIO: {env_ocio}" if env_ocio else "Environment $OCIO: Not set (browse any .ocio file below)")
        env_lbl.setWordWrap(True)
        env_lbl.setStyleSheet(f"color: {'#4ade80' if env_ocio else '#94a3b8'}; font-size: 11px;")
        ol.addRow(env_lbl)

        ocio_path_row = QHBoxLayout()
        ed_ocio = QLineEdit(cfg.get("ocio_path") or env_ocio or "")
        ed_ocio.setPlaceholderText("Select config.ocio (e.g. ACES 1.2 / 1.3 config.ocio)...")
        ocio_path_row.addWidget(ed_ocio, stretch=1)
        if env_ocio:
            btn_use_env = QPushButton("Use $OCIO")
            btn_use_env.clicked.connect(lambda: ed_ocio.setText(env_ocio))
            ocio_path_row.addWidget(btn_use_env)
        btn_browse_ocio = QPushButton("Browse .ocio...")
        ocio_path_row.addWidget(btn_browse_ocio)
        ol.addRow("OCIO Config:", ocio_path_row)

        cmb_ocio_input = QComboBox()
        cmb_ocio_disp = QComboBox()
        cmb_ocio_view = QComboBox()
        ol.addRow("Input Colorspace:", cmb_ocio_input)
        ol.addRow("Display:", cmb_ocio_disp)
        ol.addRow("View Transform:", cmb_ocio_view)
        lay.addWidget(ocio_box)

        parsed_holder = {"data": {}}

        def _populate_ocio_views():
            disp = cmb_ocio_disp.currentText()
            cmb_ocio_view.clear()
            views = (parsed_holder["data"].get("displays") or {}).get(disp) or []
            for v in views:
                cmb_ocio_view.addItem(v.get("name", ""))
            if not views:
                cmb_ocio_view.addItems(["ACES 1.0 - SDR Video", "sRGB", "Rec.709", "Raw"])
            saved_v = cfg.get("ocio_view") or ""
            iv = cmb_ocio_view.findText(saved_v)
            if iv >= 0:
                cmb_ocio_view.setCurrentIndex(iv)

        def _reload_ocio_fields():
            p = ed_ocio.text().strip()
            parsed = color_management.parse_ocio_config(p) if (p and os.path.isfile(p)) else {}
            parsed_holder["data"] = parsed
            cmb_ocio_input.clear()
            cs_list = parsed.get("colorspaces") or ["ACEScg", "ACES2065-1", "Linear sRGB", "sRGB", "Raw"]
            cmb_ocio_input.addItems(cs_list)
            saved_in = cfg.get("ocio_input") or parsed.get("default_input") or "ACEScg"
            ii = cmb_ocio_input.findText(saved_in)
            if ii >= 0:
                cmb_ocio_input.setCurrentIndex(ii)
            cmb_ocio_disp.blockSignals(True)
            cmb_ocio_disp.clear()
            disps = list((parsed.get("displays") or {}).keys()) or ["sRGB - Display", "Rec.709", "ACES"]
            cmb_ocio_disp.addItems(disps)
            saved_d = cfg.get("ocio_display") or ""
            id_ = cmb_ocio_disp.findText(saved_d)
            if id_ >= 0:
                cmb_ocio_disp.setCurrentIndex(id_)
            cmb_ocio_disp.blockSignals(False)
            _populate_ocio_views()

        cmb_ocio_disp.currentTextChanged.connect(lambda _t: _populate_ocio_views())
        ed_ocio.editingFinished.connect(_reload_ocio_fields)

        def _browse_ocio():
            fn, _ = QFileDialog.getOpenFileName(dlg, "Select OCIO Config File", os.path.dirname(ed_ocio.text() or "") or _PIPE_DIR, "OCIO Config (*.ocio);;All Files (*)")
            if fn:
                ed_ocio.setText(fn)
                _reload_ocio_fields()

        btn_browse_ocio.clicked.connect(_browse_ocio)
        _reload_ocio_fields()

        # --- CUSTOM LUT PANEL ---
        lut_box = QFrame()
        lut_box.setObjectName("panel")
        ll = QFormLayout(lut_box)
        ll.setContentsMargins(12, 10, 12, 10)
        ll.setSpacing(8)
        lut_row = QHBoxLayout()
        ed_lut = QLineEdit(cfg.get("lut_path") or "")
        ed_lut.setPlaceholderText("Select a .cube or .3dl 3D LUT file...")
        lut_row.addWidget(ed_lut, stretch=1)
        btn_browse_lut = QPushButton("Browse LUT...")

        def _browse_lut():
            fn, _ = QFileDialog.getOpenFileName(dlg, "Select 3D LUT File", os.path.dirname(ed_lut.text() or "") or _PIPE_DIR, "3D LUT Files (*.cube *.3dl *.csp);;All Files (*)")
            if fn:
                ed_lut.setText(fn)

        btn_browse_lut.clicked.connect(_browse_lut)
        lut_row.addWidget(btn_browse_lut)
        ll.addRow("3D LUT File:", lut_row)
        lay.addWidget(lut_box)

        # --- BUILT-IN PRESET PANEL ---
        preset_box = QFrame()
        preset_box.setObjectName("panel")
        pl = QFormLayout(preset_box)
        pl.setContentsMargins(12, 10, 12, 10)
        cmb_preset = QComboBox()
        for pid, plbl in color_management.BUILTIN_PRESETS:
            cmb_preset.addItem(plbl, pid)
        ip = cmb_preset.findData(cfg.get("preset") or "aces_srgb")
        if ip >= 0:
            cmb_preset.setCurrentIndex(ip)
        pl.addRow("ACES / Linear Preset:", cmb_preset)
        lay.addWidget(preset_box)

        def _sync_mode_vis():
            m = cmb_mode.currentData()
            ocio_box.setVisible(m == "ocio")
            lut_box.setVisible(m == "lut")
            preset_box.setVisible(m == "preset")

        cmb_mode.currentIndexChanged.connect(lambda _i: _sync_mode_vis())
        _sync_mode_vis()

        chk_hdr_only = QCheckBox("Apply OCIO / ACES only to Linear EXR (keep MP4 / MOV / JPG colors untouched)")
        chk_hdr_only.setChecked(bool(cfg.get("hdr_only", (cfg.get("mode") or "ocio") != "lut")))
        chk_hdr_only.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        lay.addWidget(chk_hdr_only)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(dlg.reject)
        btn_apply = QPushButton("Save & Apply Globally")
        btn_apply.setObjectName("primary")
        btn_apply.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_apply)
        lay.addLayout(btn_row)

        if dlg.exec() == QDialog.DialogCode.Accepted:
            sel_ocio = ed_ocio.text().strip()
            new_cfg = {
                "enabled": bool(chk_enable.isChecked()),
                "mode": cmb_mode.currentData() or "ocio",
                "preset": cmb_preset.currentData() or "aces_srgb",
                "lut_path": ed_lut.text().strip(),
                "ocio_source": "env" if (env_ocio and os.path.normcase(sel_ocio) == os.path.normcase(env_ocio)) else "custom",
                "ocio_path": sel_ocio,
                "ocio_input": cmb_ocio_input.currentText().strip(),
                "ocio_display": cmb_ocio_disp.currentText().strip(),
                "ocio_view": cmb_ocio_view.currentText().strip(),
                "hdr_only": bool(chk_hdr_only.isChecked()),
            }
            self.backend.color_cfg = color_management.save_color_config(new_cfg)
            self._apply_active_color_config(reload_frames=True)

    def _toggle_viewport_fullscreen(self):
        self._viewport_fullscreen = not getattr(self, "_viewport_fullscreen", False)
        if self._viewport_fullscreen:
            self._saved_notes_vis = self.notes_drawer.isVisible()
            self.toolbar_frame.setVisible(False)
            self.left_pane.setVisible(False)
            self.ver_pane.setVisible(False)
            self.notes_drawer.setVisible(False)
        else:
            self.toolbar_frame.setVisible(True)
            self.left_pane.setVisible(True)
            self.ver_pane.setVisible(True)
            self.notes_drawer.setVisible(self._saved_notes_vis)

    def _toggle_app_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _exit_any_fullscreen(self):
        if getattr(self, "_viewport_fullscreen", False):
            self._toggle_viewport_fullscreen()
        elif self.isFullScreen():
            self.showNormal()

    def _cycle_compare_mode(self):
        order = ["single", "side", "wipe"]
        nxt = order[(order.index(self.compare_mode) + 1) % len(order)] if self.compare_mode in order else "single"
        self.set_compare_mode(nxt)

    # -------------------------------------------------------- PROJECT LOADING
    def _populate_projects_dropdown(self):
        self.cmb_project.blockSignals(True)
        self.cmb_project.clear()
        cur_abs = os.path.normcase(os.path.abspath(self.backend.project_dir))
        added = set()

        pfile = os.path.join(_PIPE_DIR, "projects_data.json")
        is_studio = False
        cur_sid = ""
        if studio_config is not None:
            try:
                scfg = studio_config.load_studio_config(base_dir=_PIPE_DIR)
                is_studio = bool(scfg.get("configured"))
                cur_sid = (scfg.get("studio_id") or "").strip()
            except Exception:
                pass

        if os.path.isfile(pfile):
            try:
                with open(pfile, "r", encoding="utf-8") as f:
                    pdata = json.load(f)
                for p in (pdata if isinstance(pdata, list) else []):
                    if not isinstance(p, dict) or p.get("_type") == "user_config":
                        continue
                    pp = (p.get("path") or "").strip()
                    if not pp or not os.path.isdir(pp):
                        continue
                    is_p_studio = bool(p.get("studio_assigned") or p.get("studio_id") or p.get("studio_name"))
                    if not is_studio and is_p_studio:
                        continue
                    if is_studio:
                        if not is_p_studio:
                            continue
                        if p.get("studio_id") and cur_sid and p.get("studio_id") != cur_sid:
                            continue
                    norm_p = os.path.normcase(os.path.abspath(pp))
                    if norm_p not in added:
                        added.add(norm_p)
                        self.cmb_project.addItem(p.get("name") or os.path.basename(pp), os.path.abspath(pp))
            except Exception:
                pass

        if cur_abs not in added:
            self.cmb_project.insertItem(0, self.proj_name, self.backend.project_dir)

        for i in range(self.cmb_project.count()):
            if os.path.normcase(os.path.abspath(self.cmb_project.itemData(i) or "")) == cur_abs:
                self.cmb_project.setCurrentIndex(i)
                break
        self.cmb_project.blockSignals(False)

    def _on_project_switched(self, idx):
        new_dir = self.cmb_project.itemData(idx)
        if not new_dir or not os.path.isdir(new_dir):
            return
        if os.path.normcase(os.path.abspath(new_dir)) == os.path.normcase(os.path.abspath(self.backend.project_dir)):
            return
        self.stop_playback(push=False)
        for vs in self.video_streams:
            vs.stop()
        self.backend = ProjectBackend(new_dir)
        self.proj_name = os.path.basename(self.backend.project_dir)
        self.setWindowTitle(f"Jarvis PipeReview — {self.proj_name}")
        self.cache.backend = self.backend
        self.thumbs.backend = self.backend
        self.thumbs.clear_cache()
        self.room.backend = self.backend
        self.active_seq = ""
        self.active_shot = ""
        self.active_medias = []
        self.viewport.set_frames([], self.compare_mode)
        self.viewport.set_hud("", "")
        self.reload_project()

    def reload_project(self):
        self._populate_projects_dropdown()
        self.project_data = self.backend.scan_project()
        self.playlists = self.backend.load_playlists()
        self.active_playlist = None
        self._refresh_playlists_widget()

        # Load Shot Tracker statuses for Approved (green) / Omit (red) coloring in the Shot Tree
        tracker_db = self.backend.load_tracker_db()
        status_lookup = {}
        if isinstance(tracker_db, dict):
            for t_seq, t_shots in tracker_db.items():
                if not isinstance(t_shots, dict):
                    continue
                for t_sh, t_rec in t_shots.items():
                    if isinstance(t_rec, dict):
                        status_lookup[(str(t_seq).lower(), str(t_sh).lower())] = str(t_rec.get("status") or "").strip()

        prev_seq, prev_shot = self.active_seq, self.active_shot
        self.tree_shots.blockSignals(True)
        self.tree_shots.clear()
        seqs = sorted(self.project_data.keys(), key=_natural_sort_key)
        first_shot_item = None
        restore_item = None

        for idx, seq_name in enumerate(seqs):
            shots = sorted(
                (k for k in (self.project_data.get(seq_name) or {}).keys() if k != "__seq_edit__"),
                key=_natural_sort_key,
            )
            seq_item = QTreeWidgetItem([f"📁 {seq_name}  ({len(shots)})"])
            seq_item.setData(0, Qt.ItemDataRole.UserRole, ("seq", seq_name, ""))
            fnt = seq_item.font(0)
            fnt.setBold(True)
            seq_item.setFont(0, fnt)
            seq_item.setForeground(0, QColor("#93c5fd"))
            self.tree_shots.addTopLevelItem(seq_item)

            for s in shots:
                sh_status = status_lookup.get((seq_name.lower(), s.lower()), "")
                st_low = sh_status.lower()
                sh_item = QTreeWidgetItem([s])
                sh_item.setData(0, Qt.ItemDataRole.UserRole, ("shot", seq_name, s))
                if sh_status:
                    sh_item.setToolTip(0, f"{s} — Status: {sh_status}")
                if "approved" in st_low or "final" in st_low:
                    sh_item.setForeground(0, QColor("#4ade80"))
                    sf = sh_item.font(0)
                    sf.setBold(True)
                    sh_item.setFont(0, sf)
                elif "omit" in st_low:
                    sh_item.setForeground(0, QColor("#f87171"))
                    sf = sh_item.font(0)
                    sf.setStrikeOut(True)
                    sh_item.setFont(0, sf)
                elif "hold" in st_low:
                    sh_item.setForeground(0, QColor("#f87171"))
                    sf = sh_item.font(0)
                    sf.setBold(True)
                    sh_item.setFont(0, sf)
                seq_item.addChild(sh_item)
                if first_shot_item is None:
                    first_shot_item = sh_item
                if seq_name == prev_seq and s == prev_shot:
                    restore_item = sh_item

            seq_item.setExpanded(idx == 0 or seq_name == prev_seq)

        self.tree_shots.blockSignals(False)
        target = restore_item or first_shot_item
        if target is not None:
            self.tree_shots.setCurrentItem(target)
        else:
            self.active_seq = ""
            self.active_shot = ""
            self.lbl_context.setText(f"🎬 {self.proj_name}")
            self._populate_versions_list()

    def _on_tree_item_selected(self, cur, prev):
        if cur is None:
            return
        meta = cur.data(0, Qt.ItemDataRole.UserRole)
        if not meta:
            return
        self.active_playlist = None
        self.list_playlists.clearSelection()
        if meta[0] == "seq":
            self.active_seq = meta[1]
            self.active_shot = ""
            self.lbl_context.setText(f"🎬 {self.proj_name}  •  {self.active_seq} (Sequence Edit)")
            self._populate_versions_list()
            return
        if meta[0] != "shot":
            return
        self.active_seq = meta[1]
        self.active_shot = meta[2]
        self.lbl_context.setText(f"🎬 {self.proj_name}  •  {self.active_seq} / {self.active_shot}")
        self._populate_versions_list()
        if self.notes_drawer.isVisible():
            self._load_notes()

    @staticmethod
    def _matches_department(media_obj, bucket_label, dept_filter):
        if not dept_filter or dept_filter == "All Depts":
            return True
        df = dept_filter.lower()
        hay = " ".join([
            str(media_obj.get("name") or ""),
            str(media_obj.get("path") or ""),
            str((media_obj.get("frames") or [""])[0]),
            str(media_obj.get("creator_designation") or ""),
            str(bucket_label or ""),
        ]).lower()
        dept_keywords = {
            "fx": ("_fx_", "/fx/", "\\fx\\", "fx ", "fbook", "flipbook", "houdini", "sim", "pyro", "flip"),
            "lighting": ("_lgt_", "_light_", "lighting", "light", "lgt"),
            "animation": ("_anim_", "animation", "anim", "playblast"),
            "comp": ("_comp_", "comp", "nuke"),
            "dmp": ("_dmp_", "dmp", "matte"),
            "roto": ("_roto_", "roto"),
            "prep / paint": ("_prep_", "_paint_", "prep", "paint", "cleanup", "cleanplate"),
        }
        keys = dept_keywords.get(df, (df,))
        return any(k in hay for k in keys)

    def _on_thumb_ready(self, mkey, img: QImage):
        item = self._version_items_by_key.get(mkey)
        if item is not None:
            try:
                item.setIcon(QIcon(QPixmap.fromImage(img)))
            except RuntimeError:
                pass

    def _populate_versions_list(self):
        self.list_versions.blockSignals(True)
        self.list_versions.clear()
        self._version_items_by_key = {}
        q = self.ed_ver_filter.text().strip().lower()

        # Playlist selected -> show all versions added to this playlist!
        if getattr(self, "active_playlist", None) is not None:
            pl = self.active_playlist
            for entry in (pl.get("items") or []):
                m = self._find_media_by_entry(entry.get("seq"), entry.get("shot"), entry.get("key"), entry.get("name"))
                if not m:
                    continue
                name = m.get("name") or "Media"
                if q and q not in name.lower() and q not in (m.get("shot") or "").lower():
                    continue
                blabel = m.get("_bucket") or ("Seq Edit" if not m.get("shot") else "Playlist")
                shot_lbl = f"{m.get('shot')} • " if m.get("shot") else ""
                mkey = _media_key(m)
                it = QListWidgetItem(f"[{blabel}] {shot_lbl}{name}\n👤 {m.get('creator', 'artist')}  •  {m.get('created_at', '')}")
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Unchecked)
                it.setData(Qt.ItemDataRole.UserRole, m)
                thumb_img = self.thumbs.get_or_request(mkey, m)
                it.setIcon(QIcon(QPixmap.fromImage(thumb_img)))
                self._version_items_by_key[mkey] = it
                self.list_versions.addItem(it)
            self.list_versions.blockSignals(False)
            return

        # Sequence node selected -> show ONLY Sequence Edit media!
        if self.active_seq and not self.active_shot:
            seq_edits = (self.project_data.get(self.active_seq) or {}).get("__seq_edit__") or []
            for m in reversed(seq_edits):
                name = m.get("name") or "Sequence Edit"
                if q and q not in name.lower() and q not in (m.get("creator") or "").lower():
                    continue
                m_copy = dict(m)
                m_copy["seq"] = self.active_seq
                m_copy["shot"] = ""
                m_copy["_bucket"] = "Seq Edit"
                mkey = _media_key(m_copy)
                it = QListWidgetItem(f"[Seq Edit] {name}\n👤 {m_copy.get('creator', 'artist')}  •  {m_copy.get('created_at', '')}")
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Unchecked)
                it.setData(Qt.ItemDataRole.UserRole, m_copy)
                thumb_img = self.thumbs.get_or_request(mkey, m_copy)
                it.setIcon(QIcon(QPixmap.fromImage(thumb_img)))
                self._version_items_by_key[mkey] = it
                self.list_versions.addItem(it)
            self.list_versions.blockSignals(False)
            return

        shot_obj = (self.project_data.get(self.active_seq) or {}).get(self.active_shot) or {}
        if not isinstance(shot_obj, dict):
            self.list_versions.blockSignals(False)
            return
        cat_filter = self.cmb_cat.currentText()
        dept_filter = self.cmb_dept.currentText() if hasattr(self, "cmb_dept") else "All Depts"

        buckets = [
            ("fbook", "Flipbook"),
            ("render", "Nuke"),
            ("roto", "Roto"),
            ("plate", "Plate"),
            ("plate_mov", "Plate Mov"),
            ("ref", "Ref"),
        ]
        collected = []
        for bkey, blabel in buckets:
            if cat_filter != "All" and cat_filter != blabel:
                continue
            for m in (shot_obj.get(bkey) or []):
                name = m.get("name") or "Media"
                if q and q not in name.lower() and q not in (m.get("creator") or "").lower():
                    continue
                if not self._matches_department(m, blabel, dept_filter):
                    continue
                m_copy = dict(m)
                m_copy["seq"] = self.active_seq
                m_copy["shot"] = self.active_shot
                m_copy["_bucket"] = blabel
                collected.append(m_copy)

        # Newest version ALWAYS at the top (by mtime descending, then version number descending)
        def _ver_sort_key(item):
            mt = float(item.get("mtime") or 0.0)
            m_ver = re.search(r"v(\d+)", item.get("name") or "", re.IGNORECASE)
            vnum = int(m_ver.group(1)) if m_ver else 0
            return (mt, vnum, item.get("created_at") or "")

        collected.sort(key=_ver_sort_key, reverse=True)
        for m_copy in collected:
            blabel = m_copy.get("_bucket") or "Media"
            name = m_copy.get("name") or "Media"
            creator = m_copy.get("creator") or self.backend.current_user()
            mkey = _media_key(m_copy)
            it = QListWidgetItem(f"[{blabel}] {name}\n👤 {creator}  •  {m_copy.get('created_at', '')}")
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            it.setData(Qt.ItemDataRole.UserRole, m_copy)
            thumb_img = self.thumbs.get_or_request(mkey, m_copy)
            it.setIcon(QIcon(QPixmap.fromImage(thumb_img)))
            self._version_items_by_key[mkey] = it
            self.list_versions.addItem(it)
        self.list_versions.blockSignals(False)

    def _get_checked_versions(self):
        out = []
        for i in range(self.list_versions.count()):
            it = self.list_versions.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                out.append(it.data(Qt.ItemDataRole.UserRole))
        return out

    def _on_version_clicked(self, item):
        checked = self._get_checked_versions()
        if len(checked) >= 2:
            return
        m = item.data(Qt.ItemDataRole.UserRole)
        if m:
            self.load_medias([m], cut_mode=False, push=True)

    def _on_version_check_changed(self, item):
        checked = self._get_checked_versions()
        if len(checked) >= 2:
            if self.compare_mode == "single":
                self.set_compare_mode("side", push=False)
            self.load_medias(checked[:6], cut_mode=False, push=True)
        elif len(checked) == 1:
            self.set_compare_mode("single", push=False)
            self.load_medias(checked, cut_mode=False, push=True)

    def _tree_context_menu(self, pos):
        it = self.tree_shots.itemAt(pos)
        if it is None:
            return
        meta = it.data(0, Qt.ItemDataRole.UserRole)
        if not meta or meta[0] != "shot":
            return
        seq_name, shot_name = meta[1], meta[2]
        menu = QMenu(self)
        act_cut = menu.addAction("▶ Play Cut (Before / After Shots)...")
        chosen = menu.exec(self.tree_shots.mapToGlobal(pos))
        if chosen is act_cut:
            self._open_context_cut_dialog(seq_name, shot_name)

    def _get_shot_versions_for_filter(self, seq_name, shot_name, cat_filter="All", dept_filter="All Depts"):
        shot_obj = (self.project_data.get(seq_name) or {}).get(shot_name) or {}
        if not isinstance(shot_obj, dict):
            return []
        buckets = [
            ("render", "Nuke"),
            ("fbook", "Flipbook"),
            ("roto", "Roto"),
            ("plate_mov", "Plate Mov"),
            ("plate", "Plate"),
            ("ref", "Ref"),
        ]
        out = []
        for bkey, blabel in buckets:
            if cat_filter != "All" and cat_filter != blabel:
                continue
            for m in reversed(shot_obj.get(bkey) or []):
                if not self._matches_department(m, blabel, dept_filter):
                    continue
                mc = dict(m)
                mc["seq"] = seq_name
                mc["shot"] = shot_name
                mc["_bucket"] = blabel
                out.append(mc)
        return out

    def _open_context_cut_dialog(self, seq_name, shot_name):
        from PySide6.QtWidgets import QDialog, QFormLayout, QDialogButtonBox
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Play Cut — {seq_name} / {shot_name}")
        dlg.resize(350, 205)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 16, 16, 14)
        lay.setSpacing(10)

        form = QFormLayout()
        ed_before = QLineEdit("2")
        ed_before.setValidator(QIntValidator(0, 100, dlg))
        ed_before.setFixedHeight(28)
        ed_before.setStyleSheet("background-color: #0b0f17; color: #f8fafc; border: 1px solid #334155; border-radius: 5px; padding: 2px 8px; font-size: 12px;")
        form.addRow("Shots Before:", ed_before)

        ed_after = QLineEdit("2")
        ed_after.setValidator(QIntValidator(0, 100, dlg))
        ed_after.setFixedHeight(28)
        ed_after.setStyleSheet("background-color: #0b0f17; color: #f8fafc; border: 1px solid #334155; border-radius: 5px; padding: 2px 8px; font-size: 12px;")
        form.addRow("Shots After:", ed_after)

        cmb_flt = QComboBox()
        cmb_flt.addItems(["All", "Nuke", "Flipbook", "Roto", "Plate", "Plate Mov", "Ref"])
        cur_flt = self.cmb_cat.currentText()
        if cmb_flt.findText(cur_flt) >= 0:
            cmb_flt.setCurrentText(cur_flt)
        form.addRow("Default Filter:", cmb_flt)

        cmb_dpt = QComboBox()
        cmb_dpt.addItems(["All Depts", "FX", "Lighting", "Animation", "Comp", "DMP", "Roto", "Prep / Paint"])
        cur_dpt = self.cmb_dept.currentText() if hasattr(self, "cmb_dept") else "All Depts"
        if cmb_dpt.findText(cur_dpt) >= 0:
            cmb_dpt.setCurrentText(cur_dpt)
        form.addRow("Default Dept:", cmb_dpt)
        lay.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("▶ Play Cut")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        shots = sorted(
            (k for k in (self.project_data.get(seq_name) or {}).keys() if k != "__seq_edit__"),
            key=_natural_sort_key,
        )
        if shot_name not in shots:
            return
        idx = shots.index(shot_name)
        n_before = int(ed_before.text().strip() or "2")
        n_after = int(ed_after.text().strip() or "2")
        start_i = max(0, idx - n_before)
        end_i = min(len(shots) - 1, idx + n_after)
        chosen_filter = cmb_flt.currentText()
        chosen_dept = cmb_dpt.currentText()

        cut_medias = []
        for s in shots[start_i:end_i + 1]:
            cands = self._get_shot_versions_for_filter(seq_name, s, chosen_filter, chosen_dept)
            if not cands and (chosen_filter != "All" or chosen_dept != "All Depts"):
                cands = self._get_shot_versions_for_filter(seq_name, s, "All", "All Depts")
            if cands:
                m = dict(cands[0])
                m["_cut_filter"] = chosen_filter
                m["_cut_dept"] = chosen_dept
                cut_medias.append(m)

        if not cut_medias:
            QMessageBox.information(self, "Play Cut", f"No media found for shots around {shot_name}.")
            return
        self.load_medias(cut_medias, cut_mode=True, push=True)
        self.start_playback(push=True)

    def _sync_cut_bar_for_segment(self, seg_idx):
        if not self.is_cut_mode or not self.cut_segments or seg_idx < 0 or seg_idx >= len(self.cut_segments):
            self.cut_bar.setVisible(False)
            return
        self.cut_bar.setVisible(True)
        seg = self.cut_segments[seg_idx]
        m = seg["media"]
        seq_n = m.get("seq", self.active_seq)
        shot_n = m.get("shot", self.active_shot)
        self.lbl_cut_shot.setText(f"🎞 Cut: {shot_n}  ({seg_idx + 1}/{len(self.cut_segments)})")

        flt = m.get("_cut_filter") or m.get("_bucket") or "All"
        self.cmb_cut_filter.blockSignals(True)
        if self.cmb_cut_filter.findText(flt) >= 0:
            self.cmb_cut_filter.setCurrentText(flt)
        else:
            self.cmb_cut_filter.setCurrentText("All")
        self.cmb_cut_filter.blockSignals(False)

        dpt = m.get("_cut_dept") or "All Depts"
        self.cmb_cut_dept.blockSignals(True)
        if self.cmb_cut_dept.findText(dpt) >= 0:
            self.cmb_cut_dept.setCurrentText(dpt)
        else:
            self.cmb_cut_dept.setCurrentText("All Depts")
        self.cmb_cut_dept.blockSignals(False)

        self._populate_cut_ver_combo(seq_n, shot_n, self.cmb_cut_filter.currentText(), self.cmb_cut_dept.currentText(), _media_key(m))

    def _populate_cut_ver_combo(self, seq_n, shot_n, flt, dpt, active_key):
        cands = self._get_shot_versions_for_filter(seq_n, shot_n, flt, dpt)
        self.cmb_cut_ver.blockSignals(True)
        self.cmb_cut_ver.clear()
        sel_idx = 0
        for i, cm in enumerate(cands):
            self.cmb_cut_ver.addItem(f"[{cm.get('_bucket', '')}] {cm.get('name', '')}", cm)
            if _media_key(cm) == active_key:
                sel_idx = i
        if self.cmb_cut_ver.count() > 0:
            self.cmb_cut_ver.setCurrentIndex(sel_idx)
        self.cmb_cut_ver.blockSignals(False)

    def _on_cut_shot_filter_changed(self, _text=""):
        seg_idx = getattr(self, "_active_cut_seg_idx", -1)
        if not self.is_cut_mode or seg_idx < 0 or seg_idx >= len(self.cut_segments):
            return
        seg = self.cut_segments[seg_idx]
        m = seg["media"]
        seq_n = m.get("seq", self.active_seq)
        shot_n = m.get("shot", self.active_shot)
        new_flt = self.cmb_cut_filter.currentText()
        new_dpt = self.cmb_cut_dept.currentText()
        cands = self._get_shot_versions_for_filter(seq_n, shot_n, new_flt, new_dpt)
        if not cands:
            self._populate_cut_ver_combo(seq_n, shot_n, new_flt, new_dpt, "")
            return
        chosen = dict(cands[0])
        chosen["_cut_filter"] = new_flt
        chosen["_cut_dept"] = new_dpt
        self._populate_cut_ver_combo(seq_n, shot_n, new_flt, new_dpt, _media_key(chosen))
        self._swap_cut_segment_media(seg_idx, chosen)

    def _on_cut_shot_version_changed(self, combo_idx):
        seg_idx = getattr(self, "_active_cut_seg_idx", -1)
        if not self.is_cut_mode or seg_idx < 0 or seg_idx >= len(self.cut_segments) or combo_idx < 0:
            return
        chosen = self.cmb_cut_ver.itemData(combo_idx)
        if not chosen:
            return
        chosen = dict(chosen)
        chosen["_cut_filter"] = self.cmb_cut_filter.currentText()
        chosen["_cut_dept"] = self.cmb_cut_dept.currentText()
        self._swap_cut_segment_media(seg_idx, chosen)

    def _swap_cut_segment_media(self, seg_idx, new_media):
        was_playing = self.is_playing
        seg = self.cut_segments[seg_idx]
        local_offset = max(0, self.cur_frame - seg["start"])
        seg["media"] = new_media
        self.active_medias[seg_idx] = new_media
        if new_media.get("type") == "video":
            slot = seg["video_idx"] if seg["video_idx"] >= 0 else (seg_idx % 6)
            seg["video_idx"] = slot
            abs_p = os.path.join(self.backend.project_dir, new_media.get("path", ""))
            self.video_streams[slot].load(abs_p)
            seg["len"] = 100
        else:
            seg["video_idx"] = -1
            frames = new_media.get("frames") or []
            seg["len"] = max(1, len(frames))
            self.cache.preload_sequence(frames)
        # Recalculate segment ranges
        cursor = 0
        for s in self.cut_segments:
            s["start"] = cursor
            s["end"] = cursor + s["len"] - 1
            cursor += s["len"]
        self.max_frames = max(1, cursor)
        self.sl_timeline.setRange(0, max(0, self.max_frames - 1))
        new_f = min(seg["end"], seg["start"] + local_offset)
        self.seek_frame(new_f, push=True)
        if was_playing:
            self._sync_active_video_playback(force_seek=True)

    def _exit_cut_mode(self):
        self.cut_bar.setVisible(False)
        self.is_cut_mode = False
        self.cut_segments = []
        if self.active_medias:
            self.load_medias([self.active_medias[0]], cut_mode=False, push=True)

    # ------------------------------------------------------------ PLAYBACK
    def load_medias(self, medias, cut_mode=False, push=True):
        self.stop_playback(push=False)
        for vs in self.video_streams:
            vs.stop()

        self.is_cut_mode = bool(cut_mode)
        self.active_medias = list(medias[:6]) if not cut_mode else list(medias)
        self.cut_segments = []
        self._active_cut_seg_idx = -1
        self.in_frame = None
        self.out_frame = None
        self._refresh_in_out_ui()
        self.cut_bar.setVisible(self.is_cut_mode)
        self.viewport.clear_strokes()

        if not self.active_medias:
            self.max_frames = 0
            self.cur_frame = 0
            self.viewport.set_frames([], self.compare_mode)
            self.sl_timeline.setRange(0, 0)
            self.lbl_counter.setText("0 / 0")
            return

        if self.is_cut_mode:
            cursor = 0
            first_seq_frames = []
            for idx, m in enumerate(self.active_medias):
                if m.get("type") == "video":
                    slot = idx % 6
                    abs_p = os.path.join(self.backend.project_dir, m.get("path", ""))
                    if idx < 2:
                        # Pre-load first 2 video segments immediately so cut start & first transition are instant
                        self.video_streams[slot].load(abs_p)
                    seg_len = 100
                    self.cut_segments.append({"media": m, "start": cursor, "end": cursor + seg_len - 1, "len": seg_len, "video_idx": slot, "loaded_path": abs_p if idx < 2 else ""})
                    cursor += seg_len
                else:
                    frames = m.get("frames") or []
                    seg_len = max(1, len(frames))
                    if len(first_seq_frames) < self.cache.max_frames:
                        first_seq_frames.extend(frames[: max(0, self.cache.max_frames - len(first_seq_frames))])
                    self.cut_segments.append({"media": m, "start": cursor, "end": cursor + seg_len - 1, "len": seg_len, "video_idx": -1, "loaded_path": ""})
                    cursor += seg_len
            self.max_frames = max(1, cursor)
            if first_seq_frames:
                self.cache.preload_sequence(first_seq_frames)
        else:
            max_len = 1
            seq_lists = []
            has_video = False
            for idx, m in enumerate(self.active_medias[:6]):
                if m.get("type") == "video":
                    has_video = True
                    abs_p = os.path.join(self.backend.project_dir, m.get("path", ""))
                    self.video_streams[idx].load(abs_p)
                    max_len = max(max_len, 100)
                else:
                    frames = m.get("frames") or []
                    max_len = max(max_len, len(frames))
                    if frames:
                        seq_lists.append(frames)
            # Interleave frames across ALL active sequences & use adaptive decode resolution for smooth 3-6 stream Grid playback!
            if seq_lists:
                n_streams = len(self.active_medias[:6])
                grid_max_w = 1920 if n_streams <= 2 else (960 if n_streams <= 4 else 640)
                interleaved = []
                max_seq = max(len(fl) for fl in seq_lists)
                for fi in range(max_seq):
                    for fl in seq_lists:
                        if fi < len(fl):
                            interleaved.append(fl[fi])
                self.cache.preload_sequence(interleaved, max_width=grid_max_w)
            elif has_video:
                self._on_cache_progress(1, 1)
            self.max_frames = max(1, max_len)

        m0 = self.active_medias[0]
        # Detect real start frame from sequence filename (e.g. 1001) so the Frame Ruler shows actual frame numbers
        self.start_frame_offset = 1
        if not cut_mode and m0.get("type") == "sequence" and m0.get("frames"):
            m_sf = re.search(r"(\d+)(?=\.[^.]+$)", os.path.basename(m0["frames"][0]))
            if m_sf:
                try:
                    self.start_frame_offset = int(m_sf.group(1))
                except Exception:
                    self.start_frame_offset = 1
        self.sl_timeline.set_start_frame(self.start_frame_offset)
        self.viewport.set_hud(
            m0.get("name", ""),
            f"👤 {m0.get('creator', 'artist')} ({m0.get('creator_designation', 'Artist')})  •  🕒 {m0.get('created_at', '')}"
        )
        self.sl_timeline.setRange(0, max(0, self.max_frames - 1))
        self.seek_frame(0, push=False)
        if push:
            self._schedule_room_push(immediate=True)

    def _on_video_duration_ready(self, dur_ms):
        if dur_ms <= 0 or not self.active_medias:
            return
        if self.is_cut_mode:
            cursor = 0
            for seg in self.cut_segments:
                vidx = seg["video_idx"]
                if vidx >= 0 and self.video_streams[vidx].duration_ms > 0:
                    seg["len"] = max(1, int((self.video_streams[vidx].duration_ms / 1000.0) * self.fps))
                seg["start"] = cursor
                seg["end"] = cursor + seg["len"] - 1
                cursor += seg["len"]
            self.max_frames = max(1, cursor)
        else:
            max_len = 1
            for idx, m in enumerate(self.active_medias[:6]):
                if m.get("type") == "video":
                    dms = self.video_streams[idx].duration_ms
                    if dms > 0:
                        max_len = max(max_len, int((dms / 1000.0) * self.fps))
                else:
                    max_len = max(max_len, len(m.get("frames") or []))
            self.max_frames = max(1, max_len)
        self.sl_timeline.setRange(0, max(0, self.max_frames - 1))
        self.lbl_counter.setText(self._format_counter_text())

    def _format_counter_text(self):
        sf = getattr(self, "start_frame_offset", 1)
        cur_num = sf + self.cur_frame
        end_num = sf + max(0, self.max_frames - 1)
        return f"{self.fps} FPS\n{cur_num} / {end_num}"

    def _toggle_audio_mute(self):
        self._audio_muted = not getattr(self, "_audio_muted", True)
        if hasattr(self, "btn_mute"):
            self.btn_mute.setChecked(self._audio_muted)
            self.btn_mute.setText("🔇" if self._audio_muted else "🔊")
        for vs in self.video_streams:
            vs.set_muted(self._audio_muted)

    def _cycle_play_mode(self):
        modes = [("loop", "Loop", "🔁"), ("bounce", "Bounce", "⇄"), ("once", "Once", "→")]
        cur = (self.play_mode or "loop").lower()
        idx = next((i for i, m in enumerate(modes) if m[0] == cur), 0)
        nxt = modes[(idx + 1) % len(modes)]
        self.play_mode = nxt[0]
        if hasattr(self, "cmb_playmode"):
            self.cmb_playmode.blockSignals(True)
            self.cmb_playmode.setCurrentText(nxt[1])
            self.cmb_playmode.blockSignals(False)
        if hasattr(self, "btn_loop_cycle"):
            self.btn_loop_cycle.setText(nxt[2])
            self.btn_loop_cycle.setToolTip(f"Playback Mode: {nxt[1]} (click to cycle)")

    def _on_cache_progress(self, done, total):
        pct = (done / total) if total > 0 else 0.0
        self.cache_bar.setValue(max(0, min(1000, int(round(pct * 1000)))))
        if hasattr(self, "sl_timeline"):
            self.sl_timeline.set_cache_ratio(pct)

    def _on_cache_frame_ready(self, rel_path):
        # Only repaint viewport if the newly decoded frame is currently on screen!
        # Prevents 100+ redundant full-grid repaints/sec while preloading 3-6 streams.
        displayed = getattr(self, "_displayed_frame_paths", None)
        if displayed and rel_path not in displayed:
            return
        self._refresh_viewport_images()

    def _refresh_viewport_images(self):
        if not self.active_medias:
            return
        items = []
        displayed = set()
        if self.is_cut_mode and self.cut_segments:
            seg = next((s for s in self.cut_segments if s["start"] <= self.cur_frame <= s["end"]), self.cut_segments[0])
            m = seg["media"]
            local_f = max(0, self.cur_frame - seg["start"])
            tile_lbl = f"{m.get('name', '')}  •  👤 {m.get('creator', '')}" if m.get("creator") else m.get("name", "")
            if m.get("type") == "video" and seg["video_idx"] >= 0:
                items.append((self.video_streams[seg["video_idx"]].current_image, tile_lbl))
            else:
                frames = m.get("frames") or []
                if frames:
                    fp = frames[min(local_f, len(frames) - 1)]
                    displayed.add(fp)
                    img = self.cache.get(fp)
                    if img is None:
                        self.cache.request_immediate(fp)
                        img = QImage()
                    items.append((img, tile_lbl))
            self._displayed_frame_paths = displayed
            self.viewport.set_frames(items, "single")
            return

        n_streams = len(self.active_medias[:6])
        grid_max_w = 1920 if n_streams <= 2 else (960 if n_streams <= 4 else 640)
        for idx, m in enumerate(self.active_medias[:6]):
            tile_lbl = f"{m.get('name', '')}  •  👤 {m.get('creator', '')}" if m.get("creator") else m.get("name", "")
            if m.get("type") == "video":
                items.append((self.video_streams[idx].current_image, tile_lbl))
            else:
                frames = m.get("frames") or []
                if frames:
                    fp = frames[min(self.cur_frame, len(frames) - 1)]
                    displayed.add(fp)
                    img = self.cache.get(fp, max_width=grid_max_w)
                    if img is None:
                        self.cache.request_immediate(fp, max_width=grid_max_w)
                        img = QImage()
                    items.append((img, tile_lbl))
        self._displayed_frame_paths = displayed
        self.viewport.set_frames(items, self.compare_mode)

    def _preload_cut_segment(self, seg_idx):
        if seg_idx < 0 or seg_idx >= len(self.cut_segments):
            return
        seg = self.cut_segments[seg_idx]
        m = seg["media"]
        if m.get("type") == "video" and seg["video_idx"] >= 0:
            abs_p = os.path.join(self.backend.project_dir, m.get("path", ""))
            vs = self.video_streams[seg["video_idx"]]
            if vs.source_path != abs_p:
                vs.load(abs_p)
                seg["loaded_path"] = abs_p
        elif m.get("type") == "sequence":
            frames = m.get("frames") or []
            if frames and self.cache.get(frames[0]) is None:
                self.cache.preload_sequence(frames)

    def _sync_active_video_playback(self, force_seek=False):
        """Starts native QMediaPlayer hardware playback for active video stream(s) to prevent MP4 stalls."""
        rate = max(0.1, self.fps / 24.0)
        if self.is_cut_mode and self.cut_segments:
            seg_idx = next((i for i, s in enumerate(self.cut_segments) if s["start"] <= self.cur_frame <= s["end"]), 0)
            seg = self.cut_segments[seg_idx]
            active_slot = seg["video_idx"] if seg["media"].get("type") == "video" else -1
            for idx, vs in enumerate(self.video_streams):
                if idx != active_slot and vs.is_playing():
                    vs.pause()
            if active_slot >= 0:
                self._preload_cut_segment(seg_idx)
                vs = self.video_streams[active_slot]
                if self.is_playing and self.play_dir > 0:
                    vs.set_rate(rate)
                    if force_seek or not vs.is_playing():
                        local_f = max(0, self.cur_frame - seg["start"])
                        vs.seek_ms(int((local_f / max(1, self.fps)) * 1000))
                        vs.play()
                else:
                    vs.pause()
            return

        for i, m in enumerate(self.active_medias[:6]):
            if m.get("type") == "video":
                vs = self.video_streams[i]
                if self.is_playing and self.play_dir > 0:
                    vs.set_rate(rate)
                    if force_seek or not vs.is_playing():
                        vs.seek_ms(int((self.cur_frame / max(1, self.fps)) * 1000))
                        vs.play()
                else:
                    vs.pause()

    def seek_frame(self, idx, push=False, from_play_tick=False):
        if self.max_frames <= 0:
            return
        self.cur_frame = max(0, min(int(idx), self.max_frames - 1))
        self.viewport.set_current_frame(self.cur_frame)
        self.sl_timeline.blockSignals(True)
        self.sl_timeline.setValue(self.cur_frame)
        self.sl_timeline.blockSignals(False)
        self.lbl_counter.setText(self._format_counter_text())

        if self.is_cut_mode and self.cut_segments:
            seg_idx = next((i for i, s in enumerate(self.cut_segments) if s["start"] <= self.cur_frame <= s["end"]), 0)
            seg = self.cut_segments[seg_idx]
            seg_changed = (seg_idx != getattr(self, "_active_cut_seg_idx", -1))
            if seg_changed:
                self._active_cut_seg_idx = seg_idx
                self._preload_cut_segment(seg_idx)
                self._preload_cut_segment(seg_idx + 1)  # Pre-buffer next shot for zero-lag transition!
                m = seg["media"]
                self.viewport.set_hud(
                    f"{m.get('shot', '')}  •  {m.get('name', '')}",
                    f"👤 {m.get('creator', 'artist')} ({m.get('creator_designation', 'Artist')})  •  🕒 {m.get('created_at', '')}"
                )
                self._sync_cut_bar_for_segment(seg_idx)
                if self.is_playing and self.play_dir > 0:
                    self._sync_active_video_playback(force_seek=True)
            if seg["media"].get("type") == "video" and seg["video_idx"] >= 0:
                vs = self.video_streams[seg["video_idx"]]
                if not from_play_tick or not (self.is_playing and self.play_dir > 0 and vs.is_playing()):
                    local_f = max(0, self.cur_frame - seg["start"])
                    vs.seek_ms(int((local_f / max(1, self.fps)) * 1000))
        else:
            for i, m in enumerate(self.active_medias[:6]):
                if m.get("type") == "video":
                    vs = self.video_streams[i]
                    if not from_play_tick or not (self.is_playing and self.play_dir > 0 and vs.is_playing()):
                        vs.seek_ms(int((self.cur_frame / max(1, self.fps)) * 1000))

        self._refresh_viewport_images()
        if push:
            self._schedule_room_push(immediate=False)

    def step_frame(self, delta):
        if self.is_playing:
            self.stop_playback(push=True)
        self.seek_frame(self.cur_frame + delta, push=True, from_play_tick=False)

    def toggle_play(self):
        if self.is_playing:
            self.stop_playback(push=True)
        else:
            self.start_playback(push=True)

    def _play_bounds(self):
        if self.max_frames <= 0:
            return 0, 0
        lo = self.in_frame if self.in_frame is not None else 0
        hi = self.out_frame if self.out_frame is not None else (self.max_frames - 1)
        lo = max(0, min(lo, self.max_frames - 1))
        hi = max(lo, min(hi, self.max_frames - 1))
        return lo, hi

    def _refresh_in_out_ui(self):
        self.sl_timeline.set_in_out(self.in_frame, self.out_frame)
        if self.in_frame is None and self.out_frame is None:
            self.btn_inout_badge.setVisible(False)
        else:
            lo, hi = self._play_bounds()
            self.btn_inout_badge.setText(f"In:{lo + 1} – Out:{hi + 1} ✕")
            self.btn_inout_badge.setVisible(True)

    def _set_in_point(self):
        if self.max_frames <= 0:
            return
        self.in_frame = self.cur_frame
        if self.out_frame is not None and self.in_frame > self.out_frame:
            self.out_frame = self.in_frame
        self._refresh_in_out_ui()

    def _set_out_point(self):
        if self.max_frames <= 0:
            return
        self.out_frame = self.cur_frame
        if self.in_frame is not None and self.out_frame < self.in_frame:
            self.in_frame = self.out_frame
        self._refresh_in_out_ui()

    def _clear_in_out(self):
        self.in_frame = None
        self.out_frame = None
        self._refresh_in_out_ui()

    def start_playback(self, push=True):
        if self.max_frames <= 1:
            return
        lo, hi = self._play_bounds()
        if self.cur_frame < lo or self.cur_frame > hi:
            self.seek_frame(lo, push=False, from_play_tick=False)
        self.is_playing = True
        self.viewport.is_playing_fast = (len(self.active_medias) >= 2)
        self.btn_play.setText("⏸")
        self._sync_active_video_playback(force_seek=True)
        interval_ms = max(8, int(round(1000.0 / max(1, self.fps))))
        self.play_timer.start(interval_ms)
        if push:
            self._schedule_room_push(immediate=True)

    def stop_playback(self, push=True):
        self.is_playing = False
        self.viewport.is_playing_fast = False
        self.play_timer.stop()
        self.btn_play.setText("▶")
        for vs in self.video_streams:
            vs.pause()
        self.viewport.update()
        if push:
            self._schedule_room_push(immediate=True)

    def _on_play_tick(self):
        if self.max_frames <= 1:
            self.stop_playback(push=False)
            return
        lo, hi = self._play_bounds()
        if lo == hi:
            self.seek_frame(lo, push=False, from_play_tick=False)
            return
        nxt = self.cur_frame + self.play_dir
        looped = False
        if nxt > hi:
            if self.play_mode == "loop":
                nxt = lo
                looped = True
            elif self.play_mode == "bounce":
                self.play_dir = -1
                nxt = max(lo, hi - 1)
                for vs in self.video_streams:
                    vs.pause()
            else:
                self.stop_playback(push=True)
                return
        elif nxt < lo:
            if self.play_mode == "bounce":
                self.play_dir = 1
                nxt = min(hi, lo + 1)
                looped = True
            else:
                nxt = hi
                looped = True
        self.seek_frame(nxt, push=False, from_play_tick=not looped)
        if looped and self.is_playing and self.play_dir > 0:
            self._sync_active_video_playback(force_seek=True)

    def _on_fps_edited(self):
        try:
            val = max(1, min(240, int(self.ed_fps.text().strip() or "24")))
        except ValueError:
            val = 24
        self.ed_fps.setText(str(val))
        self._on_fps_changed(val)

    def _on_cache_edited(self):
        try:
            val = max(30, min(5000, int(self.ed_cache.text().strip() or "300")))
        except ValueError:
            val = 300
        self.ed_cache.setText(str(val))
        self.cache.set_max_frames(val)

    def _on_fps_changed(self, val):
        self.fps = max(1, int(val))
        if self.is_playing:
            self.play_timer.setInterval(max(8, int(round(1000.0 / self.fps))))
            self._sync_active_video_playback(force_seek=False)
        self._schedule_room_push(immediate=False)

    # ---------------------------------------------------- VIEWPORT CONTROLS
    def set_compare_mode(self, mode, push=True):
        self.compare_mode = mode
        labels = {"single": "Single", "side": "Side-by-Side", "wipe": "A/B Wipe"}
        if hasattr(self, "btn_compare"):
            self.btn_compare.setText(f"⊞ Compare: {labels.get(mode, 'Single')}")
        for m, act in getattr(self, "_cmp_actions", {}).items():
            act.setChecked(m == mode)
        self._refresh_viewport_images()
        if push:
            self._schedule_room_push(immediate=True)

    def set_draw_mode(self, mode):
        self.viewport.draw_mode = mode
        self.btn_draw.setChecked(mode == "draw")
        self.btn_arrow.setChecked(mode == "arrow")
        self.viewport.setCursor(Qt.CursorShape.CrossCursor if mode != "none" else Qt.CursorShape.ArrowCursor)

    def _pick_draw_color(self):
        col = QColorDialog.getColor(QColor(self.viewport.draw_color), self, "Annotation Color")
        if col.isValid():
            self.viewport.draw_color = col.name()
            self.btn_color.setStyleSheet(f"background-color: {col.name()}; border: 1px solid #94a3b8; border-radius: 4px;")

    def _clear_annotations_local(self):
        self.viewport.clear_current_frame_strokes()
        if self.room.room_id and not self._applying_remote:
            self.room.push_async({"clear_strokes": True})

    def _on_color_slider(self):
        self.viewport.exposure = self.sl_exp.value() / 100.0
        self.viewport.contrast = self.sl_con.value() / 100.0
        self.viewport.update()

    def _reset_all_view(self):
        self.sl_exp.setValue(100)
        self.sl_con.setValue(100)
        self.viewport.reset_view(emit=True)

    def _on_viewport_view_changed(self, immediate):
        if not self._applying_remote:
            self._schedule_room_push(immediate=immediate)

    def _on_viewport_stroke_finished(self, stroke):
        if self.room.room_id and not self._applying_remote:
            self.room.push_async({"stroke": stroke})

    def _on_viewport_wipe_changed(self, pct):
        if not self._applying_remote:
            self._schedule_room_push(immediate=False)

    # ------------------------------------------------------------ PLAYLISTS
    def _find_playlist_by_id(self, pl_id):
        for p in self.playlists:
            if p.get("id") == pl_id:
                return p
        return None

    def _refresh_playlists_widget(self):
        self.list_playlists.clear()
        for pl in self.playlists:
            if not pl.get("id"):
                pl["id"] = uuid.uuid4().hex[:8]
            cnt = len(pl.get("items") or [])
            creator = (pl.get("created_by") or "").strip()
            it = QListWidgetItem(f"📋 {pl.get('name', 'Playlist')} ({cnt})")
            if creator:
                it.setToolTip(f"{pl.get('name', 'Playlist')} — Created by {creator}")
            it.setData(Qt.ItemDataRole.UserRole, pl["id"])
            self.list_playlists.addItem(it)

    def _create_playlist(self):
        name, ok = QInputDialog.getText(self, "New Playlist", "Playlist name:")
        if not ok or not name.strip():
            return
        self.playlists.append({
            "id": uuid.uuid4().hex[:8],
            "name": name.strip(),
            "created_by": self.backend.current_user(),
            "items": [],
        })
        self.backend.save_playlists(self.playlists)
        self._refresh_playlists_widget()

    def _on_playlist_clicked(self, item):
        pl_id = item.data(Qt.ItemDataRole.UserRole)
        pl = self._find_playlist_by_id(pl_id)
        if not isinstance(pl, dict):
            return
        self.active_playlist = pl
        self.lbl_context.setText(f"🎬 {self.proj_name}  •  📋 Playlist: {pl.get('name', 'Playlist')}")
        self._populate_versions_list()

    def _play_playlist_item(self, item):
        pl_id = item.data(Qt.ItemDataRole.UserRole)
        pl = self._find_playlist_by_id(pl_id) or {}
        resolved = []
        for entry in (pl.get("items") or []):
            m = self._find_media_by_entry(entry.get("seq"), entry.get("shot"), entry.get("key"), entry.get("name"))
            if m:
                resolved.append(m)
        if resolved:
            self.load_medias(resolved, cut_mode=True, push=True)
            self.start_playback(push=True)
        else:
            QMessageBox.information(self, "Empty Playlist", "No available media items in this playlist.")

    def _playlist_context_menu(self, pos):
        it = self.list_playlists.itemAt(pos)
        if not it:
            return
        pl_id = it.data(Qt.ItemDataRole.UserRole)
        pl = self._find_playlist_by_id(pl_id)
        if not pl:
            return
        can_del = self.backend.can_modify_playlist(pl)
        menu = QMenu(self)
        act_play = menu.addAction("▶ Play Cut")
        act_del = None
        if can_del:
            act_del = menu.addAction("🗑 Delete Playlist")
        else:
            locked = menu.addAction("🔒 Only Creator / Supe / Prod / Admin can delete")
            locked.setEnabled(False)
        chosen = menu.exec(self.list_playlists.mapToGlobal(pos))
        if chosen is act_play:
            self._play_playlist_item(it)
        elif act_del is not None and chosen is act_del:
            confirm = QMessageBox.question(
                self, "Delete Playlist",
                f"Delete playlist '{pl.get('name', 'Playlist')}'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return
            self.playlists = [p for p in self.playlists if p.get("id") != pl_id]
            if getattr(self, "active_playlist", None) is not None and self.active_playlist.get("id") == pl_id:
                self.active_playlist = None
            self.backend.save_playlists(self.playlists)
            self._refresh_playlists_widget()
            self._populate_versions_list()

    def _open_version_in_explorer(self, m):
        if not isinstance(m, dict):
            return
        rel = m.get("path") or ""
        if not rel and m.get("frames"):
            rel = m["frames"][0]
        if not rel:
            return
        abs_p = os.path.abspath(os.path.join(self.backend.project_dir, rel))
        if os.name == "nt":
            if os.path.isfile(abs_p):
                subprocess.Popen(["explorer", f"/select,{abs_p}"])
            elif os.path.isdir(os.path.dirname(abs_p)):
                os.startfile(os.path.dirname(abs_p))
        else:
            target = os.path.dirname(abs_p) if os.path.isfile(abs_p) else abs_p
            if os.path.exists(target):
                subprocess.Popen(["xdg-open", target])

    def _version_context_menu(self, pos):
        it = self.list_versions.itemAt(pos)
        if not it:
            return
        m = it.data(Qt.ItemDataRole.UserRole)
        if not m:
            return
        menu = QMenu(self)
        act_explore = menu.addAction("📂 Open in Explorer")
        act_ctx_cut = menu.addAction("▶ Play Cut (Before / After Shots)...")
        checked = self._get_checked_versions()
        act_chk_cut = menu.addAction(f"▶ Play {len(checked)} Checked Versions as Cut") if len(checked) >= 2 else None
        act_rem_pl = None
        if getattr(self, "active_playlist", None) is not None:
            pl_ref = self._find_playlist_by_id(self.active_playlist.get("id"))
            if pl_ref is not None:
                if self.backend.can_modify_playlist(pl_ref):
                    act_rem_pl = menu.addAction("✕ Remove from this Playlist")
                else:
                    locked_rem = menu.addAction("🔒 Only Creator / Supe / Prod / Admin can remove")
                    locked_rem.setEnabled(False)
        menu.addSeparator()
        add_sub = menu.addMenu("➕ Add to Playlist")
        if not self.playlists:
            act_none = add_sub.addAction("(No playlists yet)")
            act_none.setEnabled(False)
        else:
            for pl in self.playlists:
                act = add_sub.addAction(pl.get("name", "Playlist"))
                act.triggered.connect(lambda _=False, pid=pl.get("id"), media=m: self._add_to_playlist(pid, media))
        chosen = menu.exec(self.list_versions.mapToGlobal(pos))
        if chosen is act_explore:
            self._open_version_in_explorer(m)
        elif chosen is act_ctx_cut:
            self._open_context_cut_dialog(m.get("seq", self.active_seq), m.get("shot", self.active_shot))
        elif act_chk_cut is not None and chosen is act_chk_cut:
            self.load_medias(checked, cut_mode=True, push=True)
            self.start_playback(push=True)
        elif act_rem_pl is not None and chosen is act_rem_pl:
            pl_ref = self._find_playlist_by_id(self.active_playlist.get("id"))
            if pl_ref is not None:
                k = _media_key(m)
                pl_ref["items"] = [x for x in (pl_ref.get("items") or []) if x.get("key") != k]
                self.active_playlist = pl_ref
                self.backend.save_playlists(self.playlists)
                self._refresh_playlists_widget()
                self._populate_versions_list()

    def _add_to_playlist(self, pl_or_id, m):
        pl = self._find_playlist_by_id(pl_or_id) if isinstance(pl_or_id, str) else pl_or_id
        if not isinstance(pl, dict):
            return
        items = pl.setdefault("items", [])
        k = _media_key(m)
        if not any(x.get("key") == k for x in items):
            items.append({
                "seq": m.get("seq", self.active_seq),
                "shot": m.get("shot", self.active_shot),
                "key": k,
                "name": m.get("name", ""),
                "added_by": self.backend.current_user(),
            })
            self.backend.save_playlists(self.playlists)
            self._refresh_playlists_widget()

    # ------------------------------------------------------- NOTES DRAWER
    def _toggle_notes_drawer(self):
        vis = self.btn_notes_toggle.isChecked()
        self.notes_drawer.setVisible(vis)
        if hasattr(self, "main_splitter"):
            sizes = self.main_splitter.sizes()
            if len(sizes) == 4:
                if vis:
                    note_w = 300
                    center_w = max(360, sizes[2] - note_w)
                    self.main_splitter.setSizes([sizes[0], sizes[1], center_w, note_w])
                else:
                    self.main_splitter.setSizes([sizes[0], sizes[1], sizes[2] + sizes[3], 0])
        if vis:
            self._load_notes()

    def _open_snapshot_lightbox(self, img_path, title="Annotated Snapshot"):
        from PySide6.QtWidgets import QDialog
        if not img_path or not os.path.isfile(img_path):
            return
        pm = QPixmap(img_path)
        if pm.isNull():
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(min(1200, max(640, pm.width() + 24)), min(820, max(420, pm.height() + 48)))
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(10, 10, 10, 10)
        lbl = QLabel()
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scaled = pm.scaled(dlg.width() - 24, dlg.height() - 48, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        lbl.setPixmap(scaled)
        lay.addWidget(lbl, stretch=1)
        dlg.exec()

    def _clear_notes_chat(self):
        while self.notes_chat_layout.count():
            item = self.notes_chat_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                sub = item.layout()
                while sub.count():
                    si = sub.takeAt(0)
                    if si.widget() is not None:
                        si.widget().deleteLater()

    def _load_notes(self):
        self._clear_notes_chat()
        if not self.active_seq or not self.active_shot:
            self.notes_chat_layout.addStretch()
            return
        loading = QLabel("Loading shot chat...")
        loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading.setStyleSheet("color: #64748b; font-size: 11px; padding: 20px 8px; border: none;")
        self.notes_chat_layout.addWidget(loading)
        self.notes_chat_layout.addStretch()

        seq_snap, shot_snap = self.active_seq, self.active_shot
        self._notes_req_id = getattr(self, "_notes_req_id", 0) + 1
        req_id = self._notes_req_id

        class _NotesFetchThread(QThread):
            done = Signal(int, str, str, list)

            def __init__(self, backend, rid, seq, shot):
                super().__init__()
                self._backend = backend
                self._rid = rid
                self._seq = seq
                self._shot = shot

            def run(self):
                comments = []
                try:
                    comments = self._backend.get_comments(self._seq, self._shot)
                    for c in comments:
                        att = (c.get("attachment") or "").strip()
                        if att:
                            c["_resolved_att_path"] = self._backend.get_attachment_path(att)
                except Exception:
                    pass
                self.done.emit(self._rid, self._seq, self._shot, comments)

        worker = _NotesFetchThread(self.backend, req_id, seq_snap, shot_snap)
        self._active_notes_fetch = worker
        worker.done.connect(self._on_notes_loaded)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_notes_loaded(self, req_id, seq_snap, shot_snap, comments):
        if req_id != getattr(self, "_notes_req_id", 0):
            return
        if seq_snap != self.active_seq or shot_snap != self.active_shot:
            return
        self._clear_notes_chat()
        if not comments:
            empty = QLabel("No messages for this shot yet.\nDraw on a frame and send a note below.")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet("color: #64748b; font-size: 11px; padding: 24px 8px; border: none;")
            self.notes_chat_layout.addWidget(empty)
            self.notes_chat_layout.addStretch()
            return

        me_low = self.backend.current_user().lower()
        self.notes_chat_layout.addStretch()

        # Chronological chat order (oldest at top -> newest at bottom)
        for c in comments:
            auth = c.get("author_display") or c.get("author") or "artist"
            desig = c.get("author_designation") or ""
            ts = c.get("timestamp") or ""
            txt = (c.get("text") or "").strip()
            att_name = (c.get("attachment") or "").strip()
            att_cap = (c.get("attachment_caption") or "").strip()
            is_me = (str(auth).strip().lower() == me_low)

            row_w = QWidget()
            row_w.setStyleSheet("background: transparent;")
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(6)

            bubble = QFrame()
            if is_me:
                bubble.setStyleSheet("QFrame { background-color: #132d48; border: 1px solid #0284c7; border-radius: 10px; }")
            else:
                bubble.setStyleSheet("QFrame { background-color: #192130; border: 1px solid #2e3b52; border-radius: 10px; }")
            bubble.setMaximumWidth(275)

            bl = QVBoxLayout(bubble)
            bl.setContentsMargins(9, 7, 9, 7)
            bl.setSpacing(5)

            hdr = QLabel(f"<b style='color:#f8fafc;'>{auth}</b> <span style='color:#94a3b8; font-size:10px;'>{desig}</span>")
            hdr.setTextFormat(Qt.TextFormat.RichText)
            hdr.setWordWrap(True)
            hdr.setStyleSheet("border: none; background: transparent;")
            bl.addWidget(hdr)

            if att_name:
                att_path = c.get("_resolved_att_path") or self.backend.get_attachment_path(att_name)
                if att_path and os.path.isfile(att_path):
                    pm = QPixmap(att_path)
                    if not pm.isNull():
                        thumb = pm.scaled(248, 150, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                        img_btn = QPushButton()
                        img_btn.setIcon(QIcon(thumb))
                        img_btn.setIconSize(thumb.size())
                        img_btn.setFixedSize(thumb.width() + 6, thumb.height() + 6)
                        img_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                        img_btn.setToolTip("Click to view full-size annotated snapshot")
                        img_btn.setStyleSheet("QPushButton { background-color: #090d14; border: 1px solid #334155; border-radius: 6px; padding: 2px; } QPushButton:hover { border-color: #38bdf8; }")
                        img_btn.clicked.connect(lambda _=False, p=att_path, cap=att_cap: self._open_snapshot_lightbox(p, cap or "Annotated Snapshot"))
                        bl.addWidget(img_btn)
                        if att_cap:
                            cap_lbl = QLabel(f"🎞 {att_cap}")
                            cap_lbl.setStyleSheet("color: #38bdf8; font-size: 10px; font-weight: 600; border: none;")
                            bl.addWidget(cap_lbl)

            if txt and txt != "(Annotated Snapshot)":
                body = QLabel(txt)
                body.setWordWrap(True)
                body.setStyleSheet("font-size: 12px; color: #f1f5f9; border: none; background: transparent;")
                bl.addWidget(body)

            ts_lbl = QLabel(ts)
            ts_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
            ts_lbl.setStyleSheet("color: #64748b; font-size: 9px; border: none; background: transparent;")
            bl.addWidget(ts_lbl)

            if is_me:
                row_l.addStretch()
                row_l.addWidget(bubble)
            else:
                row_l.addWidget(bubble)
                row_l.addStretch()

            self.notes_chat_layout.addWidget(row_w)

        # Auto-scroll chat to newest message at bottom
        QTimer.singleShot(30, lambda: self.notes_scroll.verticalScrollBar().setValue(
            self.notes_scroll.verticalScrollBar().maximum()
        ))

    def _post_note(self):
        if not self.active_seq or not self.active_shot:
            QMessageBox.warning(self, "No Shot", "Select a sequence and shot first.")
            return
        if getattr(self, "_note_uploading", False):
            return
        txt = self.ed_note.toPlainText().strip()
        if not txt and not self.chk_attach_frame.isChecked():
            return

        self._note_uploading = True
        self.btn_post_note.setEnabled(False)
        self.note_upload_wrap.setVisible(True)
        self.pb_note_upload.setValue(5)
        self.lbl_note_upload.setText("Capturing annotated frame..." if self.chk_attach_frame.isChecked() else "Preparing note...")
        QApplication.processEvents()

        png_bytes = self.viewport.capture_annotated_png() if self.chk_attach_frame.isChecked() else None
        flbl = f"Frame {self.cur_frame + 1}/{self.max_frames}"
        seq_snap, shot_snap = self.active_seq, self.active_shot
        note_text = txt or "(Annotated Snapshot)"

        class _NoteUploadThread(QThread):
            progress = Signal(int, str)
            finished_upload = Signal(bool, bool, str)

            def __init__(self, backend, seq, shot, text, frame_lbl, img_bytes):
                super().__init__()
                self._backend = backend
                self._seq = seq
                self._shot = shot
                self._text = text
                self._frame_lbl = frame_lbl
                self._img_bytes = img_bytes

            def run(self):
                try:
                    synced, has_att = self._backend.post_comment(
                        self._seq, self._shot, self._text, self._frame_lbl, self._img_bytes,
                        progress_cb=lambda p, m: self.progress.emit(p, m),
                    )
                    self.finished_upload.emit(bool(synced), bool(has_att), "")
                except Exception as e:
                    self.finished_upload.emit(False, False, str(e))

        worker = _NoteUploadThread(self.backend, seq_snap, shot_snap, note_text, flbl, png_bytes)
        self._active_note_upload = worker
        worker.progress.connect(self._on_note_upload_progress)
        worker.finished_upload.connect(self._on_note_upload_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_note_upload_progress(self, pct, msg):
        self.pb_note_upload.setValue(max(0, min(100, int(pct))))
        self.lbl_note_upload.setText(str(msg))

    def _on_note_upload_finished(self, synced, has_att, err_msg):
        self._note_uploading = False
        self.btn_post_note.setEnabled(True)
        if err_msg:
            self.lbl_note_upload.setText(f"Upload error: {err_msg}")
            self.lbl_note_upload.setStyleSheet("color: #f87171; font-size: 10px; font-weight: 600; border: none;")
        else:
            self.pb_note_upload.setValue(100)
            self.lbl_note_upload.setText("✓ Synced to Google Drive" if synced else "✓ Saved locally")
            self.lbl_note_upload.setStyleSheet("color: #4ade80; font-size: 10px; font-weight: 600; border: none;")
            self.ed_note.clear()
            self._load_notes()
        QTimer.singleShot(1800, self._hide_note_upload_bar)

    def _hide_note_upload_bar(self):
        if not getattr(self, "_note_uploading", False):
            self.note_upload_wrap.setVisible(False)
            self.lbl_note_upload.setStyleSheet("color: #38bdf8; font-size: 10px; font-weight: 600; border: none;")

    # -------------------------------------------------- LIVE SCREENING ROOM
    def _collect_room_state(self):
        mr = self.viewport.get_media_content_rect()
        items = []
        for m in self.active_medias:
            items.append({
                "seq": m.get("seq", self.active_seq),
                "shot": m.get("shot", self.active_shot),
                "key": _media_key(m),
                "name": m.get("name", ""),
                "type": m.get("type", "sequence"),
                "path": m.get("path", ""),
                "frames": list(m.get("frames") or []),
                "creator": m.get("creator", ""),
                "creator_designation": m.get("creator_designation", ""),
                "created_at": m.get("created_at", ""),
            })
        return {
            "seq": self.active_seq,
            "shot": self.active_shot,
            "compareMode": self.compare_mode,
            "isCutMode": self.is_cut_mode,
            "items": items,
            "currentFrameIndex": int(self.cur_frame),
            "isPlaying": bool(self.is_playing),
            "playDirection": int(self.play_dir),
            "currentFps": int(self.fps),
            "playMode": self.play_mode,
            "wipePercent": int(self.viewport.wipe_percent),
            "scale": float(self.viewport.scale),
            "panX": float(self.viewport.pan_x),
            "panY": float(self.viewport.pan_y),
            "panXNorm": float(self.viewport.pan_x / max(1.0, mr.width())),
            "panYNorm": float(self.viewport.pan_y / max(1.0, mr.height())),
        }

    def _schedule_room_push(self, immediate=False):
        if not self.room.room_id or self._applying_remote:
            return
        if immediate:
            self._room_push_timer.stop()
            self._push_room_state_now()
        else:
            self._room_push_timer.start(45)

    def _push_room_state_now(self):
        if not self.room.room_id or self._applying_remote:
            return
        self.room.push_async({"state": self._collect_room_state()})

    def _create_room(self):
        res = self.room.create_room(self._collect_room_state())
        if not res.get("ok"):
            QMessageBox.warning(self, "Screening Room Error", res.get("error") or "Could not create room.")
            return
        self.ed_room_id.setText(self.room.room_id)
        QApplication.clipboard().setText(self.room.room_id)

    def _join_room(self):
        rid = self.ed_room_id.text().strip().upper()
        res = self.room.join_room(rid)
        if not res.get("ok"):
            QMessageBox.warning(self, "Join Room Error", res.get("error") or "Could not join room.")
            return
        self._on_room_update(res)

    def _copy_client_link(self):
        base = self.backend.get_relay_base_url()
        if not base or not self.room.room_id:
            return
        link = f"{base}/review/{self.room.room_id}"
        QApplication.clipboard().setText(link)
        QMessageBox.information(self, "Client Review Link Copied", f"Link copied to clipboard:\n\n{link}")

    def _on_room_status(self, text, connected):
        self.lbl_room_status.setText(text)
        self.lbl_room_status.setStyleSheet(f"color: {'#4ade80' if connected else '#94a3b8'}; font-size: 11px; border: none;")
        self.btn_room_leave.setVisible(connected)
        self.btn_share_link.setVisible(connected and self.backend.can_share_client_link())
        if not connected:
            self.viewport.room_health_text = ""
            self.viewport.update()

    def _find_media_by_entry(self, seq, shot, key, name):
        seq_map = self.project_data.get(seq) or {}
        if not shot:
            for m in (seq_map.get("__seq_edit__") or []):
                if (key and _media_key(m) == key) or (name and m.get("name") == name):
                    mc = dict(m); mc["seq"] = seq; mc["shot"] = ""; mc["_bucket"] = "Seq Edit"
                    return mc
        shot_obj = seq_map.get(shot) if isinstance(seq_map.get(shot), dict) else {}
        bucket_labels = [
            ("render", "Nuke"), ("fbook", "Flipbook"), ("roto", "Roto"),
            ("plate_mov", "Plate Mov"), ("plate", "Plate"), ("ref", "Ref"),
        ]
        for b, blbl in bucket_labels:
            for m in (shot_obj.get(b) or []):
                if key and _media_key(m) == key:
                    mc = dict(m); mc["seq"] = seq; mc["shot"] = shot; mc["_bucket"] = blbl
                    return mc
        for b, blbl in bucket_labels:
            for m in (shot_obj.get(b) or []):
                if name and m.get("name") == name:
                    mc = dict(m); mc["seq"] = seq; mc["shot"] = shot; mc["_bucket"] = blbl
                    return mc
        # Fallback: also search sequence edits if key matches
        for m in (seq_map.get("__seq_edit__") or []):
            if (key and _media_key(m) == key) or (name and m.get("name") == name):
                mc = dict(m); mc["seq"] = seq; mc["shot"] = ""; mc["_bucket"] = "Seq Edit"
                return mc
        return None

    def _on_room_update(self, res):
        mems = res.get("members") or []
        rtt = res.get("rtt_ms")
        names = ", ".join(m.get("user", "?") for m in mems)
        self.lbl_room_status.setText(f"{self.room.room_id} • {len(mems)}/5 ({names})")
        if rtt is not None:
            self.viewport.room_health_text = f"● {self.room.room_id} | {rtt} ms | {len(mems)}/5"
            self.viewport.update()

        if isinstance(res.get("strokes"), list):
            self.viewport.stored_strokes = list(res["strokes"])
            self.viewport.update()

        st = res.get("state")
        if not isinstance(st, dict) or st.get("updated_by") == self.room.client_id:
            return

        self._applying_remote = True
        try:
            items = st.get("items") or []
            cur_keys = [_media_key(m) for m in self.active_medias]
            rem_keys = [it.get("key") for it in items]
            if rem_keys and (rem_keys != cur_keys or bool(st.get("isCutMode")) != self.is_cut_mode):
                resolved = []
                for it in items:
                    m = self._find_media_by_entry(it.get("seq"), it.get("shot"), it.get("key"), it.get("name"))
                    if m:
                        resolved.append(m)
                if resolved:
                    self.set_compare_mode(st.get("compareMode") or "single", push=False)
                    self.load_medias(resolved, cut_mode=bool(st.get("isCutMode")), push=False)

            if isinstance(st.get("scale"), (int, float)):
                self.viewport.scale = float(st["scale"])
                mr = self.viewport.get_media_content_rect()
                if isinstance(st.get("panXNorm"), (int, float)) and isinstance(st.get("panYNorm"), (int, float)):
                    self.viewport.pan_x = float(st["panXNorm"]) * max(1.0, mr.width())
                    self.viewport.pan_y = float(st["panYNorm"]) * max(1.0, mr.height())
                else:
                    self.viewport.pan_x = float(st.get("panX") or 0.0)
                    self.viewport.pan_y = float(st.get("panY") or 0.0)
                self.viewport.update()

            if isinstance(st.get("wipePercent"), (int, float)):
                self.viewport.wipe_percent = int(st["wipePercent"])
                self.viewport.update()

            if isinstance(st.get("currentFrameIndex"), (int, float)) and self.max_frames > 0:
                drift = max(15, int(self.fps * 0.75)) if st.get("isPlaying") else 0
                if abs(self.cur_frame - int(st["currentFrameIndex"])) > drift:
                    self.seek_frame(int(st["currentFrameIndex"]), push=False)

            if st.get("isPlaying") and not self.is_playing:
                self.start_playback(push=False)
            elif not st.get("isPlaying") and self.is_playing:
                self.stop_playback(push=False)
        finally:
            self._applying_remote = False

    def closeEvent(self, event):
        self.stop_playback(push=False)
        self.room.leave_room()
        event.accept()


def main():
    proj_dir = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
    app = QApplication.instance() or QApplication(sys.argv)
    win = PipeReviewWindow(proj_dir)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
