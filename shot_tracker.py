import http.server
import socketserver
import sys
import os
import re
import copy
import time
import json
import uuid
import queue
import base64
import shutil
import socket
import datetime
import hashlib
import secrets
import mimetypes
import subprocess
import threading
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import studio_config

PROJECT_DIR = sys.argv[1] if len(sys.argv) > 1 else "."
PORT = 8082

LOCAL_CONFIG_DIR = os.path.join(PROJECT_DIR, ".projectconfig")
STORAGE_CONFIG_FILE = os.path.join(LOCAL_CONFIG_DIR, "storage_config.json")
SYNC_ACCESS_FILE = os.path.join(LOCAL_CONFIG_DIR, "sync_access.json")
SESSION_FILE = os.path.join(LOCAL_CONFIG_DIR, "jarvis_session.json")
CLOUD_CACHE_DIR = os.path.join(LOCAL_CONFIG_DIR, "_cloud_cache")
PROJECT_INFO_FILE = os.path.join(PROJECT_DIR, "project_info.json")
try:
    studio_config.hide_project_internal_items(PROJECT_DIR)
except Exception:
    pass

CACHE_LOCK = threading.Lock()
DISK_LOCK = threading.Lock()

DEPARTMENTS = [
    "FX",
    "Lighting",
    "Comp",
    "Animation",
    "Roto",
    "Prep / Paint",
    "Modelling",
    "Texturing",
    "Crowd",
    "Production",
    "Supervisor",
]

SHOT_SYNC_FOLDERS = [
    "Houdini",
    "nuke",
    "blender",
    "cam",
    "alembic",
    "usd",
    "fbx",
    "plate",
    "plate_mov",
    "texture",
    "roto",
    "ref",
    "mic",
]

IGNORED_TOP_DIRS = {
    "sequence_ref_edit", "hdri", "ref", "texture", "assets", "global",
    ".git", "__pycache__", ".projectconfig"
}

DEFAULT_PERMISSIONS = {
    "can_sync": False,
    "see_other_shots": False,
    "read_note_history": True,
    "edit_frame_range": False,
    "set_due_dates": False,
    "assign_tasks": False,
    "edit_status": False,
    "reply_notes": True,
}

ADMIN_PERMISSIONS = {k: True for k in DEFAULT_PERMISSIONS}

SESSIONS = {}

MEM_STORE = {
    "loaded": False,
    "tracker": {},
    "users": None,
    "notifications": {},
    "tracker_mtime": 0,
    "users_mtime": 0,
    "notif_mtime": 0,
    "bundle_supported": True,
}

SYNC_STATUS = {
    "pending": 0,
    "syncing": False,
    "last_error": "",
    "last_sync": "",
}

WRITE_QUEUE = queue.Queue()
_WORKERS_STARTED = False


def atomic_write_json(filepath, data):
    with DISK_LOCK:
        parent = os.path.dirname(filepath)
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{filepath}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)


def compute_studio_id(users_db):
    """Derives the shared Studio ID from project admins so Shot Tracker, Sync Manager, and Render Manager match."""
    env_sid = (os.environ.get("JARVIS_STUDIO_ID") or "").strip().lower()
    if env_sid:
        return env_sid
    users_map = (users_db or {}).get("users", {})
    admins = sorted(
        u.strip().lower()
        for u, info in users_map.items()
        if isinstance(info, dict) and info.get("is_admin")
    )
    if admins:
        return hashlib.sha256(",".join(admins).encode("utf-8")).hexdigest()[:12]
    return "default"


def persist_shared_session(user, tracker_data=None, users_db=None, notify_sync=True):
    """Saves active Shot Tracking login & access info into .projectconfig/jarvis_session.json."""
    if not isinstance(user, dict) or not user.get("username"):
        return
    try:
        if tracker_data is None or users_db is None:
            with CACHE_LOCK:
                tracker_data = copy.deepcopy(MEM_STORE["tracker"])
                users_db = copy.deepcopy(MEM_STORE["users"])
        uname = user["username"]
        is_adm = bool(user.get("is_admin", False))
        perms = ADMIN_PERMISSIONS if is_adm else user.get("permissions", DEFAULT_PERMISSIONS)
        assigned = []
        for seq, shots in (tracker_data or {}).items():
            if not isinstance(shots, dict):
                continue
            for shot, rec in shots.items():
                if is_user_assigned_to_shot(rec, uname):
                    assigned.append(f"{seq}/{shot}")
        assigned.sort()
        atomic_write_json(SESSION_FILE, {
            "username": uname,
            "display_name": user.get("display_name", uname),
            "role": user.get("role", "FX"),
            "is_admin": is_adm,
            "can_sync": is_adm or bool(perms.get("can_sync", False)),
            "assigned_shots": assigned,
            "studio_id": compute_studio_id(users_db),
            "project": os.path.basename(os.path.abspath(PROJECT_DIR)),
            "hostname": socket.gethostname(),
            "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        if notify_sync:
            def _ping_sync():
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:8083/api/farm_heartbeat",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=2.0)
                except Exception:
                    pass
            threading.Thread(target=_ping_sync, daemon=True).start()
    except Exception as e:
        print(f"Could not write jarvis_session.json: {e}")


def extract_gdrive_folder_id(raw_link):
    if not raw_link:
        return ""
    s = str(raw_link).strip()
    m = re.search(r"/folders/([a-zA-Z0-9_-]+)", s) or re.search(r"[?&]id=([a-zA-Z0-9_-]+)", s)
    return m.group(1) if m else s


def encode_sync_key(webapp_url, gdrive_folder_link=""):
    """Packs Web App URL + Folder ID into a single shareable 'JPIPE-...' key."""
    if not webapp_url:
        return ""
    payload = {
        "u": webapp_url.strip(),
        "f": extract_gdrive_folder_id(gdrive_folder_link),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"JPIPE-{token}"


def decode_sync_key(raw_key):
    """Unpacks a 'JPIPE-...' key back into (webapp_url, folder_id)."""
    s = (raw_key or "").strip()
    if not s.startswith("JPIPE-"):
        raise ValueError("Invalid Project Sync Key format.")
    b64 = s[6:].strip()
    b64 += "=" * (-len(b64) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        webapp_url = (data.get("u") or "").strip()
        folder_id = (data.get("f") or "").strip()
        if not webapp_url.lower().startswith("https://"):
            raise ValueError("Key does not contain a valid sync URL.")
        return webapp_url, folder_id
    except Exception:
        raise ValueError("Invalid or corrupted Project Sync Key. Ask your Admin to copy it again.")


def _is_standalone_mode():
    try:
        scfg = studio_config.load_studio_config()
        return not bool(scfg.get("configured"))
    except Exception:
        return True


def _get_standalone_username():
    try:
        scfg = studio_config.load_studio_config()
    except Exception:
        scfg = {}
    return (
        os.environ.get("VFX_USER")
        or scfg.get("username")
        or os.environ.get("USERNAME")
        or os.environ.get("USER")
        or "artist"
    ).strip() or "artist"


def _ensure_standalone_local_user(uname):
    ensure_local_dirs()
    ufile = os.path.join(LOCAL_CONFIG_DIR, "tracker_users.json")
    local_db = normalize_users_db(_read_local_json(ufile, {}))
    matched_key = next((k for k in local_db["users"].keys() if k.lower() == uname.lower()), None)
    if not matched_key:
        local_db["users"][uname] = {
            "username": uname,
            "display_name": uname,
            "role": "Standalone Artist",
            "is_admin": True,
            "pin_hash": "",
            "permissions": dict(ADMIN_PERMISSIONS),
            "sync_folders": [],
            "sync_keywords": [],
        }
        _write_local_json(ufile, local_db)
        matched_key = uname
    return matched_key, local_db["users"][matched_key]


def load_storage_config():
    if os.path.isfile(STORAGE_CONFIG_FILE):
        try:
            with open(STORAGE_CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                if isinstance(cfg, dict) and cfg.get("configured"):
                    return {
                        "configured": True,
                        "mode": cfg.get("mode", "local"),
                        "webapp_url": (cfg.get("webapp_url") or "").strip(),
                        "gdrive_folder_link": (cfg.get("gdrive_folder_link") or "").strip(),
                        "folder_name": (cfg.get("folder_name") or "").strip(),
                    }
        except Exception as e:
            print(f"Error reading storage_config.json: {e}")
    # Standalone mode: automatically use Local Project Drive without prompting for Google Drive setup
    if _is_standalone_mode():
        proj_name = os.path.basename(os.path.abspath(PROJECT_DIR))
        try:
            return save_storage_config("local", folder_name=f"Local: {proj_name}")
        except Exception:
            return {
                "configured": True,
                "mode": "local",
                "webapp_url": "",
                "gdrive_folder_link": "",
                "folder_name": f"Local: {proj_name}",
            }
    return {
        "configured": False,
        "mode": "local",
        "webapp_url": "",
        "gdrive_folder_link": "",
        "folder_name": "",
    }


def save_storage_config(mode, webapp_url="", gdrive_folder_link="", folder_name=""):
    os.makedirs(LOCAL_CONFIG_DIR, exist_ok=True)
    cfg = {
        "configured": True,
        "mode": mode,
        "webapp_url": (webapp_url or "").strip(),
        "gdrive_folder_link": (gdrive_folder_link or "").strip(),
        "folder_name": (folder_name or "").strip(),
    }
    atomic_write_json(STORAGE_CONFIG_FILE, cfg)
    return cfg


def ensure_local_dirs():
    os.makedirs(LOCAL_CONFIG_DIR, exist_ok=True)
    os.makedirs(os.path.join(LOCAL_CONFIG_DIR, "thumbnails"), exist_ok=True)
    os.makedirs(os.path.join(LOCAL_CONFIG_DIR, "attachments"), exist_ok=True)
    os.makedirs(os.path.join(CLOUD_CACHE_DIR, "thumbnails"), exist_ok=True)
    os.makedirs(os.path.join(CLOUD_CACHE_DIR, "attachments"), exist_ok=True)

    for fname in ("tracker.json", "tracker_users.json"):
        old_p = os.path.join(PROJECT_DIR, fname)
        new_p = os.path.join(LOCAL_CONFIG_DIR, fname)
        if os.path.isfile(old_p) and not os.path.isfile(new_p):
            try:
                shutil.move(old_p, new_p)
            except Exception:
                pass


def get_cloud_tracker_filename(cfg=None):
    """Returns project-scoped tracker filename (e.g. tracker_mvp.json) so multiple projects in one Studio folder stay isolated."""
    cfg = cfg or load_storage_config()
    pname = (cfg.get("project_name") or "").strip()
    if not pname:
        pname = os.path.basename(os.path.abspath(PROJECT_DIR))
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", pname.lower()).strip("_")
    return f"tracker_{slug}.json" if slug else "tracker.json"


def _get_local_valid_shots_map():
    """Returns {seq: set(shots)} from project_info.json and disk folders so foreign-project shots are never merged."""
    valid = {}
    if os.path.exists(PROJECT_INFO_FILE):
        try:
            with open(PROJECT_INFO_FILE, "r", encoding="utf-8") as f:
                pinfo = json.load(f)
            for seq, shots in (pinfo.get("sequences") or {}).items():
                if not seq or seq.startswith(".") or seq.lower() in IGNORED_TOP_DIRS:
                    continue
                valid.setdefault(seq, set()).update(str(s) for s in (shots or []) if s)
        except Exception:
            pass
    try:
        for seq in os.listdir(PROJECT_DIR):
            if seq.startswith(".") or seq.lower() in IGNORED_TOP_DIRS:
                continue
            seq_path = os.path.join(PROJECT_DIR, seq)
            if not os.path.isdir(seq_path):
                continue
            shots_in_dir = [
                s for s in os.listdir(seq_path)
                if os.path.isdir(os.path.join(seq_path, s)) and not s.startswith(".") and s != "sequence_ref_edit"
            ]
            if shots_in_dir:
                valid.setdefault(seq, set()).update(shots_in_dir)
    except Exception:
        pass
    return valid


def _filter_tracker_by_valid_shots(data, valid_map):
    if not isinstance(data, dict) or not valid_map:
        return data if isinstance(data, dict) else {}
    filtered = {}
    for seq, shots in data.items():
        if seq not in valid_map or not isinstance(shots, dict):
            continue
        allowed = valid_map[seq]
        kept = {sh: rec for sh, rec in shots.items() if sh in allowed}
        if kept:
            filtered[seq] = kept
    return filtered


def cloud_request(action, payload=None, webapp_url=None, folder_link=None, timeout=25):
    cfg = load_storage_config()
    url = (webapp_url or cfg.get("webapp_url") or "").strip()
    f_link = folder_link if folder_link is not None else cfg.get("gdrive_folder_link", "")

    if not url:
        raise RuntimeError("Google Drive Cloud Sync link is not configured.")

    body = dict(payload or {})
    body["action"] = action
    fid = extract_gdrive_folder_id(f_link)
    if fid:
        body["folder_id"] = fid

    raw_bytes = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_bytes,
        headers={"Content-Type": "text/plain; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Google Drive Bridge HTTP {e.code}: check that Web App access is set to 'Anyone'.")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach Google Drive Bridge: {e.reason}")

    try:
        parsed = json.loads(resp_text)
    except Exception:
        raise RuntimeError(
            "Invalid response from link. Make sure you pasted the deployed Google Apps Script Web App URL "
            "(ending in /exec) with access set to 'Anyone'."
        )

    if not parsed.get("ok"):
        raise RuntimeError(parsed.get("error") or f"Cloud action '{action}' failed.")
    return parsed


def hash_pin(pin_str):
    if not pin_str:
        return ""
    return hashlib.sha256(pin_str.encode("utf-8")).hexdigest()


def detect_default_username():
    for key in ("VFX_USER", "USERNAME", "USER"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return "admin"


def normalize_users_db(data):
    if isinstance(data, dict) and data.get("users"):
        for u in data["users"].values():
            raw_perms = dict(u.get("permissions", {}))
            raw_perms.pop("edit_mic_paths", None)
            if "edit_status_notes" in raw_perms:
                legacy_val = bool(raw_perms.pop("edit_status_notes"))
                raw_perms.setdefault("edit_status", legacy_val)
                raw_perms.setdefault("reply_notes", legacy_val)

            perms = dict(ADMIN_PERMISSIONS if u.get("is_admin") else DEFAULT_PERMISSIONS)
            for k in DEFAULT_PERMISSIONS:
                if k in raw_perms:
                    perms[k] = bool(raw_perms[k])
            if u.get("is_admin"):
                perms = dict(ADMIN_PERMISSIONS)
            u["permissions"] = perms

            sf = u.get("sync_folders")
            u["sync_folders"] = [str(x).strip() for x in sf if str(x).strip()] if isinstance(sf, list) else []
            sk = u.get("sync_keywords")
            u["sync_keywords"] = [str(x).strip() for x in sk if str(x).strip()] if isinstance(sk, list) else []
            u["has_pin"] = bool(u.get("pin_hash"))
        return data

    default_admin = detect_default_username()
    return {
        "users": {
            default_admin: {
                "username": default_admin,
                "display_name": default_admin,
                "role": "Supervisor",
                "is_admin": True,
                "pin_hash": hash_pin("1234"),
                "has_pin": True,
                "permissions": dict(ADMIN_PERMISSIONS),
                "sync_folders": [],
                "sync_keywords": [],
            }
        }
    }


def is_user_assigned_to_shot(rec, username):
    if not username:
        return False
    u_low = username.strip().lower()
    for a in rec.get("assignments", []):
        if (a.get("artist") or "").strip().lower() == u_low:
            return True
    legacy = (rec.get("assigned_to") or "").strip()
    if legacy:
        for part in legacy.split(","):
            if part.strip().lower() == u_low:
                return True
    return False


def append_activity(rec, user, category, summary):
    log = rec.setdefault("activity_log", [])
    log.append({
        "id": uuid.uuid4().hex[:10],
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "actor": user["username"],
        "actor_display": user.get("display_name") or user["username"],
        "category": category,
        "summary": summary,
    })
    if len(log) > 200:
        rec["activity_log"] = log[-200:]


def build_sync_access_manifest(tracker_data, users_db):
    manifest = {"updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "users": {}}
    users_map = (users_db or {}).get("users", {})
    for uname, u in users_map.items():
        is_adm = bool(u.get("is_admin"))
        perms = ADMIN_PERMISSIONS if is_adm else u.get("permissions", DEFAULT_PERMISSIONS)
        can_sync = is_adm or bool(perms.get("can_sync", False))
        see_others = is_adm or bool(perms.get("see_other_shots", False))

        assigned = []
        for seq, shots in (tracker_data or {}).items():
            if not isinstance(shots, dict):
                continue
            for shot, rec in shots.items():
                if is_user_assigned_to_shot(rec, uname):
                    assigned.append(f"{seq}/{shot}")
        assigned.sort()

        manifest["users"][uname] = {
            "can_sync": can_sync,
            "is_admin": is_adm,
            "see_other_shots": see_others,
            "assigned_shots": assigned,
            "sync_folders": [] if is_adm else list(u.get("sync_folders", [])),
            "sync_keywords": [] if is_adm else list(u.get("sync_keywords", [])),
        }
    return manifest


def write_sync_access_manifest():
    try:
        with CACHE_LOCK:
            t_copy = copy.deepcopy(MEM_STORE["tracker"])
            u_copy = copy.deepcopy(MEM_STORE["users"])
        if not u_copy:
            return
        manifest = build_sync_access_manifest(t_copy, u_copy)
        atomic_write_json(SYNC_ACCESS_FILE, manifest)

        # Keep shared jarvis_session.json in sync if a user is already logged in
        if os.path.isfile(SESSION_FILE):
            try:
                with open(SESSION_FILE, "r", encoding="utf-8") as f:
                    sess = json.load(f)
                cur_u = (sess.get("username") or "").strip()
                matched = next((k for k in u_copy["users"].keys() if k.lower() == cur_u.lower()), None)
                if matched:
                    persist_shared_session(u_copy["users"][matched], t_copy, u_copy, notify_sync=False)
            except Exception:
                pass
    except Exception as e:
        print(f"Could not write sync_access.json: {e}")


def write_syncthing_ignore_for_user(username, is_admin, sync_all=False, sync_folders=None, sync_keywords=None):
    stignore_path = os.path.join(PROJECT_DIR, ".stignore")
    full_data, _ = load_merged_tracker_data()

    if is_admin and sync_all:
        lines = [
            "// Jarvis Pipe — Admin Full Project Sync",
            "// Generated by Master Shot Tracker",
            ".projectconfig/_cloud_cache",
            "*.tmp",
            "",
        ]
        with DISK_LOCK:
            with open(stignore_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
        total_shots = sum(len(s) for s in full_data.values())
        return total_shots, []

    folders = [f.strip().strip("/\\") for f in (sync_folders or []) if f and str(f).strip()]
    keywords = [k.strip().strip("/\\") for k in (sync_keywords or []) if k and str(k).strip()]

    assigned_pairs = []
    assigned_seqs = set()
    for seq, shots in sorted(full_data.items()):
        for shot, rec in sorted(shots.items()):
            if is_user_assigned_to_shot(rec, username):
                assigned_pairs.append(f"{seq}/{shot}")
                assigned_seqs.add(seq)

    lines = [
        f"// Jarvis Pipe — Strict Assigned-Only Sync Filter for @{username}",
        f"// Updated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"// Allowed Folders: {', '.join(folders) if folders else ('(keywords only)' if keywords else 'All Shot Folders')}",
        f"// Custom Keywords: {', '.join(keywords) if keywords else 'None'}",
        "",
        "!/project_info.json",
        "!/.jarvis_history.json",
        "!/.jarvis_cache_whitelist.json",
        "!/.jarvis_render_queue",
        "!/.jarvis_render_queue/**",
        "!/.projectconfig",
        "!/.projectconfig/**",
        ".projectconfig/_cloud_cache",
        "",
    ]

    for seq in sorted(assigned_seqs):
        lines.append(f"!/{seq}")

    for rel_shot in assigned_pairs:
        lines.append(f"!/{rel_shot}")
        if not folders and not keywords:
            lines.append(f"!/{rel_shot}/**")
        else:
            for fld in folders:
                lines.append(f"!(?i)/{rel_shot}/{fld}")
                lines.append(f"!(?i)/{rel_shot}/{fld}/**")
            for kw in keywords:
                pat = kw if ("*" in kw or "?" in kw) else f"*{kw}*"
                lines.append(f"!(?i)/{rel_shot}/{pat}")
                lines.append(f"!(?i)/{rel_shot}/{pat}/**")

    lines.extend([
        "",
        "// Block all other unassigned shots and restricted subfolders from syncing",
        "*",
        "",
    ])

    with DISK_LOCK:
        with open(stignore_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

    return len(assigned_pairs), assigned_pairs


def enqueue_cloud_write(action, payload):
    with CACHE_LOCK:
        SYNC_STATUS["pending"] += 1
        SYNC_STATUS["last_error"] = ""
    WRITE_QUEUE.put((action, payload))


def _cloud_writer_loop():
    while True:
        action, payload = WRITE_QUEUE.get()
        try:
            cfg = load_storage_config()
            if cfg["mode"] == "gdrive_link" and cfg.get("webapp_url"):
                with CACHE_LOCK:
                    SYNC_STATUS["syncing"] = True
                res = cloud_request(action, payload, timeout=30)
                new_mtime = res.get("mtime", 0)
                with CACHE_LOCK:
                    cfile = get_cloud_tracker_filename(cfg)
                    if action in ("patch_shot", "write_json") and payload.get("file", "tracker.json") in ("tracker.json", cfile) and new_mtime:
                        MEM_STORE["tracker_mtime"] = max(MEM_STORE["tracker_mtime"], new_mtime)
                    SYNC_STATUS["last_error"] = ""
                    SYNC_STATUS["last_sync"] = datetime.datetime.now().strftime("%H:%M:%S")
        except Exception as e:
            print(f"[Cloud Write Error] {action}: {e}")
            with CACHE_LOCK:
                SYNC_STATUS["last_error"] = str(e)
        finally:
            with CACHE_LOCK:
                SYNC_STATUS["pending"] = max(0, SYNC_STATUS["pending"] - 1)
                if SYNC_STATUS["pending"] == 0:
                    SYNC_STATUS["syncing"] = False
            WRITE_QUEUE.task_done()


def _cloud_poller_loop():
    while True:
        time.sleep(12)
        try:
            cfg = load_storage_config()
            if cfg["mode"] != "gdrive_link" or not cfg.get("webapp_url"):
                continue
            with CACHE_LOCK:
                if SYNC_STATUS["pending"] > 0 or SYNC_STATUS["syncing"]:
                    continue
            sync_from_store(force=False)
        except Exception:
            pass


def start_background_workers():
    global _WORKERS_STARTED
    if _WORKERS_STARTED:
        return
    _WORKERS_STARTED = True
    threading.Thread(target=_cloud_writer_loop, daemon=True).start()
    threading.Thread(target=_cloud_poller_loop, daemon=True).start()


def _read_local_json(filename, default):
    ensure_local_dirs()
    path = os.path.join(LOCAL_CONFIG_DIR, filename)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f), os.path.getmtime(path)
        except Exception:
            pass
    return default, 0


def sync_from_store(force=False):
    cfg = load_storage_config()
    if cfg["mode"] != "gdrive_link":
        t_data, t_mt = _read_local_json("tracker.json", {})
        u_data, u_mt = _read_local_json("tracker_users.json", None)
        n_data, n_mt = _read_local_json("notifications.json", {})
        users_existed = isinstance(u_data, dict) and bool(u_data.get("users"))
        u_norm = normalize_users_db(u_data)
        if not users_existed:
            atomic_write_json(os.path.join(LOCAL_CONFIG_DIR, "tracker_users.json"), u_norm)
        with CACHE_LOCK:
            MEM_STORE["tracker"] = t_data if isinstance(t_data, dict) else {}
            MEM_STORE["users"] = u_norm
            MEM_STORE["notifications"] = n_data if isinstance(n_data, dict) else {}
            MEM_STORE["tracker_mtime"] = t_mt
            MEM_STORE["users_mtime"] = u_mt
            MEM_STORE["notif_mtime"] = n_mt
            MEM_STORE["loaded"] = True
            SYNC_STATUS["last_sync"] = datetime.datetime.now().strftime("%H:%M:%S")
        write_sync_access_manifest()
        return

    cloud_tracker_file = get_cloud_tracker_filename(cfg)
    with CACHE_LOCK:
        if not force and SYNC_STATUS["pending"] > 0:
            return
        try_bundle = MEM_STORE["bundle_supported"] and (cloud_tracker_file == "tracker.json")
        prev_t_mt = MEM_STORE["tracker_mtime"]

    t_data = u_data = n_data = None
    t_mt = u_mt = n_mt = 0

    if try_bundle:
        try:
            res = cloud_request("read_bundle", timeout=25)
            t_data = res.get("tracker")
            u_data = res.get("users")
            n_data = res.get("notifications")
            t_mt = res.get("tracker_mtime", 0)
            u_mt = res.get("users_mtime", 0)
            n_mt = res.get("notif_mtime", 0)
        except Exception as e:
            if "Unknown action" in str(e):
                with CACHE_LOCK:
                    MEM_STORE["bundle_supported"] = False
                try_bundle = False
            else:
                with CACHE_LOCK:
                    SYNC_STATUS["last_error"] = str(e)
                raise

    if not try_bundle:
        if not force and MEM_STORE["loaded"] and cloud_tracker_file == "tracker.json":
            st = cloud_request("sync_state", timeout=15)
            if st.get("mtime", 0) == prev_t_mt:
                return

        def _fetch(fname):
            r = cloud_request("read_json", {"file": fname}, timeout=25)
            return (r.get("data") if r.get("exists") else None), r.get("mtime", 0)

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_t = pool.submit(_fetch, cloud_tracker_file)
            f_u = pool.submit(_fetch, "tracker_users.json")
            f_n = pool.submit(_fetch, "notifications.json")
            t_data, t_mt = f_t.result()
            u_data, u_mt = f_u.result()
            n_data, n_mt = f_n.result()

        # One-time migration if project-scoped file doesn't exist yet on Drive
        if t_data is None and cloud_tracker_file != "tracker.json":
            local_t, _ = _read_local_json("tracker.json", {})
            valid_map = _get_local_valid_shots_map()
            if isinstance(local_t, dict) and local_t:
                t_data = _filter_tracker_by_valid_shots(local_t, valid_map)
            else:
                legacy_t, legacy_mt = _fetch("tracker.json")
                if isinstance(legacy_t, dict) and legacy_t:
                    t_data = _filter_tracker_by_valid_shots(legacy_t, valid_map)
                    t_mt = legacy_mt
            if isinstance(t_data, dict) and t_data:
                enqueue_cloud_write("write_json", {"file": cloud_tracker_file, "data": copy.deepcopy(t_data)})

    valid_map = _get_local_valid_shots_map()
    if isinstance(t_data, dict) and valid_map:
        t_data = _filter_tracker_by_valid_shots(t_data, valid_map)

    users_existed = isinstance(u_data, dict) and bool(u_data.get("users"))
    u_norm = normalize_users_db(u_data)

    with CACHE_LOCK:
        if not force and SYNC_STATUS["pending"] > 0:
            return
        MEM_STORE["tracker"] = t_data if isinstance(t_data, dict) else {}
        MEM_STORE["users"] = u_norm
        MEM_STORE["notifications"] = n_data if isinstance(n_data, dict) else {}
        MEM_STORE["tracker_mtime"] = t_mt or MEM_STORE["tracker_mtime"]
        MEM_STORE["users_mtime"] = u_mt
        MEM_STORE["notif_mtime"] = n_mt
        MEM_STORE["loaded"] = True
        SYNC_STATUS["last_error"] = ""
        SYNC_STATUS["last_sync"] = datetime.datetime.now().strftime("%H:%M:%S")

    write_sync_access_manifest()
    if not users_existed:
        enqueue_cloud_write("write_json", {"file": "tracker_users.json", "data": copy.deepcopy(u_norm)})


def ensure_cache_loaded():
    with CACHE_LOCK:
        loaded = MEM_STORE["loaded"]
    if not loaded:
        sync_from_store(force=True)


def load_users_db():
    ensure_cache_loaded()
    with CACHE_LOCK:
        return copy.deepcopy(MEM_STORE["users"])


def save_users_db(db):
    cfg = load_storage_config()
    now_mt = int(time.time() * 1000)
    with CACHE_LOCK:
        MEM_STORE["users"] = copy.deepcopy(db)
        MEM_STORE["users_mtime"] = now_mt
        MEM_STORE["loaded"] = True

    write_sync_access_manifest()
    if cfg["mode"] == "gdrive_link":
        enqueue_cloud_write("write_json", {"file": "tracker_users.json", "data": copy.deepcopy(db)})
    else:
        ensure_local_dirs()
        atomic_write_json(os.path.join(LOCAL_CONFIG_DIR, "tracker_users.json"), db)

    # Keep Studio-level _studio_config.json['users'] in sync for installer login & revocation
    threading.Thread(target=_sync_users_to_remote_studio, args=(copy.deepcopy(db),), daemon=True).start()


def _sync_users_to_remote_studio(db, active_project_name=None):
    try:
        scfg = studio_config.load_studio_config()
        if not scfg.get("configured"):
            return
        wurl = scfg.get("webapp_url")
        fid = scfg.get("gdrive_folder_id") or scfg.get("gdrive_folder_link")
        if not wurl or not fid:
            return
        remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=20)
        if not isinstance(remote, dict):
            remote = {}

        merged_tracker, _ = load_merged_tracker_data()
        manifest = build_sync_access_manifest(merged_tracker, db)
        m_users = manifest.get("users") or {}
        proj_name = active_project_name or os.path.basename(os.path.abspath(PROJECT_DIR))

        old_users = remote.get("users") if isinstance(remote.get("users"), dict) else {}
        new_users = {}
        assigned_for_proj = set()
        for uname, uinfo in (db.get("users") or {}).items():
            if not isinstance(uinfo, dict):
                continue
            m_info = m_users.get(uname) if isinstance(m_users.get(uname), dict) else {}
            proj_shots = list(m_info.get("assigned_shots") or [])
            if proj_shots:
                assigned_for_proj.add(uname)

            prev_u = old_users.get(uname) if isinstance(old_users.get(uname), dict) else {}
            by_proj = dict(prev_u.get("assigned_shots_by_project") or {})
            if proj_name:
                by_proj[proj_name] = proj_shots

            flat_shots = []
            for p_k, s_list in sorted(by_proj.items()):
                for s_item in (s_list or []):
                    flat_shots.append(f"{p_k}/{s_item}" if p_k else str(s_item))

            new_users[uname] = {
                "is_admin": bool(uinfo.get("is_admin", False)),
                "can_sync": bool(uinfo.get("is_admin", False) or (uinfo.get("permissions") or {}).get("can_sync", False)),
                "pin_hash": uinfo.get("pin_hash", ""),
                "role": uinfo.get("role", "FX"),
                "display_name": uinfo.get("display_name", uname),
                "assigned_shots": flat_shots if flat_shots else proj_shots,
                "assigned_shots_by_project": by_proj,
                "sync_folders": list(uinfo.get("sync_folders") or []),
                "sync_keywords": list(uinfo.get("sync_keywords") or []),
                "removed": False,
            }
        remote["users"] = new_users

        if proj_name:
            projects = dict(remote.get("projects") or {}) if isinstance(remote.get("projects"), dict) else {}
            existing_p = projects.get(proj_name) if isinstance(projects.get(proj_name), dict) else {}
            seqs = {seq: sorted(shots.keys()) for seq, shots in merged_tracker.items() if isinstance(shots, dict)}
            merged_assigned = sorted(set(existing_p.get("assigned_users") or []) | assigned_for_proj)
            existing_fid = existing_p.get("gdrive_folder_id") or ""
            root_fid_clean = studio_config.extract_gdrive_folder_id(fid)
            if not existing_fid or studio_config.extract_gdrive_folder_id(existing_fid) == root_fid_clean:
                existing_fid = studio_config.try_ensure_project_gdrive_folder(proj_name, webapp_url=wurl, folder_id=fid) or fid
            projects[proj_name] = {
                "name": proj_name,
                "gdrive_folder_id": existing_fid,
                "sequences": seqs or existing_p.get("sequences") or {},
                "assigned_users": merged_assigned,
                "created_at": existing_p.get("created_at") or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            remote["projects"] = projects

        if not remote.get("studio_id") and scfg.get("studio_id"):
            remote["studio_id"] = scfg["studio_id"]
        if not remote.get("studio_name") and scfg.get("studio_name"):
            remote["studio_name"] = scfg["studio_name"]
        studio_config.push_remote_studio_config(remote, webapp_url=wurl, folder_id=fid, timeout=20)
    except Exception as e:
        print(f"Could not sync users to remote studio config: {e}")


def auto_configure_from_studio():
    """Auto-configures Shot Tracker storage & users from studio_config.json (or Local Standalone Mode)."""
    scfg = studio_config.load_studio_config()
    if not scfg.get("configured"):
        proj_name = os.path.basename(os.path.abspath(PROJECT_DIR))
        cur_cfg = load_storage_config()
        if not cur_cfg.get("configured"):
            save_storage_config("local", folder_name=f"Local: {proj_name}")
        _ensure_standalone_local_user(_get_standalone_username())
        return
    proj_name = os.path.basename(os.path.abspath(PROJECT_DIR))
    wurl = scfg.get("webapp_url", "")
    studio_fid = scfg.get("gdrive_folder_id") or studio_config.extract_gdrive_folder_id(scfg.get("gdrive_folder_link", ""))
    if not wurl or not studio_fid:
        return

    remote = {}
    try:
        remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=studio_fid, timeout=15)
    except Exception:
        remote = {}

    proj_fid = studio_fid
    remote_projects = (remote.get("projects") or {}) if isinstance(remote, dict) else {}
    if isinstance(remote_projects.get(proj_name), dict) and remote_projects[proj_name].get("gdrive_folder_id"):
        proj_fid = remote_projects[proj_name]["gdrive_folder_id"]
    if not proj_fid or studio_config.extract_gdrive_folder_id(proj_fid) == studio_config.extract_gdrive_folder_id(studio_fid):
        ensured_fid = studio_config.try_ensure_project_gdrive_folder(proj_name, webapp_url=wurl, folder_id=studio_fid)
        if ensured_fid:
            proj_fid = ensured_fid

    cur_cfg = load_storage_config()
    if studio_config.is_local_studio(scfg):
        if not cur_cfg.get("configured") or cur_cfg.get("mode") != "local":
            save_storage_config(
                "local",
                webapp_url=wurl,
                gdrive_folder_link=proj_fid,
                folder_name=f"Local Studio: {scfg.get('studio_name', 'Studio')}/{proj_name}",
            )
    else:
        cur_fid = studio_config.extract_gdrive_folder_id(cur_cfg.get("gdrive_folder_link") or "")
        should_update_proj_folder = (
            cur_cfg.get("configured")
            and cur_cfg.get("mode") == "gdrive_link"
            and proj_fid
            and studio_config.extract_gdrive_folder_id(proj_fid) != studio_config.extract_gdrive_folder_id(studio_fid)
            and cur_fid == studio_config.extract_gdrive_folder_id(studio_fid)
        )
        if not cur_cfg.get("configured") or should_update_proj_folder:
            folder_link = f"https://drive.google.com/drive/folders/{proj_fid}"
            save_storage_config(
                "gdrive_link",
                webapp_url=wurl,
                gdrive_folder_link=folder_link,
                folder_name=f"{scfg.get('studio_name', 'Studio')}/{proj_name}",
            )

    # Merge studio users into local tracker_users.json if present
    remote_users = (remote.get("users") or {}) if isinstance(remote, dict) else {}
    if isinstance(remote_users, dict) and remote_users:
        ensure_local_dirs()
        ufile = os.path.join(LOCAL_CONFIG_DIR, "tracker_users.json")
        local_db = normalize_users_db(_read_local_json(ufile, {}))
        changed = False
        for uname, uinfo in remote_users.items():
            if not isinstance(uinfo, dict) or uinfo.get("removed"):
                continue
            existing = local_db["users"].get(uname)
            if not existing:
                is_adm = bool(uinfo.get("is_admin", False))
                perms = dict(ADMIN_PERMISSIONS) if is_adm else dict(DEFAULT_PERMISSIONS)
                if not is_adm:
                    perms["can_sync"] = bool(uinfo.get("can_sync", False))
                local_db["users"][uname] = {
                    "username": uname,
                    "display_name": uinfo.get("display_name") or uname,
                    "role": uinfo.get("role") or "FX",
                    "is_admin": is_adm,
                    "pin_hash": uinfo.get("pin_hash") or "",
                    "has_pin": bool(uinfo.get("pin_hash")),
                    "permissions": perms,
                    "sync_folders": list(uinfo.get("sync_folders") or []),
                    "sync_keywords": list(uinfo.get("sync_keywords") or []),
                }
                changed = True
            elif uinfo.get("pin_hash") and not existing.get("pin_hash"):
                existing["pin_hash"] = uinfo["pin_hash"]
                existing["has_pin"] = True
                changed = True
        if changed:
            atomic_write_json(ufile, local_db)


def switch_active_project_dir(new_dir):
    """Switches the active project directory and resets in-memory tracker cache."""
    global PROJECT_DIR, LOCAL_CONFIG_DIR, STORAGE_CONFIG_FILE, SYNC_ACCESS_FILE
    global SESSION_FILE, CLOUD_CACHE_DIR, PROJECT_INFO_FILE
    abs_dir = os.path.abspath(new_dir)
    with DISK_LOCK:
        PROJECT_DIR = abs_dir
        LOCAL_CONFIG_DIR = os.path.join(PROJECT_DIR, ".projectconfig")
        STORAGE_CONFIG_FILE = os.path.join(LOCAL_CONFIG_DIR, "storage_config.json")
        SYNC_ACCESS_FILE = os.path.join(LOCAL_CONFIG_DIR, "sync_access.json")
        SESSION_FILE = os.path.join(LOCAL_CONFIG_DIR, "jarvis_session.json")
        CLOUD_CACHE_DIR = os.path.join(LOCAL_CONFIG_DIR, "_cloud_cache")
        PROJECT_INFO_FILE = os.path.join(PROJECT_DIR, "project_info.json")
    with CACHE_LOCK:
        MEM_STORE["loaded"] = False
        MEM_STORE["tracker"] = {}
        MEM_STORE["users"] = {}
        MEM_STORE["notifications"] = {}
        MEM_STORE["tracker_mtime"] = 0
        MEM_STORE["users_mtime"] = 0
        MEM_STORE["notif_mtime"] = 0
    ensure_local_dirs()
    auto_configure_from_studio()


def get_accessible_projects_for_user(username, is_admin):
    """
    Returns list of projects visible to this user:
      - Admin: all Studio projects + all local projects in projects_data.json
      - Artist: Studio projects assigned to this user + local projects (if standalone)
    """
    projects_by_name = {}
    pfile = os.path.join(studio_config.BASE_DIR, "projects_data.json")
    if os.path.isfile(pfile):
        try:
            with open(pfile, "r", encoding="utf-8") as f:
                pdata = json.load(f)
            if isinstance(pdata, list):
                for p in pdata:
                    if isinstance(p, dict) and p.get("_type") != "user_config" and p.get("name"):
                        pname = p["name"]
                        projects_by_name[pname.lower()] = {
                            "name": pname,
                            "path": p.get("path") or "",
                            "source": "local",
                        }
        except Exception:
            pass

    scfg = studio_config.load_studio_config()
    if scfg.get("configured"):
        wurl = scfg.get("webapp_url")
        fid = scfg.get("gdrive_folder_id") or scfg.get("gdrive_folder_link")
        try:
            remote = studio_config.fetch_remote_studio_config(webapp_url=wurl, folder_id=fid, timeout=15)
            r_projs = (remote.get("projects") or {}) if isinstance(remote, dict) else {}
            if not is_admin:
                # In Studio mode, non-admin artists see ONLY projects assigned to them
                projects_by_name = {
                    k: v for k, v in projects_by_name.items()
                    if any(
                        rp.lower() == k and (not rinfo.get("assigned_users") or username.lower() in [str(u).lower() for u in rinfo.get("assigned_users", [])])
                        for rp, rinfo in r_projs.items() if isinstance(rinfo, dict)
                    )
                }
            for pname, pinfo in r_projs.items():
                if not isinstance(pinfo, dict):
                    continue
                assigned = [str(u).lower() for u in (pinfo.get("assigned_users") or [])]
                if not is_admin and assigned and username.lower() not in assigned:
                    continue
                existing = projects_by_name.get(pname.lower())
                projects_by_name[pname.lower()] = {
                    "name": pname,
                    "path": (existing or {}).get("path") or "",
                    "gdrive_folder_id": pinfo.get("gdrive_folder_id") or fid,
                    "source": "studio",
                }
        except Exception:
            pass

    cur_name = os.path.basename(os.path.abspath(PROJECT_DIR)).lower()
    if cur_name and cur_name not in projects_by_name:
        projects_by_name[cur_name] = {
            "name": os.path.basename(os.path.abspath(PROJECT_DIR)),
            "path": os.path.abspath(PROJECT_DIR),
            "source": "active",
        }

    out = []
    for k in sorted(projects_by_name.keys()):
        item = dict(projects_by_name[k])
        item["active"] = (item["name"].lower() == cur_name)
        out.append(item)
    return out


def load_notifications_db():
    ensure_cache_loaded()
    with CACHE_LOCK:
        return copy.deepcopy(MEM_STORE["notifications"])


def save_notifications_db(data):
    cfg = load_storage_config()
    with CACHE_LOCK:
        MEM_STORE["notifications"] = copy.deepcopy(data)
        MEM_STORE["notif_mtime"] = int(time.time() * 1000)

    if cfg["mode"] == "gdrive_link":
        enqueue_cloud_write("write_json", {"file": "notifications.json", "data": copy.deepcopy(data)})
    else:
        ensure_local_dirs()
        atomic_write_json(os.path.join(LOCAL_CONFIG_DIR, "notifications.json"), data)


def push_mention_notifications(mentioned_users, author_username, author_display, seq, shot, preview_text):
    if not mentioned_users:
        return
    users_db = load_users_db()
    valid_lookup = {u.lower(): u for u in users_db["users"].keys()}

    notifs = load_notifications_db()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    changed = False

    for raw_target in mentioned_users:
        target_key = valid_lookup.get(raw_target.strip().lower())
        if not target_key or target_key.lower() == author_username.lower():
            continue
        bucket = notifs.setdefault(target_key, [])
        bucket.insert(0, {
            "id": uuid.uuid4().hex[:12],
            "seq": seq,
            "shot": shot,
            "from_user": author_username,
            "from_display": author_display,
            "preview": (preview_text or "[Image Attachment]")[:140],
            "timestamp": now_str,
            "read": False,
        })
        notifs[target_key] = bucket[:80]
        changed = True

    if changed:
        save_notifications_db(notifs)


def save_media_base64(data_url, subfolder, prefix, old_filename=""):
    m = re.match(r"^data:image/([a-zA-Z0-9+.-]+);base64,(.*)$", data_url.strip(), re.DOTALL)
    if not m:
        raise ValueError("Invalid image data URL")
    fmt = m.group(1).lower()
    b64_body = m.group(2)

    ext_map = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp", "gif": "gif"}
    ext = ext_map.get(fmt, "png")
    mime_type = f"image/{'jpeg' if ext == 'jpg' else ext}"
    raw_bytes = base64.b64decode(b64_body)

    safe_prefix = re.sub(r"[^a-zA-Z0-9_-]", "_", prefix)
    fname = f"{safe_prefix}_{uuid.uuid4().hex[:10]}.{ext}"

    cfg = load_storage_config()
    ensure_local_dirs()

    if cfg["mode"] == "gdrive_link":
        cache_path = os.path.join(CLOUD_CACHE_DIR, subfolder, fname)
        with open(cache_path, "wb") as f:
            f.write(raw_bytes)
        enqueue_cloud_write("upload_media", {
            "subfolder": subfolder,
            "filename": fname,
            "base64_data": b64_body,
            "mime_type": mime_type,
            "old_filename": os.path.basename(old_filename) if old_filename else "",
        })
        return fname

    target_dir = os.path.join(LOCAL_CONFIG_DIR, subfolder)
    if old_filename:
        old_p = os.path.join(target_dir, os.path.basename(old_filename))
        if os.path.isfile(old_p):
            try:
                os.remove(old_p)
            except Exception:
                pass
    with open(os.path.join(target_dir, fname), "wb") as f:
        f.write(raw_bytes)
    return fname


def extract_mentions(text, extra_list=None):
    found = set()
    if text:
        for m in re.findall(r"@([a-zA-Z0-9_.-]+)", text):
            found.add(m)
    if extra_list:
        for u in extra_list:
            if u and str(u).strip():
                found.add(str(u).strip().lstrip("@"))
    return sorted(found)


def normalize_assignments(raw_assignments, legacy_assigned_to="", fallback_status="Not Started"):
    clean = []
    if isinstance(raw_assignments, list):
        for item in raw_assignments:
            if not isinstance(item, dict):
                continue
            dept = (item.get("department") or "").strip()
            artist = (item.get("artist") or "").strip()
            st = (item.get("status") or "Not Started").strip()
            if not dept or not artist:
                continue
            clean.append({
                "id": item.get("id") or uuid.uuid4().hex[:8],
                "department": dept,
                "artist": artist,
                "status": st,
            })

    if not clean and legacy_assigned_to and str(legacy_assigned_to).strip():
        for part in str(legacy_assigned_to).split(","):
            artist = part.strip()
            if artist:
                clean.append({
                    "id": uuid.uuid4().hex[:8],
                    "department": "FX",
                    "artist": artist,
                    "status": fallback_status or "Not Started",
                })
    return clean


def normalize_shot_record(raw):
    rec = dict(raw) if isinstance(raw, dict) else {}
    notes = str(rec.get("notes", "") or "")
    status = rec.get("status") or "Not Started"
    history = rec.get("note_history")
    if not isinstance(history, list):
        history = []
        if notes.strip():
            history.append({
                "id": uuid.uuid4().hex[:10],
                "author": "legacy",
                "author_display": "legacy",
                "target_user": "",
                "mentions": [],
                "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "text": notes.strip(),
                "attachment": "",
                "attachment_caption": "",
            })
    else:
        for h in history:
            h.setdefault("id", uuid.uuid4().hex[:10])
            h.setdefault("author_display", h.get("author", "artist"))
            h.setdefault("target_user", "")
            h.setdefault("mentions", [])
            h.setdefault("attachment", "")
            h.setdefault("attachment_caption", "")

    activity = rec.get("activity_log")
    if not isinstance(activity, list):
        activity = []

    assignments = normalize_assignments(rec.get("assignments"), rec.get("assigned_to", ""), status)
    unique_artists = []
    for a in assignments:
        if a["artist"] not in unique_artists:
            unique_artists.append(a["artist"])

    return {
        "status": status,
        "notes": notes,
        "note_history": history,
        "activity_log": activity,
        "thumbnail": rec.get("thumbnail", ""),
        "frame_start": rec.get("frame_start", 1001),
        "frame_end": rec.get("frame_end", 1100),
        "assigned_to": ", ".join(unique_artists),
        "assignments": assignments,
        "due_date": rec.get("due_date", ""),
        "updated_at": rec.get("updated_at", ""),
        "updated_by": rec.get("updated_by", ""),
    }


def load_merged_tracker_data():
    ensure_cache_loaded()
    with CACHE_LOCK:
        saved_data = copy.deepcopy(MEM_STORE["tracker"])
        mtime = MEM_STORE["tracker_mtime"]

    valid_map = _get_local_valid_shots_map()
    if valid_map:
        saved_data = _filter_tracker_by_valid_shots(saved_data, valid_map)

    merged = {}

    for seq, shots in saved_data.items():
        if not isinstance(shots, dict) or seq.startswith(".") or seq.lower() in IGNORED_TOP_DIRS:
            continue
        merged.setdefault(seq, {})
        for shot, rec in shots.items():
            if shot == "sequence_ref_edit" or shot.startswith("."):
                continue
            merged[seq][shot] = normalize_shot_record(rec)

    if os.path.exists(PROJECT_INFO_FILE):
        try:
            with open(PROJECT_INFO_FILE, "r", encoding="utf-8") as f:
                pinfo = json.load(f)
                for seq, shots in pinfo.get("sequences", {}).items():
                    merged.setdefault(seq, {})
                    for shot in shots:
                        if shot not in merged[seq]:
                            merged[seq][shot] = normalize_shot_record(saved_data.get(seq, {}).get(shot, {}))
        except Exception as e:
            print(f"Error reading project_info.json: {e}")

    try:
        for seq in os.listdir(PROJECT_DIR):
            if seq.startswith(".") or seq.lower() in IGNORED_TOP_DIRS:
                continue
            seq_path = os.path.join(PROJECT_DIR, seq)
            if not os.path.isdir(seq_path):
                continue
            shots_in_dir = [
                s for s in os.listdir(seq_path)
                if os.path.isdir(os.path.join(seq_path, s)) and not s.startswith(".") and s != "sequence_ref_edit"
            ]
            if not shots_in_dir and seq not in merged:
                continue
            merged.setdefault(seq, {})
            for shot in shots_in_dir:
                if shot not in merged[seq]:
                    merged[seq][shot] = normalize_shot_record(saved_data.get(seq, {}).get(shot, {}))
    except Exception as e:
        print(f"Error scanning project directory: {e}")

    return merged, mtime


def mutate_shot_atomically(seq, shot, mutator_fn):
    ensure_cache_loaded()
    cfg = load_storage_config()

    with CACHE_LOCK:
        saved = MEM_STORE["tracker"]
        if seq not in saved or shot not in saved.get(seq, {}):
            exists_local = os.path.isdir(os.path.join(PROJECT_DIR, seq, shot))
            if not exists_local and os.path.exists(PROJECT_INFO_FILE):
                try:
                    with open(PROJECT_INFO_FILE, "r", encoding="utf-8") as f:
                        exists_local = shot in json.load(f).get("sequences", {}).get(seq, [])
                except Exception:
                    pass
            if not exists_local:
                return None, 0, "Shot not found"
            saved.setdefault(seq, {})
            saved[seq][shot] = normalize_shot_record(saved[seq].get(shot, {}))
        else:
            saved[seq][shot] = normalize_shot_record(saved[seq][shot])

        rec = saved[seq][shot]
        err = mutator_fn(rec)
        if err:
            return None, 0, err

        unique_artists = []
        for a in rec.get("assignments", []):
            if a.get("artist") and a["artist"] not in unique_artists:
                unique_artists.append(a["artist"])
        rec["assigned_to"] = ", ".join(unique_artists)

        now_mt = int(time.time() * 1000)
        MEM_STORE["tracker_mtime"] = now_mt
        rec_copy = copy.deepcopy(rec)
        cloud_file = get_cloud_tracker_filename(cfg)
        saved_copy = copy.deepcopy(saved) if (cfg["mode"] != "gdrive_link" or cloud_file != "tracker.json") else None

    write_sync_access_manifest()
    if cfg["mode"] == "gdrive_link":
        if cloud_file != "tracker.json":
            enqueue_cloud_write("write_json", {"file": cloud_file, "data": saved_copy})
        else:
            enqueue_cloud_write("patch_shot", {"seq": seq, "shot": shot, "record": rec_copy})
    else:
        ensure_local_dirs()
        atomic_write_json(os.path.join(LOCAL_CONFIG_DIR, "tracker.json"), saved_copy)

    # Propagate updated shot/project assignments to _studio_config.json for Studio Launchers
    proj_name = os.path.basename(os.path.abspath(PROJECT_DIR))
    threading.Thread(
        target=_sync_users_to_remote_studio,
        args=(load_users_db(), proj_name),
        daemon=True,
    ).start()

    return rec_copy, now_mt, None


HTML_UI = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Jarvis Pipe — Master Shot Tracker</title>
    <style>
        :root {
            --bg-app: #0f1117;
            --bg-surface: #161922;
            --bg-elevated: #1e2230;
            --bg-hover: #252a3a;
            --bg-input: #0c0e14;
            --border: #2c3245;
            --border-focus: #38bdf8;
            --text-primary: #f1f5f9;
            --text-secondary: #94a3b8;
            --text-muted: #64748b;
            --accent: #38bdf8;
            --green: #22c55e;
            --amber: #f59e0b;
            --purple: #a855f7;
            --red: #ef4444;
        }

        * { box-sizing: border-box; }
        body {
            margin: 0;
            font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, sans-serif;
            background-color: var(--bg-app);
            color: var(--text-primary);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            line-height: 1.45;
        }

        button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible {
            outline: 2px solid var(--border-focus);
            outline-offset: 2px;
        }

        select option {
            background-color: #161922;
            color: #f1f5f9;
        }

        .topbar {
            background: var(--bg-surface);
            border-bottom: 1px solid var(--border);
            padding: 12px 24px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 16px;
            position: sticky;
            top: 0;
            z-index: 50;
        }
        .brand { display: flex; align-items: center; gap: 12px; }
        .brand-badge {
            background: linear-gradient(135deg, #0ea5e9, #6366f1);
            color: #fff; font-weight: 800; font-size: 12px; letter-spacing: 0.6px;
            padding: 5px 10px; border-radius: 6px;
        }
        .brand-title h1 { margin: 0; font-size: 17px; font-weight: 700; color: #fff; display:flex; align-items:center; gap:8px; }
        .brand-title span { font-size: 12px; color: var(--text-secondary); }

        .storage-pill {
            font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px;
            background: #1e293b; color: #94a3b8; border: 1px solid #334155; cursor: pointer;
        }
        .storage-pill.cloud { background: rgba(14, 165, 233, 0.16); color: #38bdf8; border-color: #0284c7; }
        .storage-pill.syncing { background: rgba(245, 158, 11, 0.18); color: #fcd34d; border-color: #d97706; }
        .storage-pill.err { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border-color: #dc2626; }

        .topbar-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; position: relative; }
        .user-pill {
            display: flex; align-items: center; gap: 8px; background: var(--bg-elevated);
            border: 1px solid var(--border); padding: 6px 12px; border-radius: 999px; font-size: 13px;
        }
        .role-tag { font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 999px; background: #1e3a5f; color: #7dd3fc; }
        .role-tag.admin { background: #4c1d95; color: #e9d5ff; }

        .notif-wrap { position: relative; }
        .notif-badge {
            position: absolute; top: -5px; right: -5px; background: var(--red); color: #fff;
            font-size: 10px; font-weight: 800; min-width: 18px; height: 18px; border-radius: 999px;
            display: none; align-items: center; justify-content: center; padding: 0 4px; border: 2px solid var(--bg-surface);
        }
        .notif-badge.show { display: flex; }
        .notif-dropdown {
            position: absolute; top: 42px; right: 0; width: 360px; max-height: 440px;
            background: var(--bg-surface); border: 1px solid var(--border); border-radius: 10px;
            box-shadow: 0 16px 40px rgba(0,0,0,0.65); display: none; flex-direction: column; z-index: 120; overflow: hidden;
        }
        .notif-dropdown.open { display: flex; }
        .notif-hdr { padding: 10px 14px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; background: #12151e; }
        .notif-list { overflow-y: auto; max-height: 360px; }
        .notif-item { padding: 10px 14px; border-bottom: 1px solid #212636; cursor: pointer; transition: background 0.12s; }
        .notif-item:hover { background: var(--bg-hover); }
        .notif-item.unread { background: rgba(56, 189, 248, 0.09); border-left: 3px solid var(--accent); }
        .notif-meta { display: flex; justify-content: space-between; font-size: 11px; color: var(--text-secondary); margin-bottom: 3px; }
        .notif-text { font-size: 12px; color: var(--text-primary); }

        .btn {
            background: var(--bg-elevated); color: var(--text-primary); border: 1px solid var(--border);
            padding: 7px 13px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer;
            transition: background 0.15s, border-color 0.15s; display: inline-flex; align-items: center; gap: 6px;
        }
        .btn:hover { background: var(--bg-hover); border-color: #475569; }
        .btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .btn-primary { background: #0284c7; border-color: #0ea5e9; color: #fff; }
        .btn-primary:hover { background: #0369a1; }
        .btn-sync { background: #0f766e; border-color: #14b8a6; color: #fff; }
        .btn-sync:hover { background: #115e59; }
        .btn-admin { background: #6d28d9; border-color: #8b5cf6; color: #fff; }
        .btn-admin:hover { background: #5b21b6; }
        .btn-danger { background: #991b1b; border-color: #dc2626; color: #fff; }
        .btn-danger:hover { background: #7f1d1d; }
        .btn-sm { padding: 4px 9px; font-size: 12px; }
        .btn-icon { padding: 5px 8px; font-size: 13px; }

        .chat-btn {
            min-width: 58px;
            justify-content: center;
            padding: 5px 10px;
            font-size: 12px;
            font-weight: 700;
            border-radius: 6px;
            border: 1px solid #334155;
            background: #1e2230;
            color: #94a3b8;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            gap: 5px;
            transition: transform 0.12s, background 0.15s, border-color 0.15s;
        }
        .chat-btn:hover { background: #2a3145; border-color: #475569; color: #fff; }
        .chat-btn.has-notes { background: #0c4a6e; border-color: #0284c7; color: #e0f2fe; }
        .chat-btn.has-notes:hover { background: #0369a1; }
        .chat-btn.unread {
            background: linear-gradient(135deg, #ea580c, #dc2626);
            border-color: #fb923c;
            color: #ffffff;
            box-shadow: 0 0 10px rgba(234, 88, 12, 0.5);
        }
        .chat-btn.unread:hover { background: linear-gradient(135deg, #c2410c, #b91c1c); transform: scale(1.04); }
        .unread-dot { width: 7px; height: 7px; border-radius: 999px; background: #fef08a; display: inline-block; }

        .container { padding: 20px 24px 40px; max-width: 1750px; width: 100%; margin: 0 auto; flex-grow: 1; }

        .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 14px; }
        .kpi-card { background: var(--bg-surface); border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px; cursor: pointer; transition: transform 0.12s, border-color 0.15s; }
        .kpi-card:hover { transform: translateY(-1px); border-color: var(--accent); }
        .kpi-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--text-secondary); font-weight: 600; }
        .kpi-val { font-size: 24px; font-weight: 800; margin-top: 4px; }
        .kpi-sub { font-size: 11px; color: var(--text-muted); margin-top: 2px; }

        .progress-wrap { background: var(--bg-surface); border: 1px solid var(--border); border-radius: 8px; padding: 10px 16px; margin-bottom: 14px; display: flex; align-items: center; gap: 14px; }
        .progress-track { flex-grow: 1; height: 8px; background: var(--bg-input); border-radius: 999px; overflow: hidden; display: flex; }
        .prog-seg { height: 100%; transition: width 0.3s; }

        .dept-stats-panel { background: var(--bg-surface); border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px; margin-bottom: 16px; }
        .dept-stats-hdr { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
        .dept-stats-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 10px; }
        .dept-card { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 7px; padding: 9px 12px; cursor: pointer; transition: border-color 0.15s, transform 0.12s; }
        .dept-card:hover { border-color: var(--accent); transform: translateY(-1px); }
        .dept-card.active-filter { border-color: var(--accent); background: rgba(56,189,248,0.1); }
        .dept-card-top { display: flex; justify-content: space-between; align-items: center; font-size: 12px; margin-bottom: 5px; }
        .dept-name { font-weight: 700; color: #f1f5f9; }
        .dept-pct { font-weight: 700; color: #4ade80; font-family: Consolas, monospace; font-size: 12px; }
        .dept-mini-track { height: 6px; background: var(--bg-input); border-radius: 999px; overflow: hidden; display: flex; margin-bottom: 5px; }
        .dept-counts { font-size: 10px; color: var(--text-secondary); display: flex; justify-content: space-between; }

        .toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; background: var(--bg-surface); padding: 12px 16px; border-radius: 8px; border: 1px solid var(--border); margin-bottom: 16px; }
        .filter-group { display: flex; align-items: center; gap: 6px; }
        .filter-group label { font-size: 12px; color: var(--text-secondary); font-weight: 600; white-space: nowrap; }
        .ctrl { background: var(--bg-input); color: var(--text-primary); border: 1px solid var(--border); padding: 7px 10px; border-radius: 6px; font-size: 13px; font-family: inherit; }
        .ctrl:focus { border-color: var(--border-focus); }
        .search-ctrl { min-width: 210px; flex-grow: 1; }

        .table-wrap { background: var(--bg-surface); border: 1px solid var(--border); border-radius: 10px; overflow-x: auto; }
        table { width: 100%; border-collapse: collapse; min-width: 960px; }
        th { background: #12151e; color: var(--text-secondary); font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; font-weight: 700; padding: 12px 12px; text-align: left; border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 10; white-space: nowrap; }
        td { padding: 9px 12px; border-bottom: 1px solid #212636; font-size: 13px; vertical-align: middle; }
        tr.shot-row:hover { background: var(--bg-hover); }

        .seq-header { background: #131722; cursor: pointer; user-select: none; }
        .seq-header:hover { background: #1a2030; }
        .seq-header td { padding: 10px 14px; border-bottom: 1px solid var(--border); }
        .expander { display: inline-block; width: 20px; color: var(--accent); font-size: 11px; }

        .shot-name { font-weight: 700; color: #7dd3fc; white-space: nowrap; }
        .shot-link {
            cursor: pointer; display: inline-flex; align-items: center; gap: 4px;
            padding: 3px 6px; border-radius: 5px; transition: background 0.12s, color 0.12s;
        }
        .shot-link:hover { background: rgba(56,189,248,0.16); color: #ffffff; text-decoration: underline; }

        .thumb-box { width: 74px; height: 42px; border-radius: 6px; background: var(--bg-input); border: 1px solid var(--border); overflow: hidden; position: relative; cursor: pointer; display: flex; align-items: center; justify-content: center; }
        .thumb-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
        .thumb-placeholder { font-size: 11px; color: var(--text-muted); text-align: center; }
        .thumb-overlay { position: absolute; inset: 0; background: rgba(0,0,0,0.62); color: #fff; font-size: 11px; font-weight: 700; display: flex; align-items: center; justify-content: center; opacity: 0; transition: opacity 0.15s; }
        .thumb-box:hover .thumb-overlay { opacity: 1; }

        .assign-cell { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
        .dept-chip { display: inline-flex; align-items: center; gap: 5px; background: var(--bg-input); border: 1px solid var(--border); border-radius: 5px; padding: 3px 7px; font-size: 11px; cursor: pointer; transition: border-color 0.12s; }
        .dept-chip:hover { border-color: var(--accent); }
        .dept-chip.mine { border-color: #0284c7; background: rgba(14,165,233,0.12); }
        .dept-chip-tag { font-weight: 700; color: #7dd3fc; }

        .status-dot { width: 7px; height: 7px; border-radius: 999px; display: inline-block; flex-shrink: 0; }
        .dot-ns { background: #64748b; }
        .dot-wip { background: #f59e0b; }
        .dot-rev { background: #a855f7; }
        .dot-hold { background: #f43f5e; }
        .dot-await { background: #38bdf8; }
        .dot-app { background: #22c55e; }
        .dot-omit { background: #ef4444; }

        select.status-drop { width: 100%; min-width: 155px; background: var(--bg-input); border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px; font-size: 12px; font-weight: 700; cursor: pointer; }
        .st-not-started { color: #94a3b8; border-color: #334155; }
        .st-wip { color: #fbbf24; border-color: #78350f; background: rgba(245,158,11,0.08) !important; }
        .st-review { color: #c084fc; border-color: #581c87; background: rgba(168,85,247,0.08) !important; }
        .st-hold { color: #fb7185; border-color: #881337; background: rgba(244,63,94,0.1) !important; }
        .st-awaiting { color: #38bdf8; border-color: #075985; background: rgba(56,189,248,0.1) !important; }
        .st-approved { color: #4ade80; border-color: #14532d; background: rgba(34,197,94,0.08) !important; }
        .st-omit { color: #f87171; border-color: #7f1d1d; background: rgba(239,68,68,0.08) !important; }

        .fr-box { display: flex; align-items: center; gap: 4px; white-space: nowrap; }
        .fr-input { width: 64px; background: var(--bg-input); color: var(--text-primary); border: 1px solid var(--border); border-radius: 5px; padding: 5px 6px; font-size: 12px; font-family: Consolas, monospace; text-align: center; }
        .fr-count { font-size: 11px; color: var(--text-secondary); background: var(--bg-elevated); padding: 2px 6px; border-radius: 4px; font-family: Consolas, monospace; }

        .due-wrap { display: flex; flex-direction: column; gap: 3px; }
        .due-input { background: var(--bg-input); color: var(--text-primary); border: 1px solid var(--border); border-radius: 5px; padding: 5px 7px; font-size: 12px; color-scheme: dark; }
        .due-badge { font-size: 10px; font-weight: 700; padding: 1px 6px; border-radius: 4px; width: fit-content; }
        .due-overdue { background: rgba(239,68,68,0.2); color: #fca5a5; }
        .due-soon { background: rgba(245,158,11,0.2); color: #fcd34d; }
        .due-ok { background: rgba(34,197,94,0.15); color: #86efac; }

        .readonly-text { color: var(--text-secondary); font-size: 12px; }
        .locked-pill { font-size: 11px; color: var(--text-muted); background: var(--bg-input); border: 1px solid #262b3b; padding: 3px 7px; border-radius: 4px; }

        .modal-backdrop { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.78); display: none; align-items: center; justify-content: center; z-index: 200; padding: 18px; }
        .modal-backdrop.open { display: flex; }
        .modal { background: var(--bg-surface); border: 1px solid var(--border); border-radius: 12px; width: 100%; max-width: 680px; max-height: 90vh; display: flex; flex-direction: column; box-shadow: 0 20px 55px rgba(0,0,0,0.68); }
        .modal.wide { max-width: 980px; }
        .modal.inspector { max-width: 1220px; height: 88vh; }
        .modal-header { padding: 14px 18px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-shrink: 0; }
        .modal-header h3 { margin: 0; font-size: 16px; color: #fff; }
        .modal-body { padding: 16px 18px; overflow-y: auto; flex-grow: 1; }
        .modal-footer { padding: 12px 18px; border-top: 1px solid var(--border); display: flex; justify-content: flex-end; gap: 10px; flex-shrink: 0; }

        .inspector-body { display: grid; grid-template-columns: 1.25fr 420px; flex-grow: 1; min-height: 0; overflow: hidden; }
        @media (max-width: 960px) { .inspector-body { grid-template-columns: 1fr; overflow-y: auto; } }
        .inspector-main { padding: 16px 20px; overflow-y: auto; border-right: 1px solid var(--border); display: flex; flex-direction: column; gap: 16px; }
        .inspector-sidebar { padding: 14px 16px; display: flex; flex-direction: column; background: #12151e; min-height: 0; overflow: hidden; }
        .insp-section { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 9px; padding: 14px; }
        .insp-section-hdr { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
        .insp-section-title { font-size: 12px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.6px; color: var(--accent); }
        .insp-meta-grid { display: grid; grid-template-columns: 148px 1fr; gap: 14px; align-items: start; }
        .insp-thumb-large { width: 148px; height: 86px; border-radius: 8px; background: var(--bg-input); border: 1px solid var(--border); overflow: hidden; position: relative; cursor: pointer; display: flex; align-items: center; justify-content: center; }
        .insp-thumb-large img { width: 100%; height: 100%; object-fit: cover; display: block; }
        .insp-thumb-large:hover .thumb-overlay { opacity: 1; }

        .insp-fields { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
        .insp-field.full { grid-column: 1 / -1; }
        .insp-field label { display: block; font-size: 11px; color: var(--text-secondary); font-weight: 600; margin-bottom: 4px; text-transform: uppercase; }

        .activity-list { display: flex; flex-direction: column; gap: 8px; max-height: 260px; overflow-y: auto; padding-right: 4px; }
        .act-item { background: var(--bg-input); border: 1px solid #222738; border-radius: 7px; padding: 8px 11px; font-size: 12px; }
        .act-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 3px; }
        .act-badge { font-size: 10px; font-weight: 800; padding: 1px 6px; border-radius: 4px; text-transform: uppercase; letter-spacing: 0.4px; }
        .act-assign { background: rgba(56,189,248,0.18); color: #7dd3fc; }
        .act-status { background: rgba(168,85,247,0.2); color: #d8b4fe; }
        .act-frames { background: rgba(245,158,11,0.18); color: #fcd34d; }
        .act-due { background: rgba(239,68,68,0.18); color: #fca5a5; }
        .act-thumb { background: rgba(34,197,94,0.18); color: #86efac; }
        .act-actor { font-weight: 700; color: #e2e8f0; }
        .act-time { color: var(--text-muted); font-size: 11px; }
        .act-summary { color: #cbd5e1; }

        .assign-row { display: grid; grid-template-columns: 130px 1fr 150px auto; gap: 7px; align-items: center; background: var(--bg-input); border: 1px solid var(--border); border-radius: 7px; padding: 7px 9px; margin-bottom: 7px; }

        .storage-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 14px; }
        @media (max-width: 600px) { .storage-grid { grid-template-columns: 1fr; } }
        .storage-card { background: var(--bg-elevated); border: 2px solid var(--border); border-radius: 10px; padding: 14px; cursor: pointer; transition: border-color 0.15s, background 0.15s; }
        .storage-card:hover { border-color: #475569; }
        .storage-card.selected { border-color: var(--accent); background: rgba(56,189,248,0.08); }
        .storage-card h4 { margin: 0 0 5px 0; font-size: 14px; color: #fff; }
        .storage-card p { margin: 0; font-size: 12px; color: var(--text-secondary); }

        .chat-feed { display: flex; flex-direction: column; gap: 10px; flex-grow: 1; min-height: 180px; overflow-y: auto; padding: 10px; background: var(--bg-input); border: 1px solid var(--border); border-radius: 8px; margin-bottom: 10px; }
        .chat-msg { max-width: 88%; background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 10px; padding: 9px 11px; align-self: flex-start; }
        .chat-msg.mine { align-self: flex-end; background: #172840; border-color: #1e4b7a; }
        .chat-msg-hdr { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 11px; margin-bottom: 4px; }
        .chat-author { font-weight: 700; color: var(--accent); }
        .chat-target { background: rgba(168,85,247,0.2); color: #e9d5ff; padding: 1px 5px; border-radius: 4px; font-weight: 700; margin-left: 4px; }
        .chat-time { color: var(--text-muted); font-size: 10px; }
        .chat-body { font-size: 12.5px; color: var(--text-primary); white-space: pre-wrap; word-break: break-word; }
        .mention-chip { background: rgba(56, 189, 248, 0.18); color: #7dd3fc; padding: 1px 5px; border-radius: 4px; font-weight: 700; }
        .chat-att-wrap { margin-top: 7px; }
        .chat-att-img { max-width: 100%; max-height: 200px; border-radius: 6px; border: 1px solid var(--border); cursor: zoom-in; display: block; }
        .chat-att-cap { font-size: 11px; color: var(--text-secondary); margin-top: 4px; font-style: italic; }

        .composer-box { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 8px; padding: 9px 10px; position: relative; flex-shrink: 0; }
        .composer-top { display: flex; align-items: center; gap: 6px; margin-bottom: 7px; flex-wrap: wrap; }
        .composer-textarea { width: 100%; min-height: 58px; resize: vertical; background: var(--bg-input); color: var(--text-primary); border: 1px solid var(--border); border-radius: 6px; padding: 7px 9px; font-size: 12.5px; font-family: inherit; }
        .mention-popup { position: absolute; bottom: 112px; left: 10px; width: 230px; max-height: 170px; overflow-y: auto; background: var(--bg-surface); border: 1px solid var(--accent); border-radius: 8px; box-shadow: 0 10px 28px rgba(0,0,0,0.65); display: none; z-index: 250; }
        .mention-popup.open { display: block; }
        .mention-opt { padding: 7px 10px; font-size: 12px; cursor: pointer; border-bottom: 1px solid #212636; display: flex; justify-content: space-between; }
        .mention-opt:hover { background: var(--bg-hover); color: #fff; }
        .pending-att-bar { display: none; align-items: center; gap: 8px; margin-top: 7px; padding: 7px; background: var(--bg-input); border: 1px dashed var(--accent); border-radius: 6px; }
        .pending-att-bar.show { display: flex; }
        .pending-att-thumb { width: 64px; height: 42px; object-fit: cover; border-radius: 4px; border: 1px solid var(--border); }

        .annot-toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 8px 10px; background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 8px; margin-bottom: 10px; }
        .annot-tool-btn.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
        .color-dot { width: 22px; height: 22px; border-radius: 999px; border: 2px solid transparent; cursor: pointer; }
        .color-dot.active { border-color: #fff; transform: scale(1.15); }
        .canvas-stage { background: #08090d; border: 1px solid var(--border); border-radius: 8px; display: flex; align-items: center; justify-content: center; overflow: auto; max-height: 60vh; padding: 8px; }
        #annot-canvas { max-width: 100%; max-height: 56vh; cursor: crosshair; display: block; }

        .admin-layout { display: grid; grid-template-columns: 1.15fr 1fr; gap: 18px; }
        @media (max-width: 780px) { .admin-layout { grid-template-columns: 1fr; } }
        .user-card { background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 8px; padding: 12px; margin-bottom: 10px; }
        .user-card-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
        .perm-chips { display: flex; flex-wrap: wrap; gap: 5px; }
        .perm-chip { font-size: 11px; padding: 2px 7px; border-radius: 4px; background: #1e293b; color: #93c5fd; border: 1px solid #334155; }
        .perm-chip.sync-on { background: rgba(20,184,166,0.18); color: #5eead4; border-color: #0f766e; }
        .perm-chip.off { background: #141720; color: #475569; border-color: #1e2230; text-decoration: line-through; }

        .form-row { margin-bottom: 12px; }
        .form-row label { display: block; font-size: 12px; color: var(--text-secondary); margin-bottom: 4px; font-weight: 600; }
        .form-row input, .form-row select, .form-row textarea { width: 100%; }
        .chk-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
        .chk-item { display: flex; align-items: center; gap: 8px; background: var(--bg-input); border: 1px solid var(--border); padding: 8px 10px; border-radius: 6px; font-size: 12px; cursor: pointer; }
        .chk-item input { width: auto; accent-color: var(--accent); }

        #lightbox-img { max-width: 92vw; max-height: 86vh; border-radius: 8px; border: 1px solid var(--border); }

        #toast {
            position: fixed; bottom: 22px; right: 22px; background: #16a34a; color: #fff;
            padding: 10px 18px; border-radius: 8px; font-weight: 700; font-size: 13px;
            opacity: 0; transform: translateY(10px); transition: opacity 0.25s, transform 0.25s;
            pointer-events: none; z-index: 999; box-shadow: 0 8px 24px rgba(0,0,0,0.45);
        }
        #toast.show { opacity: 1; transform: translateY(0); }
        #toast.err { background: #dc2626; }
    </style>
</head>
<body>

    <header class="topbar">
        <div class="brand">
            <span class="brand-badge">JARVIS PIPE</span>
            <div class="brand-title">
                <h1>
                    Master Shot Tracker
                </h1>
                <span id="project-subtitle">Loading project...</span>
            </div>
        </div>
        <div class="topbar-right">
            <div class="notif-wrap">
                <button class="btn btn-icon" id="btn-notif" onclick="toggleNotifDropdown()" title="Mentions & Notifications">🔔</button>
                <span class="notif-badge" id="notif-badge">0</span>
                <div class="notif-dropdown" id="notif-dropdown">
                    <div class="notif-hdr">
                        <strong style="font-size:13px;">🔔 Mentions &amp; Alerts</strong>
                        <button class="btn btn-sm" onclick="markAllNotifsRead()">Mark all read</button>
                    </div>
                    <div class="notif-list" id="notif-list">
                        <div style="padding:16px; color:var(--text-secondary); font-size:12px;">No notifications yet.</div>
                    </div>
                </div>
            </div>

            <div class="user-pill">
                <span id="active-user-name">Not Logged In</span>
                <span class="role-tag" id="active-user-role">Guest</span>
            </div>
            <button class="btn btn-sync" id="btn-sync-assigned" style="display:none;" onclick="applySyncFilter(false)" title="Update sync filter to sync ONLY your assigned shots & approved folders">🔄 Sync Assigned</button>
            <button class="btn" id="btn-switch-user" onclick="openLoginModal(false)">👤 Switch User</button>
            <button class="btn" id="btn-refresh" onclick="loadAllData(true, true)" title="Sync latest from Google Drive">⟳ Refresh</button>
        </div>
    </header>

    <main class="container">
        <section class="kpi-grid" aria-label="Project Summary">
            <div class="kpi-card" onclick="quickFilterStatus('All')">
                <div class="kpi-label">Visible Shots</div>
                <div class="kpi-val" id="kpi-total" style="color:#f8fafc;">0</div>
                <div class="kpi-sub">Click to show all</div>
            </div>
            <div class="kpi-card" onclick="quickFilterStatus('Not Started')">
                <div class="kpi-label">Not Started</div>
                <div class="kpi-val" id="kpi-ns" style="color:#94a3b8;">0</div>
                <div class="kpi-sub">Queued</div>
            </div>
            <div class="kpi-card" onclick="quickFilterStatus('WIP')">
                <div class="kpi-label">In Progress (WIP)</div>
                <div class="kpi-val" id="kpi-wip" style="color:#fbbf24;">0</div>
                <div class="kpi-sub">Active artist work</div>
            </div>
            <div class="kpi-card" onclick="quickFilterStatus('Pending Review')">
                <div class="kpi-label">Pending Review</div>
                <div class="kpi-val" id="kpi-rev" style="color:#c084fc;">0</div>
                <div class="kpi-sub">Awaiting supe review</div>
            </div>
            <div class="kpi-card" onclick="quickFilterStatus('Approved')">
                <div class="kpi-label">Approved</div>
                <div class="kpi-val" id="kpi-app" style="color:#4ade80;">0</div>
                <div class="kpi-sub" id="kpi-pct">0% complete</div>
            </div>
            <div class="kpi-card" onclick="quickFilterStatus('All')">
                <div class="kpi-label">Overdue</div>
                <div class="kpi-val" id="kpi-overdue" style="color:#f87171;">0</div>
                <div class="kpi-sub">Past due date</div>
            </div>
        </section>

        <section class="progress-wrap" aria-label="Completion Progress">
            <span style="font-size:12px; font-weight:700; color:var(--text-secondary); white-space:nowrap;">PROJECT PROGRESS</span>
            <div class="progress-track">
                <div class="prog-seg" id="prog-approved" style="background:#22c55e; width:0%;"></div>
                <div class="prog-seg" id="prog-review" style="background:#a855f7; width:0%;"></div>
                <div class="prog-seg" id="prog-wip" style="background:#f59e0b; width:0%;"></div>
            </div>
            <span id="prog-label" style="font-size:12px; font-weight:700; color:#4ade80; min-width:54px; text-align:right;">0%</span>
        </section>

        <section class="dept-stats-panel" id="dept-stats-panel" aria-label="Department Progress Statistics">
            <div class="dept-stats-hdr">
                <span style="font-size:12px; font-weight:700; color:var(--accent); letter-spacing:0.5px;">📊 DEPARTMENT PROGRESS &amp; STATISTICS</span>
                <span style="font-size:11px; color:var(--text-secondary);">Click a department card to filter shots</span>
            </div>
            <div class="dept-stats-grid" id="dept-stats-grid"></div>
        </section>

        <section class="toolbar" aria-label="Shot Filters">
            <div class="filter-group">
                <label for="seq-filter">Seq:</label>
                <select id="seq-filter" class="ctrl" onchange="applyFilters()">
                    <option value="All">All Sequences</option>
                </select>
            </div>
            <div class="filter-group">
                <label for="dept-filter">Dept:</label>
                <select id="dept-filter" class="ctrl" onchange="applyFilters(); renderDeptStats();">
                    <option value="All">All Departments</option>
                </select>
            </div>
            <div class="filter-group" id="artist-filter-group">
                <label for="user-filter">Artist:</label>
                <select id="user-filter" class="ctrl" onchange="applyFilters()">
                    <option value="All">All Artists</option>
                    <option value="__UNASSIGNED__">Unassigned</option>
                </select>
            </div>
            <div class="filter-group">
                <label for="status-filter">Status:</label>
                <select id="status-filter" class="ctrl" onchange="applyFilters()">
                    <option value="All">All Statuses</option>
                    <option value="Not Started">Not Started</option>
                    <option value="WIP">WIP</option>
                    <option value="Pending Review">Pending Review</option>
                    <option value="Hold">Hold</option>
                    <option value="Awaiting Upstream">Awaiting Upstream</option>
                    <option value="Approved">Approved</option>
                    <option value="Omit">Omit</option>
                </select>
            </div>
            <input type="text" id="search-input" class="ctrl search-ctrl" placeholder="🔍 Search shot, dept, artist, or note..." oninput="applyFilters()" aria-label="Search shots">
            <button class="btn btn-sm" onclick="expandAll()">Expand All</button>
            <button class="btn btn-sm" onclick="collapseAll()">Collapse All</button>
        </section>

        <div class="table-wrap">
            <table id="tracker-table">
                <thead>
                    <tr>
                        <th style="width:94px;">Thumb</th>
                        <th style="width:150px;">Shot</th>
                        <th style="width:170px;">Shot Status</th>
                        <th>Department Assignments</th>
                        <th style="width:205px;">Frame Range</th>
                        <th style="width:155px;">Due Date</th>
                        <th style="width:96px; text-align:center;">Chat</th>
                    </tr>
                </thead>
                <tbody id="tracker-tbody">
                    <tr><td colspan="7" style="text-align:center; padding:30px; color:var(--text-secondary);">Waiting for storage &amp; login...</td></tr>
                </tbody>
            </table>
        </div>
    </main>

    <!-- Unified Shot Inspector Popup -->
    <div class="modal-backdrop" id="shot-detail-modal" role="dialog" aria-modal="true" style="z-index:210;">
        <div class="modal inspector">
            <div class="modal-header">
                <div style="display:flex; align-items:center; gap:12px;">
                    <span class="brand-badge" id="insp-seq-badge">SEQ</span>
                    <div>
                        <h3 id="insp-shot-title">Shot Inspector</h3>
                        <div id="insp-shot-meta" style="font-size:11px; color:var(--text-secondary);"></div>
                    </div>
                </div>
                <button class="btn btn-sm" onclick="closeModal('shot-detail-modal')">✕ Close</button>
            </div>

            <div class="inspector-body">
                <div class="inspector-main">
                    <div class="insp-section">
                        <div class="insp-section-hdr">
                            <span class="insp-section-title">🎬 Shot Overview &amp; Data</span>
                            <span id="insp-updated-label" style="font-size:11px; color:var(--text-muted);"></span>
                        </div>
                        <div class="insp-meta-grid">
                            <div class="insp-thumb-large" id="insp-thumb-box" onclick="openThumbFromInspector()" title="Click to view or update thumbnail">
                                <span class="thumb-placeholder">📷 Add Thumb</span>
                                <div class="thumb-overlay">🖼️ Edit</div>
                            </div>
                            <div class="insp-fields" id="insp-fields-grid"></div>
                        </div>
                    </div>

                    <div class="insp-section">
                        <div class="insp-section-hdr">
                            <span class="insp-section-title">👥 Department Assignments</span>
                            <div style="display:flex; gap:6px;">
                                <button class="btn btn-sm" id="insp-btn-add-assign" onclick="addInspectorAssignRow()">+ Add Dept / Artist</button>
                                <button class="btn btn-primary btn-sm" id="insp-btn-save-assign" onclick="saveInspectorAssignments()">💾 Save Assignments</button>
                            </div>
                        </div>
                        <div id="insp-assign-list"></div>
                    </div>

                    <div class="insp-section">
                        <div class="insp-section-hdr">
                            <span class="insp-section-title">📜 Task &amp; Activity History</span>
                            <span id="insp-act-count" style="font-size:11px; color:var(--text-secondary);">0 events</span>
                        </div>
                        <div class="activity-list" id="insp-activity-list"></div>
                    </div>
                </div>

                <div class="inspector-sidebar">
                    <div class="insp-section-hdr" style="margin-bottom:8px;">
                        <span class="insp-section-title">💬 Notes &amp; Chat</span>
                        <span id="insp-notes-count" style="font-size:11px; color:var(--text-secondary);">0 notes</span>
                    </div>

                    <div id="insp-chat-locked" style="display:none; margin:auto; text-align:center; color:var(--text-muted); font-size:13px;">
                        🔒 Note history access is restricted by Admin.
                    </div>

                    <div class="chat-feed" id="chat-feed"></div>

                    <div class="composer-box" id="chat-composer-box">
                        <div class="mention-popup" id="mention-popup"></div>

                        <div class="composer-top">
                            <span style="font-size:11px; color:var(--text-secondary); font-weight:600;">For:</span>
                            <select id="chat-target-user" class="ctrl" style="padding:3px 6px; font-size:11px; max-width:140px;">
                                <option value="">Everyone</option>
                            </select>
                            <button class="btn btn-sm" style="padding:3px 7px; font-size:11px;" onclick="insertAtSymbol()" title="Tag a user to notify them">@ Mention</button>
                            <input type="file" id="chat-file-input" accept="image/*" style="display:none;" onchange="handleChatFileChosen(event)">
                            <button class="btn btn-sm" style="padding:3px 7px; font-size:11px;" onclick="document.getElementById('chat-file-input').click()">📎 Image</button>
                        </div>

                        <textarea id="chat-input" class="composer-textarea" placeholder="Reply or @mention... (Ctrl+V to paste screenshot, Ctrl+Enter to send)"></textarea>

                        <div class="pending-att-bar" id="pending-att-bar">
                            <img id="pending-att-thumb" class="pending-att-thumb" src="" alt="Attachment">
                            <input type="text" id="pending-att-caption" class="ctrl" style="flex:1; padding:4px 7px; font-size:11px;" placeholder="Caption...">
                            <button class="btn btn-primary btn-sm" style="padding:3px 7px; font-size:11px;" onclick="openAnnotatorModal()">✏️ Annotate</button>
                            <button class="btn btn-danger btn-sm" style="padding:3px 7px; font-size:11px;" onclick="clearPendingAttachment()">✕</button>
                        </div>

                        <div style="display:flex; justify-content:flex-end; margin-top:7px;">
                            <button class="btn btn-primary btn-sm" onclick="sendChatMessage()">➤ Send Comment</button>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Storage Setup Modal -->
    <div class="modal-backdrop" id="storage-modal" role="dialog" aria-modal="true" style="z-index:240;">
        <div class="modal" style="max-width:620px;">
            <div class="modal-header">
                <h3>☁️ Shot Tracker Storage Setup</h3>
                <button class="btn btn-sm" id="btn-close-storage" onclick="closeModal('storage-modal')">✕</button>
            </div>
            <div class="modal-body">
                <p style="margin-top:0; font-size:13px; color:var(--text-secondary);">
                    Choose where to save Shot Tracker data (<code>.projectconfig/</code>).
                    Use <strong>Google Drive Cloud Sync</strong> so everyone in the studio connects simultaneously with a single Project Sync Key.
                </p>

                <div class="storage-grid">
                    <div class="storage-card" id="card-gdrive_link" onclick="selectStorageMode('gdrive_link')">
                        <h4>☁️ Google Drive Cloud Sync</h4>
                        <p>Paste the single <code>JPIPE-...</code> key shared by your Admin to connect directly to the studio database.</p>
                    </div>
                    <div class="storage-card" id="card-local" onclick="selectStorageMode('local')">
                        <h4>💾 Local Project Drive</h4>
                        <p>Save data locally inside this project's <code>.projectconfig/</code> folder (solo work or Syncthing).</p>
                    </div>
                </div>

                <div id="gdrive-link-section" style="display:none; background:var(--bg-elevated); border:1px solid var(--border); border-radius:8px; padding:12px;">
                    <div class="form-row" style="margin-bottom:8px;">
                        <label for="storage-key-input">🔑 Project Sync Key (Paste the single key shared by your Admin)</label>
                        <input type="text" id="storage-key-input" class="ctrl" style="font-family:Consolas,monospace;"
                               placeholder="JPIPE-eyJ1Ijoi...">
                    </div>

                    <div style="margin-bottom:6px;">
                        <button type="button" class="btn btn-sm" id="btn-toggle-manual-gdrive" onclick="toggleManualGdriveSetup()" style="font-size:11px;">
                            ▸ Admin First-Time Setup (Enter Web App &amp; Drive Folder links manually)
                        </button>
                    </div>

                    <div id="gdrive-manual-fields" style="display:none; border-top:1px solid var(--border); padding-top:10px; margin-top:8px;">
                        <div class="form-row">
                            <label for="storage-webapp-input">Google Drive Cloud Sync Link (Apps Script Web App URL) *</label>
                            <input type="text" id="storage-webapp-input" class="ctrl" style="font-family:Consolas,monospace;"
                                   placeholder="https://script.google.com/macros/s/.../exec">
                        </div>
                        <div class="form-row" style="margin-bottom:4px;">
                            <label for="storage-folder-input">Google Drive Shared Folder Link <span style="color:var(--text-muted); font-weight:normal;">(optional — overrides default folder in script)</span></label>
                            <input type="text" id="storage-folder-input" class="ctrl" style="font-family:Consolas,monospace;"
                                   placeholder="https://drive.google.com/drive/folders/...">
                        </div>
                    </div>

                    <div style="font-size:11px; color:var(--text-secondary); margin-top:4px;">
                        Artists only need the single <code>JPIPE-...</code> key from the Admin Panel to connect directly.
                    </div>
                </div>

                <div id="storage-error" style="color:#f87171; font-size:12px; display:none; margin-top:10px; white-space:pre-wrap;"></div>
            </div>
            <div class="modal-footer">
                <button class="btn btn-primary" id="btn-save-storage" onclick="saveStorageSetup()">✔ Connect &amp; Continue</button>
            </div>
        </div>
    </div>

    <!-- Private Login Modal -->
    <div class="modal-backdrop" id="login-modal" role="dialog" aria-modal="true" style="z-index:220;">
        <div class="modal" style="max-width:420px;">
            <div class="modal-header">
                <h3>🔐 Sign In / Switch User</h3>
                <button class="btn btn-sm" id="btn-close-login" onclick="closeModal('login-modal')">✕</button>
            </div>
            <div class="modal-body">
                <div style="font-size:12px; color:var(--text-secondary); margin-bottom:12px;" id="login-storage-note"></div>
                <div class="form-row">
                    <label for="login-username-input">Username</label>
                    <input type="text" id="login-username-input" class="ctrl" autocomplete="username"
                           placeholder="Enter your username" onkeydown="if(event.key==='Enter') document.getElementById('login-pin-input').focus()">
                </div>
                <div class="form-row">
                    <label for="login-pin-input">PIN / Password <span style="color:var(--text-muted); font-weight:normal;">(leave blank if no PIN set)</span></label>
                    <input type="password" id="login-pin-input" class="ctrl" autocomplete="current-password"
                           placeholder="Enter PIN (default initial admin: 1234)" onkeydown="if(event.key==='Enter') submitLogin()">
                </div>
                <div id="login-error" style="color:#f87171; font-size:12px; display:none; margin-top:6px;"></div>
            </div>
            <div class="modal-footer" style="justify-content:space-between;">
                <button class="btn btn-sm" onclick="openStorageModal(false)">⚙️ Change Storage</button>
                <button class="btn btn-primary" id="btn-login-submit" onclick="submitLogin()">Login</button>
            </div>
        </div>
    </div>

    <!-- Shot Thumbnail Modal -->
    <div class="modal-backdrop" id="thumb-modal" role="dialog" aria-modal="true" style="z-index:235;">
        <div class="modal" style="max-width:520px;">
            <div class="modal-header">
                <h3 id="thumb-modal-title">🖼️ Shot Thumbnail</h3>
                <button class="btn btn-sm" onclick="closeModal('thumb-modal')">✕</button>
            </div>
            <div class="modal-body" style="text-align:center;">
                <div id="thumb-preview-wrap" style="background:var(--bg-input); border:1px solid var(--border); border-radius:8px; min-height:220px; display:flex; align-items:center; justify-content:center; overflow:hidden; margin-bottom:14px;">
                    <span style="color:var(--text-muted); font-size:13px;">No thumbnail set. Upload an image or press Ctrl+V to paste a screenshot.</span>
                </div>
                <div id="thumb-actions" style="display:flex; justify-content:center; gap:10px; flex-wrap:wrap;">
                    <input type="file" id="thumb-file-input" accept="image/*" style="display:none;" onchange="handleThumbFileChosen(event)">
                    <button class="btn btn-primary" onclick="document.getElementById('thumb-file-input').click()">📁 Upload Image</button>
                    <span style="font-size:12px; color:var(--text-secondary); align-self:center;">or press <strong>Ctrl+V</strong> to paste screenshot</span>
                </div>
            </div>
            <div class="modal-footer">
                <button class="btn" onclick="closeModal('thumb-modal')">Close</button>
            </div>
        </div>
    </div>

    <!-- Image Annotation Modal -->
    <div class="modal-backdrop" id="annot-modal" role="dialog" aria-modal="true" style="z-index:260;">
        <div class="modal wide">
            <div class="modal-header">
                <h3>✏️ Annotate Image / Screenshot</h3>
                <button class="btn btn-sm" onclick="closeModal('annot-modal')">✕</button>
            </div>
            <div class="modal-body">
                <div class="annot-toolbar">
                    <button class="btn btn-sm annot-tool-btn active" id="tool-pen" onclick="setAnnotTool('pen')">🖊️ Draw</button>
                    <button class="btn btn-sm annot-tool-btn" id="tool-arrow" onclick="setAnnotTool('arrow')">↗️ Arrow</button>
                    <button class="btn btn-sm annot-tool-btn" id="tool-text" onclick="setAnnotTool('text')">🔤 Text</button>

                    <span style="width:1px; height:22px; background:var(--border); margin:0 4px;"></span>

                    <div class="color-dot active" style="background:#ef4444;" onclick="setAnnotColor('#ef4444', this)" title="Red"></div>
                    <div class="color-dot" style="background:#facc15;" onclick="setAnnotColor('#facc15', this)" title="Yellow"></div>
                    <div class="color-dot" style="background:#22c55e;" onclick="setAnnotColor('#22c55e', this)" title="Green"></div>
                    <div class="color-dot" style="background:#38bdf8;" onclick="setAnnotColor('#38bdf8', this)" title="Cyan"></div>
                    <div class="color-dot" style="background:#ffffff;" onclick="setAnnotColor('#ffffff', this)" title="White"></div>

                    <span style="width:1px; height:22px; background:var(--border); margin:0 4px;"></span>

                    <label style="font-size:12px; color:var(--text-secondary);">Size:</label>
                    <input type="range" id="annot-size" min="2" max="14" value="4" style="width:80px;">

                    <input type="text" id="annot-text-input" class="ctrl" style="width:210px; padding:4px 8px; font-size:12px; display:none;" placeholder="Type text, then click image...">

                    <div style="flex-grow:1;"></div>
                    <button class="btn btn-sm" onclick="undoAnnotation()">↩ Undo</button>
                    <button class="btn btn-sm" onclick="resetAnnotationCanvas()">🗑 Clear</button>
                </div>

                <div class="canvas-stage">
                    <canvas id="annot-canvas"></canvas>
                </div>
            </div>
            <div class="modal-footer">
                <button class="btn" onclick="closeModal('annot-modal')">Cancel</button>
                <button class="btn btn-primary" onclick="applyAnnotation()">✔ Apply Annotation</button>
            </div>
        </div>
    </div>

    <div class="modal-backdrop" id="lightbox-modal" onclick="closeModal('lightbox-modal')" style="z-index:300;">
        <img id="lightbox-img" src="" alt="Preview" onclick="event.stopPropagation()">
    </div>

    <!-- Admin Panel Modal -->
    <div class="modal-backdrop" id="admin-modal" role="dialog" aria-modal="true" style="z-index:225;">
        <div class="modal wide">
            <div class="modal-header">
                <h3>🛡️ Admin Control — Project Key, Sync Access, Users &amp; Permissions</h3>
                <button class="btn btn-sm" onclick="closeModal('admin-modal')">✕</button>
            </div>
            <div class="modal-body">
                <div style="background:var(--bg-elevated); border:1px solid var(--border); border-radius:8px; padding:12px 14px; margin-bottom:16px; display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap;">
                    <div style="min-width:0; flex:1;">
                        <div style="font-size:11px; text-transform:uppercase; color:var(--accent); font-weight:700;">Active Database Storage</div>
                        <div id="admin-storage-summary" style="font-size:12px; font-family:Consolas,monospace; color:#f1f5f9; margin-top:2px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"></div>
                    </div>
                    <div style="display:flex; gap:8px; flex-wrap:wrap;">
                        <button class="btn btn-sync btn-sm" onclick="applySyncFilter(true)">🔄 Sync All Project Shots (Admin)</button>
                        <button class="btn btn-primary btn-sm" id="btn-copy-project-key" onclick="copyActiveStorageLink()">🔑 Copy Project Key for Team</button>
                        <button class="btn btn-sm" onclick="closeModal('admin-modal'); openStorageModal(false);">☁️ Change Storage</button>
                    </div>
                </div>

                <div class="admin-layout">
                    <div>
                        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
                            <strong style="font-size:13px; color:var(--text-secondary);">REGISTERED USERS</strong>
                            <button class="btn btn-primary btn-sm" onclick="resetAdminUserForm()">+ New User</button>
                        </div>
                        <div id="admin-users-list"></div>
                    </div>

                    <div style="background:var(--bg-elevated); border:1px solid var(--border); border-radius:8px; padding:14px;">
                        <h4 id="admin-form-title" style="margin:0 0 12px 0; color:#7dd3fc;">Create New User</h4>
                        <input type="hidden" id="adm-mode" value="create">
                        <div class="form-row">
                            <label for="adm-username">Username (unique ID, e.g. viveknr)</label>
                            <input type="text" id="adm-username" class="ctrl" placeholder="e.g. rahul_fx">
                        </div>
                        <div class="form-row">
                            <label for="adm-display">Display Name</label>
                            <input type="text" id="adm-display" class="ctrl" placeholder="e.g. Rahul (FX)">
                        </div>
                        <div class="form-row">
                            <label for="adm-role">Default Department</label>
                            <select id="adm-role" class="ctrl"></select>
                        </div>
                        <div class="form-row">
                            <label for="adm-pin">PIN / Password <span style="color:var(--text-muted); font-weight:normal;">(blank = keep existing / no PIN)</span></label>
                            <input type="password" id="adm-pin" class="ctrl" placeholder="Optional PIN">
                        </div>

                        <label class="chk-item" style="border-color:#7c3aed; background:rgba(124,58,237,0.12); margin-bottom:10px;">
                            <input type="checkbox" id="adm-is-admin" onchange="toggleAdminPermCheckboxes()">
                            <strong style="color:#ddd6fe;">👑 Grant Admin Access (Full Master Control)</strong>
                        </label>

                        <div style="font-size:11px; color:var(--text-secondary); font-weight:700; text-transform:uppercase; margin-top:8px;">Specific Permissions</div>
                        <div class="chk-grid">
                            <label class="chk-item" style="border-color:#0f766e;"><input type="checkbox" id="perm-can_sync" onchange="toggleAdminPermCheckboxes()"> 🔄 Sync Assigned Shots</label>
                            <label class="chk-item"><input type="checkbox" id="perm-see_other_shots"> See Other Shots</label>
                            <label class="chk-item"><input type="checkbox" id="perm-read_note_history" checked> Read Note History</label>
                            <label class="chk-item"><input type="checkbox" id="perm-edit_frame_range"> Edit Frame Range</label>
                            <label class="chk-item"><input type="checkbox" id="perm-set_due_dates"> Set Due Dates</label>
                            <label class="chk-item"><input type="checkbox" id="perm-assign_tasks"> Assign Tasks</label>
                            <label class="chk-item"><input type="checkbox" id="perm-edit_status"> Update Status</label>
                            <label class="chk-item"><input type="checkbox" id="perm-reply_notes" checked> Reply / Add Notes</label>
                        </div>

                        <div id="adm-sync-folders-box" style="margin-top:12px; padding:10px; background:var(--bg-input); border:1px solid #0f766e; border-radius:7px;">
                            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                                <span style="font-size:11px; color:#5eead4; font-weight:700; text-transform:uppercase;">📁 Allowed Shot Folders to Sync</span>
                                <div style="display:flex; gap:4px;">
                                    <button type="button" class="btn btn-sm" style="padding:2px 6px; font-size:10px;" onclick="setAllSyncFolders(true)">All</button>
                                    <button type="button" class="btn btn-sm" style="padding:2px 6px; font-size:10px;" onclick="setAllSyncFolders(false)">Clear</button>
                                </div>
                            </div>
                            <div id="adm-sync-folders-grid" style="display:grid; grid-template-columns:repeat(3, 1fr); gap:5px; margin-bottom:8px;"></div>
                            <div class="form-row" style="margin-bottom:4px;">
                                <label for="adm-sync-keywords" style="font-size:11px;">Custom Folder Keywords (comma-separated)</label>
                                <input type="text" id="adm-sync-keywords" class="ctrl" style="padding:5px 8px; font-size:12px; font-family:Consolas,monospace;" placeholder="e.g. fx_cache, renders, custom_dir">
                            </div>
                            <div style="font-size:10px; color:var(--text-muted);">
                                Leave all unchecked &amp; keywords blank to allow all folders inside assigned shots.
                            </div>
                        </div>

                        <div id="admin-form-error" style="color:#f87171; font-size:12px; display:none; margin-top:8px;"></div>

                        <div style="display:flex; gap:8px; margin-top:14px;">
                            <button class="btn btn-primary" id="btn-save-user" style="flex:1; justify-content:center;" onclick="saveAdminUser()">💾 Save User</button>
                            <button class="btn" onclick="resetAdminUserForm()">Clear</button>
                        </div>
                    </div>
                </div>
            </div>
            <div class="modal-footer">
                <button class="btn" onclick="closeModal('admin-modal')">Done</button>
            </div>
        </div>
    </div>

    <div id="toast">Saved!</div>

    <script>
        const DEPARTMENTS = [
            "FX", "Lighting", "Comp", "Animation", "Roto",
            "Prep / Paint", "Modelling", "Texturing", "Crowd",
            "Production", "Supervisor"
        ];
        const SHOT_SYNC_FOLDERS = [
            "Houdini", "nuke", "blender", "cam", "alembic", "usd", "fbx",
            "plate", "plate_mov", "texture", "roto", "ref", "mic"
        ];
        const STATUSES = [
            "Not Started",
            "WIP",
            "Pending Review",
            "Hold",
            "Awaiting Upstream",
            "Approved",
            "Omit"
        ];

        let authToken = localStorage.getItem('jarvis_tracker_token') || '';
        let currentUser = null;
        let visibleUsers = [];
        let adminUsersFull = [];
        let adminSyncKey = '';
        let trackerData = {};
        let notifications = [];
        let storageState = { configured: false, mode: 'local', webapp_url: '', gdrive_folder_link: '', folder_name: '' };
        let syncInfo = { pending: 0, syncing: false, last_error: '', last_sync: '' };
        let selectedStorageMode = 'gdrive_link';
        let manualGdriveOpen = false;
        let projectName = '';
        let collapsedSeqs = {};
        let lastSyncMtime = 0;
        let pollStarted = false;

        let activeDetailCtx = null;
        let activeThumbCtx = null;
        let pendingAttachmentDataUrl = '';

        let annotTool = 'pen';
        let annotColor = '#ef4444';
        let annotBaseImg = null;
        let annotHistory = [];
        let isDrawing = false;
        let startPt = { x: 0, y: 0 };
        let preStrokeSnapshot = null;

        function apiHeaders() {
            const h = { 'Content-Type': 'application/json' };
            if (authToken) h['X-Auth-Token'] = authToken;
            return h;
        }

        async function safeJson(res) {
            const txt = await res.text();
            try { return JSON.parse(txt); }
            catch { return { error: txt || `Server error (${res.status})` }; }
        }

        function escHtml(str) {
            return String(str ?? '')
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;');
        }

        function showToast(msg = 'Saved!', isErr = false) {
            const t = document.getElementById('toast');
            t.textContent = msg;
            t.className = isErr ? 'show err' : 'show';
            setTimeout(() => { t.className = isErr ? 'err' : ''; }, 2400);
        }

        function hasPerm(permKey) {
            if (!currentUser) return false;
            if (currentUser.is_admin) return true;
            return !!(currentUser.permissions && currentUser.permissions[permKey]);
        }

        function getReadMapKey() {
            const u = (currentUser?.username || 'guest').toLowerCase();
            return `jarvis_read_notes_${projectName}_${u}`;
        }

        function getReadNotesMap() {
            try { return JSON.parse(localStorage.getItem(getReadMapKey()) || '{}'); }
            catch { return {}; }
        }

        function markShotNotesRead(seq, shot, d) {
            const msgs = (d && d.note_history) ? d.note_history : [];
            const lastId = msgs.length ? msgs[msgs.length - 1].id : '';
            const map = getReadNotesMap();
            map[`${seq}/${shot}`] = lastId;
            try { localStorage.setItem(getReadMapKey(), JSON.stringify(map)); } catch {}

            const unreadForShot = notifications.filter(n => !n.read && n.seq === seq && n.shot === shot);
            if (unreadForShot.length > 0) {
                unreadForShot.forEach(n => {
                    n.read = true;
                    fetch('/api/notifications/mark_read', {
                        method: 'POST',
                        headers: apiHeaders(),
                        body: JSON.stringify({ id: n.id })
                    }).catch(() => {});
                });
                renderNotifications();
            }
        }

        function hasUnreadNotes(seq, shot, d) {
            if (!currentUser) return false;
            if (notifications.some(n => !n.read && n.seq === seq && n.shot === shot)) {
                return true;
            }
            const msgs = (d && d.note_history) ? d.note_history : [];
            if (msgs.length === 0) return false;
            const lastMsg = msgs[msgs.length - 1];
            const myUser = (currentUser.username || '').toLowerCase();
            const myDisp = (currentUser.display_name || '').toLowerCase();
            const msgAuthor = (lastMsg.author || '').toLowerCase();
            if (msgAuthor === myUser || msgAuthor === myDisp) {
                return false;
            }
            const map = getReadNotesMap();
            return map[`${seq}/${shot}`] !== lastMsg.id;
        }

        function initDepartmentDropdowns() {
            const df = document.getElementById('dept-filter');
            df.innerHTML = '<option value="All">All Departments</option>';
            DEPARTMENTS.forEach(d => {
                const o = document.createElement('option');
                o.value = d; o.textContent = d;
                df.appendChild(o);
            });
            const ar = document.getElementById('adm-role');
            ar.innerHTML = '';
            DEPARTMENTS.forEach(d => {
                const o = document.createElement('option');
                o.value = d; o.textContent = d;
                ar.appendChild(o);
            });
            const sfGrid = document.getElementById('adm-sync-folders-grid');
            if (sfGrid) {
                sfGrid.innerHTML = SHOT_SYNC_FOLDERS.map(f => `
                    <label style="display:flex; align-items:center; gap:5px; font-size:11px; color:#cbd5e1; cursor:pointer;">
                        <input type="checkbox" class="adm-sync-folder-chk" value="${escHtml(f)}" style="width:auto; accent-color:#14b8a6;"> ${escHtml(f)}
                    </label>
                `).join('');
            }
        }

        async function bootstrap() {
            initDepartmentDropdowns();
            await fetchStatus();
            if (!storageState.configured) {
                openStorageModal(true);
                return;
            }
            if (authToken) {
                const ok = await fetchMe();
                if (ok) {
                    await loadAllData(false, false);
                    startLiveSyncPolling();
                    return;
                }
            }
            // Attempt automatic Studio session login if configured during install
            try {
                const res = await fetch('/api/studio/auto_login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
                const data = await safeJson(res);
                if (res.ok && data.token) {
                    authToken = data.token;
                    localStorage.setItem('jarvis_tracker_token', authToken);
                    currentUser = data.user;
                    if (data.standalone) {
                        const swBtn = document.getElementById('btn-switch-user');
                        if (swBtn) swBtn.style.display = 'none';
                    }
                    updateTopbarUser();
                    await loadAllData(false, false);
                    startLiveSyncPolling();
                    return;
                }
            } catch (e) {}
            openLoginModal(true);
        }

        async function copyStudioKey() {
            try {
                const res = await fetch('/api/studio_info', { headers: apiHeaders() });
                const data = await safeJson(res);
                if (!res.ok || !data.studio_key) {
                    showToast(data.error || 'Studio Key not configured.', true);
                    return;
                }
                await navigator.clipboard.writeText(data.studio_key);
                showToast(`Studio Key copied (${data.studio_name} | ${data.studio_id})`);
            } catch (e) {
                showToast('Could not copy Studio Key: ' + e, true);
            }
        }

        async function fetchStatus() {
            const res = await fetch('/api/status');
            const data = await safeJson(res);
            projectName = data.project_name || '';
            storageState = data.storage || storageState;
            syncInfo = data.sync || syncInfo;
            updateStorageBanner();
        }

        function updateStorageBanner() {
            const pill = document.getElementById('storage-pill');
            const sub = document.getElementById('project-subtitle');
            if (storageState.mode === 'gdrive_link') {
                if (pill) {
                    if (syncInfo.last_error) {
                        pill.textContent = '⚠️ Sync Error';
                        pill.className = 'storage-pill err';
                        pill.title = syncInfo.last_error;
                    } else if (syncInfo.syncing || syncInfo.pending > 0) {
                        pill.textContent = `☁️ Syncing (${Math.max(1, syncInfo.pending)})...`;
                        pill.className = 'storage-pill syncing';
                    } else {
                        pill.textContent = 'Cloud Sync';
                        pill.className = 'storage-pill cloud';
                    }
                }
                const syncedAt = syncInfo.last_sync ? ` • Synced ${syncInfo.last_sync}` : '';
                sub.textContent = `Project: ${projectName}${syncedAt}`;
            } else {
                if (pill) {
                    pill.textContent = '💾 Local Drive';
                    pill.className = 'storage-pill';
                }
                sub.textContent = `Project: ${projectName} • Local: .projectconfig/`;
            }
        }

        function toggleManualGdriveSetup(forceState = null) {
            manualGdriveOpen = (forceState !== null) ? forceState : !manualGdriveOpen;
            document.getElementById('gdrive-manual-fields').style.display = manualGdriveOpen ? 'block' : 'none';
            document.getElementById('btn-toggle-manual-gdrive').textContent = manualGdriveOpen
                ? '▾ Hide Admin Manual Setup'
                : '▸ Admin First-Time Setup (Enter Web App & Drive Folder links manually)';
        }

        function openStorageModal(force = false) {
            document.getElementById('storage-error').style.display = 'none';
            document.getElementById('btn-close-storage').style.display = force ? 'none' : 'inline-flex';
            document.getElementById('storage-key-input').value = '';
            document.getElementById('storage-webapp-input').value = storageState.webapp_url || '';
            document.getElementById('storage-folder-input').value = storageState.gdrive_folder_link || '';
            toggleManualGdriveSetup(false);
            selectStorageMode(storageState.configured ? storageState.mode : 'gdrive_link');
            document.getElementById('storage-modal').classList.add('open');
        }

        function selectStorageMode(mode) {
            selectedStorageMode = mode;
            document.getElementById('card-gdrive_link').classList.toggle('selected', mode === 'gdrive_link');
            document.getElementById('card-local').classList.toggle('selected', mode === 'local');
            document.getElementById('gdrive-link-section').style.display = (mode === 'gdrive_link') ? 'block' : 'none';
        }

        async function saveStorageSetup() {
            const errEl = document.getElementById('storage-error');
            const btn = document.getElementById('btn-save-storage');
            errEl.style.display = 'none';

            const syncKey = document.getElementById('storage-key-input').value.trim();
            const webappUrl = document.getElementById('storage-webapp-input').value.trim();
            const folderLink = document.getElementById('storage-folder-input').value.trim();

            if (selectedStorageMode === 'gdrive_link' && !syncKey && !webappUrl) {
                errEl.textContent = 'Paste the Project Sync Key (JPIPE-...) from your Admin, or use Admin First-Time Setup.';
                errEl.style.display = 'block';
                return;
            }

            btn.disabled = true;
            btn.textContent = 'Connecting...';
            try {
                const res = await fetch('/api/configure_storage', {
                    method: 'POST',
                    headers: apiHeaders(),
                    body: JSON.stringify({
                        mode: selectedStorageMode,
                        sync_key: syncKey,
                        webapp_url: syncKey ? '' : webappUrl,
                        gdrive_folder_link: syncKey ? '' : folderLink
                    })
                });
                const data = await safeJson(res);
                if (!res.ok) {
                    errEl.textContent = data.error || 'Could not connect to storage';
                    errEl.style.display = 'block';
                    return;
                }

                storageState = data.storage;
                updateStorageBanner();
                closeModal('storage-modal');

                authToken = '';
                currentUser = null;
                localStorage.removeItem('jarvis_tracker_token');

                showToast(data.loaded_existing
                    ? 'Connected to existing tracker database!'
                    : 'Initialized new tracker database! (Default Admin PIN: 1234)');
                openLoginModal(true);
            } catch (e) {
                errEl.textContent = String(e);
                errEl.style.display = 'block';
            } finally {
                btn.disabled = false;
                btn.textContent = '✔ Connect & Continue';
            }
        }

        function copyActiveStorageLink() {
            if (!adminSyncKey) {
                showToast('Connect to Google Drive first to generate a Project Key.', true);
                return;
            }
            navigator.clipboard.writeText(adminSyncKey).then(() =>
                showToast('Project Sync Key copied! Share it with your artists.')
            );
        }

        async function applySyncFilter(syncAllAdmin = false) {
            if (!hasPerm('can_sync')) {
                showToast('Sync Access not granted by Admin.', true);
                return;
            }
            const res = await fetch('/api/apply_sync_filter', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({ sync_all: !!syncAllAdmin })
            });
            const data = await safeJson(res);
            if (!res.ok) {
                showToast(data.error || 'Could not apply sync filter', true);
                return;
            }
            showToast(data.message || 'Sync filter updated!');
        }

        async function fetchMe() {
            const res = await fetch('/api/me', { headers: apiHeaders() });
            if (!res.ok) {
                authToken = '';
                localStorage.removeItem('jarvis_tracker_token');
                return false;
            }
            const data = await safeJson(res);
            currentUser = data.user;
            updateTopbarUser();
            return true;
        }

        function updateTopbarUser() {
            if (!currentUser) return;
            document.getElementById('active-user-name').textContent = currentUser.display_name || currentUser.username;
            const roleEl = document.getElementById('active-user-role');
            roleEl.textContent = currentUser.is_admin ? 'ADMIN' : (currentUser.role || 'Artist');
            roleEl.className = currentUser.is_admin ? 'role-tag admin' : 'role-tag';
            const btnSync = document.getElementById('btn-sync-assigned');
            if (btnSync) btnSync.style.display = hasPerm('can_sync') ? 'inline-flex' : 'none';
        }

        async function loadAllData(showRefreshToast = false, forceCloud = false) {
            const refBtn = document.getElementById('btn-refresh');
            if (forceCloud && refBtn) { refBtn.disabled = true; refBtn.textContent = '⟳ Syncing...'; }
            try {
                const url = forceCloud ? '/api/bootstrap_data?force=1' : '/api/bootstrap_data';
                const res = await fetch(url, { headers: apiHeaders() });
                if (res.status === 401) {
                    openLoginModal(true);
                    return;
                }
                const payload = await safeJson(res);
                if (!res.ok) {
                    showToast(payload.error || 'Sync failed', true);
                    return;
                }
                trackerData = payload.shots || {};
                visibleUsers = payload.users || [];
                notifications = payload.notifications || [];
                lastSyncMtime = payload.mtime || 0;
                if (payload.storage) storageState = payload.storage;
                if (payload.sync) syncInfo = payload.sync;

                updateStorageBanner();
                populateFilterDropdowns();
                renderTable();
                renderNotifications();
                if (activeDetailCtx && document.getElementById('shot-detail-modal').classList.contains('open')) {
                    renderShotDetailModal();
                }
                if (showRefreshToast) showToast('Synced latest data!');
            } finally {
                if (forceCloud && refBtn) { refBtn.disabled = false; refBtn.textContent = '⟳ Refresh'; }
            }
        }

        function startLiveSyncPolling() {
            if (pollStarted) return;
            pollStarted = true;
            setInterval(async () => {
                if (!authToken) return;
                try {
                    const res = await fetch('/api/sync_state', { headers: apiHeaders() });
                    if (!res.ok) return;
                    const st = await safeJson(res);
                    if (st.sync) {
                        syncInfo = st.sync;
                        updateStorageBanner();
                    }
                    const activeTag = (document.activeElement?.tagName || '').toLowerCase();
                    if (activeTag === 'input' || activeTag === 'textarea' || activeTag === 'select') return;
                    if (st.mtime && st.mtime !== lastSyncMtime) {
                        await loadAllData(false, false);
                    }
                } catch (e) {}
            }, 3000);
        }

        function populateFilterDropdowns() {
            const seqSel = document.getElementById('seq-filter');
            const prevSeq = seqSel.value;
            seqSel.innerHTML = '<option value="All">All Sequences</option>';
            Object.keys(trackerData).sort((a,b) => a.localeCompare(b, undefined, {numeric:true})).forEach(s => {
                const opt = document.createElement('option');
                opt.value = s; opt.textContent = s;
                seqSel.appendChild(opt);
            });
            if ([...seqSel.options].some(o => o.value === prevSeq)) seqSel.value = prevSeq;

            const artistGrp = document.getElementById('artist-filter-group');
            const showArtistFilter = currentUser && (currentUser.is_admin || hasPerm('see_other_shots'));
            artistGrp.style.display = showArtistFilter ? 'flex' : 'none';

            const userSel = document.getElementById('user-filter');
            const prevUser = userSel.value;
            userSel.innerHTML = '<option value="All">All Artists</option><option value="__UNASSIGNED__">Unassigned</option>';
            visibleUsers.forEach(u => {
                const opt = document.createElement('option');
                opt.value = u.username;
                opt.textContent = u.display_name ? `${u.display_name} (${u.username})` : u.username;
                userSel.appendChild(opt);
            });
            if ([...userSel.options].some(o => o.value === prevUser)) userSel.value = prevUser;
        }

        function getDueBadge(dueStr, status) {
            if (!dueStr || status === 'Approved' || status === 'Omit' || status === 'Hold') return '';
            const today = new Date(); today.setHours(0,0,0,0);
            const due = new Date(dueStr + 'T00:00:00');
            const diffDays = Math.round((due - today) / 86400000);
            if (diffDays < 0) return `<span class="due-badge due-overdue">Overdue ${Math.abs(diffDays)}d</span>`;
            if (diffDays === 0) return `<span class="due-badge due-soon">Due Today</span>`;
            if (diffDays <= 3) return `<span class="due-badge due-soon">Due in ${diffDays}d</span>`;
            return `<span class="due-badge due-ok">In ${diffDays}d</span>`;
        }

        function isOverdue(dueStr, status) {
            if (!dueStr || status === 'Approved' || status === 'Omit' || status === 'Hold') return false;
            const today = new Date(); today.setHours(0,0,0,0);
            return new Date(dueStr + 'T00:00:00') < today;
        }

        function statusClass(val) {
            if (val === 'WIP') return 'st-wip';
            if (val === 'Pending Review') return 'st-review';
            if (val === 'Hold') return 'st-hold';
            if (val === 'Awaiting Upstream') return 'st-awaiting';
            if (val === 'Approved') return 'st-approved';
            if (val === 'Omit') return 'st-omit';
            return 'st-not-started';
        }

        function statusDotClass(val) {
            if (val === 'WIP') return 'dot-wip';
            if (val === 'Pending Review') return 'dot-rev';
            if (val === 'Hold') return 'dot-hold';
            if (val === 'Awaiting Upstream') return 'dot-await';
            if (val === 'Approved') return 'dot-app';
            if (val === 'Omit') return 'dot-omit';
            return 'dot-ns';
        }

        function renderDeptStats() {
            const grid = document.getElementById('dept-stats-grid');
            const activeDept = document.getElementById('dept-filter').value;
            const stats = {};

            Object.keys(trackerData).forEach(seq => {
                Object.keys(trackerData[seq]).forEach(shot => {
                    const assigns = trackerData[seq][shot].assignments || [];
                    assigns.forEach(a => {
                        const d = a.department || 'FX';
                        if (!stats[d]) stats[d] = { total: 0, app: 0, rev: 0, wip: 0, ns: 0 };
                        stats[d].total++;
                        if (a.status === 'Approved') stats[d].app++;
                        else if (a.status === 'Pending Review') stats[d].rev++;
                        else if (a.status === 'WIP') stats[d].wip++;
                        else if (a.status !== 'Omit') stats[d].ns++;
                    });
                });
            });

            const orderedDepts = DEPARTMENTS.filter(d => stats[d]);
            Object.keys(stats).forEach(d => { if (!orderedDepts.includes(d)) orderedDepts.push(d); });

            if (orderedDepts.length === 0) {
                grid.innerHTML = '<div style="font-size:12px; color:var(--text-muted);">No department tasks assigned yet. Click any shot or <strong>+ Assign</strong> to assign departments.</div>';
                return;
            }

            grid.innerHTML = orderedDepts.map(dept => {
                const s = stats[dept];
                const pct = s.total ? Math.round((s.app / s.total) * 100) : 0;
                const pApp = s.total ? (s.app / s.total) * 100 : 0;
                const pRev = s.total ? (s.rev / s.total) * 100 : 0;
                const pWip = s.total ? (s.wip / s.total) * 100 : 0;
                const isSel = activeDept === dept;
                return `
                    <div class="dept-card ${isSel ? 'active-filter' : ''}" onclick="toggleDeptFilter('${escHtml(dept)}')">
                        <div class="dept-card-top">
                            <span class="dept-name">${escHtml(dept)}</span>
                            <span class="dept-pct">${pct}% (${s.app}/${s.total})</span>
                        </div>
                        <div class="dept-mini-track">
                            <div class="prog-seg" style="background:#22c55e; width:${pApp}%;"></div>
                            <div class="prog-seg" style="background:#a855f7; width:${pRev}%;"></div>
                            <div class="prog-seg" style="background:#f59e0b; width:${pWip}%;"></div>
                        </div>
                        <div class="dept-counts">
                            <span>WIP: ${s.wip}</span>
                            <span>Rev: ${s.rev}</span>
                            <span>Queue: ${s.ns}</span>
                        </div>
                    </div>
                `;
            }).join('');
        }

        function toggleDeptFilter(dept) {
            const sel = document.getElementById('dept-filter');
            sel.value = (sel.value === dept) ? 'All' : dept;
            applyFilters();
            renderDeptStats();
        }

        function renderTable() {
            const tbody = document.getElementById('tracker-tbody');
            tbody.innerHTML = '';

            const seqs = Object.keys(trackerData).sort((a,b) => a.localeCompare(b, undefined, {numeric:true}));
            if (seqs.length === 0) {
                tbody.innerHTML = '<tr><td colspan="7" style="text-align:center; padding:30px; color:var(--text-secondary);">No shots assigned to your account yet.</td></tr>';
                updateKPIs();
                renderDeptStats();
                return;
            }

            const canStatus = hasPerm('edit_status');
            const canAssign = hasPerm('assign_tasks');
            const canFrames = hasPerm('edit_frame_range');
            const canDue = hasPerm('set_due_dates');
            const canHistory = hasPerm('read_note_history');

            seqs.forEach((seq, seqIdx) => {
                const shots = Object.keys(trackerData[seq]).sort((a,b) => a.localeCompare(b, undefined, {numeric:true}));
                if (shots.length === 0) return;

                const seqId = 'seq-' + seqIdx;
                const isCollapsed = !!collapsedSeqs[seq];

                const hdrTr = document.createElement('tr');
                hdrTr.className = 'seq-header';
                hdrTr.id = 'header-' + seqId;
                hdrTr.dataset.seq = seq;
                hdrTr.dataset.seqid = seqId;
                hdrTr.innerHTML = `
                    <td colspan="7" onclick="toggleSeq('${escHtml(seq)}', '${seqId}')">
                        <span class="expander" id="exp-${seqId}">${isCollapsed ? '▶' : '▼'}</span>
                        <span style="color:var(--text-muted); font-size:12px;">SEQUENCE</span>
                        <strong style="color:#fbbf24; font-size:14px; margin-left:6px;">${escHtml(seq)}</strong>
                        <span id="cnt-${seqId}" style="color:var(--text-secondary); font-size:12px; margin-left:10px;">(${shots.length} shots)</span>
                    </td>
                `;
                tbody.appendChild(hdrTr);

                shots.forEach(shot => {
                    const d = trackerData[seq][shot];
                    const assigns = d.assignments || [];
                    const assignedArtists = [...new Set(assigns.map(a => a.artist.toLowerCase()))];
                    const assignedDepts = [...new Set(assigns.map(a => a.department))];

                    const tr = document.createElement('tr');
                    tr.className = `shot-row ${seqId}`;
                    tr.dataset.seq = seq;
                    tr.dataset.shot = shot;
                    tr.dataset.status = d.status;
                    tr.dataset.artists = assignedArtists.join(',');
                    tr.dataset.depts = assignedDepts.join('|');
                    const assignSearch = assigns.map(a => `${a.department} ${a.artist} ${a.status}`).join(' ');
                    tr.dataset.search = `${seq} ${shot} ${d.status} ${assignSearch} ${d.notes}`.toLowerCase();

                    const fStart = Number(d.frame_start ?? 1001);
                    const fEnd = Number(d.frame_end ?? 1100);
                    const fCount = Math.max(0, fEnd - fStart + 1);

                    const thumbUrl = d.thumbnail ? `/media/thumbnails/${encodeURIComponent(d.thumbnail)}` : '';
                    const thumbHtml = `
                        <div class="thumb-box" onclick="openThumbModal('${escHtml(seq)}','${escHtml(shot)}')" title="Click to view or update thumbnail">
                            ${thumbUrl ? `<img src="${thumbUrl}" alt="${escHtml(shot)}">` : `<span class="thumb-placeholder">📷 Add</span>`}
                            <div class="thumb-overlay">${thumbUrl ? '🖼️ Edit' : '+ Add'}</div>
                        </div>
                    `;

                    const chipsHtml = assigns.map(a => {
                        const isMine = currentUser && a.artist.toLowerCase() === currentUser.username.toLowerCase();
                        return `
                            <span class="dept-chip ${isMine ? 'mine' : ''}" onclick="openShotDetailModal('${escHtml(seq)}','${escHtml(shot)}')" title="${escHtml(a.department)}: ${escHtml(a.artist)} (${escHtml(a.status)})">
                                <span class="status-dot ${statusDotClass(a.status)}"></span>
                                <span class="dept-chip-tag">${escHtml(a.department)}</span>
                                <span>${escHtml(a.artist)}</span>
                            </span>
                        `;
                    }).join('');

                    const addAssignBtn = canAssign
                        ? `<button class="btn btn-sm" style="padding:2px 7px; font-size:11px;" onclick="openShotDetailModal('${escHtml(seq)}','${escHtml(shot)}')">+ Assign</button>`
                        : (assigns.length === 0 ? `<span class="readonly-text">Unassigned</span>` : '');

                    const assignCellHtml = `<div class="assign-cell">${chipsHtml}${addAssignBtn}</div>`;

                    let frHtml = '';
                    if (canFrames) {
                        frHtml = `
                            <div class="fr-box">
                                <input type="number" class="fr-input" value="${fStart}" aria-label="Start Frame"
                                    onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','frame_start', Number(this.value))">
                                <span style="color:var(--text-muted);">-</span>
                                <input type="number" class="fr-input" value="${fEnd}" aria-label="End Frame"
                                    onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','frame_end', Number(this.value))">
                                <span class="fr-count">${fCount}f</span>
                            </div>
                        `;
                    } else {
                        frHtml = `<div class="fr-box"><span style="font-family:Consolas,monospace; font-size:12px;">${fStart} – ${fEnd}</span> <span class="fr-count">${fCount}f</span></div>`;
                    }

                    const dueBadge = getDueBadge(d.due_date, d.status);
                    let dueHtml = '';
                    if (canDue) {
                        dueHtml = `
                            <div class="due-wrap">
                                <input type="date" class="due-input" value="${escHtml(d.due_date || '')}"
                                    onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','due_date', this.value)">
                                ${dueBadge}
                            </div>
                        `;
                    } else {
                        dueHtml = `<div class="due-wrap"><span class="readonly-text">${escHtml(d.due_date || '—')}</span>${dueBadge}</div>`;
                    }

                    const histCount = (d.note_history || []).length;
                    const isUnread = canHistory && hasUnreadNotes(seq, shot, d);
                    let chatCellHtml = '';
                    if (canHistory) {
                        const cls = isUnread ? 'chat-btn unread' : (histCount > 0 ? 'chat-btn has-notes' : 'chat-btn');
                        const tip = isUnread ? 'Unread message / note — click to open chat' : 'Open Shot Chat & History';
                        chatCellHtml = `
                            <button class="${cls}" title="${tip}" onclick="openShotDetailModal('${escHtml(seq)}','${escHtml(shot)}', true)">
                                💬 ${histCount}${isUnread ? ' <span class="unread-dot"></span>' : ''}
                            </button>
                        `;
                    } else {
                        chatCellHtml = `<span class="locked-pill" title="Admin permission required to read note history">🔒</span>`;
                    }

                    const statusSel = `
                        <select class="status-drop ${statusClass(d.status)}" ${canStatus ? '' : 'disabled'}
                            onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','status', this.value)">
                            ${STATUSES.map(s => `<option value="${s}" ${d.status === s ? 'selected' : ''}>${s}</option>`).join('')}
                        </select>
                    `;

                    tr.innerHTML = `
                        <td>${thumbHtml}</td>
                        <td class="shot-name">
                            <span class="shot-link" onclick="openShotDetailModal('${escHtml(seq)}','${escHtml(shot)}')" title="Click to open Shot Inspector, Task History & Notes">
                                └─ ${escHtml(shot)}
                            </span>
                        </td>
                        <td>${statusSel}</td>
                        <td>${assignCellHtml}</td>
                        <td>${frHtml}</td>
                        <td>${dueHtml}</td>
                        <td style="text-align:center;">${chatCellHtml}</td>
                    `;
                    tbody.appendChild(tr);
                });
            });

            applyFilters();
            updateKPIs();
            renderDeptStats();
        }

        function openShotDetailModal(seq, shot, focusChat = false) {
            const d = trackerData[seq]?.[shot];
            if (!d) return;
            activeDetailCtx = { seq, shot };
            clearPendingAttachment();
            document.getElementById('chat-input').value = '';

            if (hasPerm('read_note_history')) {
                markShotNotesRead(seq, shot, d);
                renderTable();
            }

            renderShotDetailModal();
            document.getElementById('shot-detail-modal').classList.add('open');
            if (focusChat && hasPerm('reply_notes') && hasPerm('read_note_history')) {
                setTimeout(() => document.getElementById('chat-input').focus(), 60);
            }
        }

        function openThumbFromInspector() {
            if (!activeDetailCtx) return;
            openThumbModal(activeDetailCtx.seq, activeDetailCtx.shot);
        }

        function renderShotDetailModal() {
            if (!activeDetailCtx) return;
            const { seq, shot } = activeDetailCtx;
            const d = trackerData[seq]?.[shot];
            if (!d) return;

            const canStatus = hasPerm('edit_status');
            const canFrames = hasPerm('edit_frame_range');
            const canDue = hasPerm('set_due_dates');
            const canAssign = hasPerm('assign_tasks');
            const canHistory = hasPerm('read_note_history');
            const canNotes = hasPerm('reply_notes');

            document.getElementById('insp-seq-badge').textContent = seq;
            document.getElementById('insp-shot-title').textContent = `${seq} / ${shot}`;
            document.getElementById('insp-shot-meta').textContent =
                `Status: ${d.status} • Frames: ${d.frame_start}-${d.frame_end} • Assigned: ${d.assigned_to || 'Unassigned'}`;
            document.getElementById('insp-updated-label').textContent =
                d.updated_at ? `Last updated ${d.updated_at} by ${d.updated_by || 'unknown'}` : '';

            const tBox = document.getElementById('insp-thumb-box');
            if (d.thumbnail) {
                tBox.innerHTML = `<img src="/media/thumbnails/${encodeURIComponent(d.thumbnail)}" alt="${escHtml(shot)}"><div class="thumb-overlay">🖼️ Edit</div>`;
            } else {
                tBox.innerHTML = `<span class="thumb-placeholder">📷 Add Thumb</span><div class="thumb-overlay">+ Add</div>`;
            }

            const fStart = Number(d.frame_start ?? 1001);
            const fEnd = Number(d.frame_end ?? 1100);
            const fCount = Math.max(0, fEnd - fStart + 1);
            const dueBadge = getDueBadge(d.due_date, d.status);

            document.getElementById('insp-fields-grid').innerHTML = `
                <div class="insp-field">
                    <label>Shot Status</label>
                    <select class="status-drop ${statusClass(d.status)}" ${canStatus ? '' : 'disabled'}
                        onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','status', this.value)">
                        ${STATUSES.map(s => `<option value="${s}" ${d.status === s ? 'selected' : ''}>${s}</option>`).join('')}
                    </select>
                </div>
                <div class="insp-field">
                    <label>Due Date ${dueBadge}</label>
                    ${canDue
                        ? `<input type="date" class="due-input" style="width:100%;" value="${escHtml(d.due_date || '')}"
                               onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','due_date', this.value)">`
                        : `<div class="readonly-text" style="padding:6px 0;">${escHtml(d.due_date || '—')}</div>`
                    }
                </div>
                <div class="insp-field full">
                    <label>Frame Range (${fCount} frames)</label>
                    ${canFrames
                        ? `<div class="fr-box">
                               <input type="number" class="fr-input" style="flex:1;" value="${fStart}"
                                   onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','frame_start', Number(this.value))">
                               <span style="color:var(--text-muted);">-</span>
                               <input type="number" class="fr-input" style="flex:1;" value="${fEnd}"
                                   onchange="updateShotField('${escHtml(seq)}','${escHtml(shot)}','frame_end', Number(this.value))">
                           </div>`
                        : `<div class="readonly-text" style="font-family:Consolas,monospace; padding:6px 0;">${fStart} – ${fEnd} (${fCount}f)</div>`
                    }
                </div>
            `;

            document.getElementById('insp-btn-add-assign').style.display = canAssign ? 'inline-flex' : 'none';
            document.getElementById('insp-btn-save-assign').style.display = (canAssign || canStatus) ? 'inline-flex' : 'none';
            const assignList = document.getElementById('insp-assign-list');
            assignList.innerHTML = '';
            const assigns = d.assignments || [];
            if (assigns.length === 0) {
                if (canAssign) {
                    addInspectorAssignRow('FX', '', 'Not Started', '');
                } else {
                    assignList.innerHTML = '<div style="color:var(--text-muted); font-size:12px;">No departments assigned yet.</div>';
                }
            } else {
                assigns.forEach(a => addInspectorAssignRow(a.department, a.artist, a.status, a.id));
            }

            const acts = [...(d.activity_log || [])].reverse();
            document.getElementById('insp-act-count').textContent = `${acts.length} event${acts.length === 1 ? '' : 's'}`;
            const actList = document.getElementById('insp-activity-list');
            if (acts.length === 0) {
                actList.innerHTML = '<div style="color:var(--text-muted); font-size:12px; padding:8px;">No task history recorded yet. Any assignment, status, frame range, or due date edit will appear here.</div>';
            } else {
                actList.innerHTML = acts.map(ev => {
                    const cat = (ev.category || 'assign').toLowerCase();
                    const cls = `act-${cat}`;
                    return `
                        <div class="act-item">
                            <div class="act-top">
                                <div style="display:flex; align-items:center; gap:6px;">
                                    <span class="act-badge ${cls}">${escHtml(ev.category || 'UPDATE')}</span>
                                    <span class="act-actor">${escHtml(ev.actor_display || ev.actor)}</span>
                                </div>
                                <span class="act-time">${escHtml(ev.timestamp)}</span>
                            </div>
                            <div class="act-summary">${escHtml(ev.summary)}</div>
                        </div>
                    `;
                }).join('');
            }

            const notesCount = (d.note_history || []).length;
            document.getElementById('insp-notes-count').textContent = `${notesCount} note${notesCount === 1 ? '' : 's'}`;
            document.getElementById('insp-chat-locked').style.display = canHistory ? 'none' : 'block';
            document.getElementById('chat-feed').style.display = canHistory ? 'flex' : 'none';
            document.getElementById('chat-composer-box').style.display = (canHistory && canNotes) ? 'block' : 'none';

            const targetSel = document.getElementById('chat-target-user');
            const prevTarget = targetSel.value;
            targetSel.innerHTML = '<option value="">Everyone</option>';
            visibleUsers.forEach(u => {
                const opt = document.createElement('option');
                opt.value = u.username;
                opt.textContent = `${u.display_name || u.username} (@${u.username})`;
                targetSel.appendChild(opt);
            });
            if ([...targetSel.options].some(o => o.value === prevTarget)) targetSel.value = prevTarget;

            if (canHistory) renderChatFeed();
        }

        function addInspectorAssignRow(dept = 'FX', artist = '', status = 'Not Started', id = '') {
            const list = document.getElementById('insp-assign-list');
            const canManage = hasPerm('assign_tasks');
            const isMine = currentUser && artist && artist.toLowerCase() === currentUser.username.toLowerCase();
            const canEditStatus = canManage || (isMine && hasPerm('edit_status'));

            const row = document.createElement('div');
            row.className = 'assign-row';
            row.dataset.id = id;

            const deptOpts = DEPARTMENTS.map(d => `<option value="${escHtml(d)}" ${d === dept ? 'selected' : ''}>${escHtml(d)}</option>`).join('');
            let artistOpts = `<option value="">-- Artist --</option>`;
            let foundArtist = false;
            visibleUsers.forEach(u => {
                const sel = u.username.toLowerCase() === (artist || '').toLowerCase();
                if (sel) foundArtist = true;
                artistOpts += `<option value="${escHtml(u.username)}" ${sel ? 'selected' : ''}>${escHtml(u.display_name || u.username)} (@${escHtml(u.username)})</option>`;
            });
            if (artist && !foundArtist) {
                artistOpts += `<option value="${escHtml(artist)}" selected>${escHtml(artist)}</option>`;
            }
            const statusOpts = STATUSES.map(s => `<option value="${s}" ${s === status ? 'selected' : ''}>${s}</option>`).join('');

            row.innerHTML = `
                <select class="ctrl assign-dept" ${canManage ? '' : 'disabled'}>${deptOpts}</select>
                <select class="ctrl assign-artist" ${canManage ? '' : 'disabled'}>${artistOpts}</select>
                <select class="ctrl assign-status" ${canEditStatus ? '' : 'disabled'}>${statusOpts}</select>
                ${canManage ? `<button class="btn btn-danger btn-sm" onclick="this.closest('.assign-row').remove()" title="Remove">✕</button>` : `<span></span>`}
            `;
            list.appendChild(row);
        }

        async function saveInspectorAssignments() {
            if (!activeDetailCtx) return;
            const rows = document.querySelectorAll('#insp-assign-list .assign-row');
            const assignments = [];
            rows.forEach(r => {
                const department = r.querySelector('.assign-dept').value;
                const artist = r.querySelector('.assign-artist').value;
                const status = r.querySelector('.assign-status').value;
                if (department && artist) {
                    assignments.push({ id: r.dataset.id || '', department, artist, status });
                }
            });

            const res = await fetch('/api/update_assignments', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({
                    seq: activeDetailCtx.seq,
                    shot: activeDetailCtx.shot,
                    assignments
                })
            });
            const data = await safeJson(res);
            if (!res.ok) {
                showToast(data.error || 'Could not save assignments', true);
                return;
            }
            trackerData[activeDetailCtx.seq][activeDetailCtx.shot] = data.shot;
            if (data.mtime) lastSyncMtime = data.mtime;
            if (data.sync) { syncInfo = data.sync; updateStorageBanner(); }
            renderTable();
            renderShotDetailModal();
            showToast('Assignments saved!');
        }

        function updateKPIs() {
            let total = 0, ns = 0, wip = 0, rev = 0, app = 0, overdue = 0;
            Object.keys(trackerData).forEach(seq => {
                Object.keys(trackerData[seq]).forEach(shot => {
                    const d = trackerData[seq][shot];
                    total++;
                    if (d.status === 'Not Started') ns++;
                    else if (d.status === 'WIP') wip++;
                    else if (d.status === 'Pending Review') rev++;
                    else if (d.status === 'Approved') app++;
                    if (isOverdue(d.due_date, d.status)) overdue++;
                });
            });
            document.getElementById('kpi-total').textContent = total;
            document.getElementById('kpi-ns').textContent = ns;
            document.getElementById('kpi-wip').textContent = wip;
            document.getElementById('kpi-rev').textContent = rev;
            document.getElementById('kpi-app').textContent = app;
            document.getElementById('kpi-overdue').textContent = overdue;

            const pct = total > 0 ? Math.round((app / total) * 100) : 0;
            document.getElementById('kpi-pct').textContent = `${pct}% complete`;
            document.getElementById('prog-label').textContent = `${pct}%`;
            document.getElementById('prog-approved').style.width = total ? `${(app/total)*100}%` : '0%';
            document.getElementById('prog-review').style.width = total ? `${(rev/total)*100}%` : '0%';
            document.getElementById('prog-wip').style.width = total ? `${(wip/total)*100}%` : '0%';
        }

        function quickFilterStatus(st) {
            document.getElementById('status-filter').value = st;
            applyFilters();
        }

        function toggleSeq(seq, seqId) {
            collapsedSeqs[seq] = !collapsedSeqs[seq];
            const exp = document.getElementById('exp-' + seqId);
            if (exp) exp.textContent = collapsedSeqs[seq] ? '▶' : '▼';
            applyFilters();
        }

        function expandAll() {
            Object.keys(trackerData).forEach(s => collapsedSeqs[s] = false);
            document.querySelectorAll('.expander').forEach(e => e.textContent = '▼');
            applyFilters();
        }

        function collapseAll() {
            Object.keys(trackerData).forEach(s => collapsedSeqs[s] = true);
            document.querySelectorAll('.expander').forEach(e => e.textContent = '▶');
            applyFilters();
        }

        function applyFilters() {
            const seqF = document.getElementById('seq-filter').value;
            const deptF = document.getElementById('dept-filter').value;
            const userF = document.getElementById('user-filter').value;
            const stF = document.getElementById('status-filter').value;
            const q = document.getElementById('search-input').value.trim().toLowerCase();

            document.querySelectorAll('.seq-header').forEach(hdr => {
                const seq = hdr.dataset.seq;
                const seqId = hdr.dataset.seqid;
                const isCollapsed = !!collapsedSeqs[seq];
                const rows = document.querySelectorAll(`.shot-row.${seqId}`);
                let visible = 0;

                rows.forEach(row => {
                    const matchSeq = (seqF === 'All' || seq === seqF);
                    const depts = row.dataset.depts ? row.dataset.depts.split('|') : [];
                    const matchDept = (deptF === 'All' || depts.includes(deptF));
                    const artists = row.dataset.artists ? row.dataset.artists.split(',') : [];
                    const matchUser = (
                        userF === 'All' ||
                        (userF === '__UNASSIGNED__' && artists.length === 0) ||
                        artists.includes(userF.toLowerCase())
                    );
                    const matchSt = (stF === 'All' || row.dataset.status === stF);
                    const matchQ = (!q || row.dataset.search.includes(q));

                    if (matchSeq && matchDept && matchSt && matchUser && matchQ) {
                        visible++;
                        row.style.display = isCollapsed ? 'none' : 'table-row';
                    } else {
                        row.style.display = 'none';
                    }
                });

                if (visible === 0) {
                    hdr.style.display = 'none';
                } else {
                    hdr.style.display = 'table-row';
                    const cnt = document.getElementById('cnt-' + seqId);
                    if (cnt) cnt.textContent = `(${visible} shot${visible === 1 ? '' : 's'})`;
                }
            });
        }

        async function updateShotField(seq, shot, field, value) {
            const cur = trackerData[seq]?.[shot];
            if (!cur || cur[field] === value) return;

            const res = await fetch('/api/update_shot', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({ seq, shot, field, value })
            });
            const data = await safeJson(res);
            if (!res.ok) {
                showToast(data.error || 'Permission denied', true);
                await loadAllData(false, false);
                return;
            }
            trackerData[seq][shot] = data.shot;
            if (data.mtime) lastSyncMtime = data.mtime;
            if (data.sync) { syncInfo = data.sync; updateStorageBanner(); }
            renderTable();
            if (activeDetailCtx && activeDetailCtx.seq === seq && activeDetailCtx.shot === shot && document.getElementById('shot-detail-modal').classList.contains('open')) {
                renderShotDetailModal();
            }
            showToast('Saved!');
        }

        function renderNotifications() {
            const unread = notifications.filter(n => !n.read).length;
            const badge = document.getElementById('notif-badge');
            badge.textContent = unread > 99 ? '99+' : String(unread);
            badge.className = unread > 0 ? 'notif-badge show' : 'notif-badge';

            const list = document.getElementById('notif-list');
            if (notifications.length === 0) {
                list.innerHTML = '<div style="padding:16px; color:var(--text-secondary); font-size:12px;">No notifications yet.</div>';
                return;
            }
            list.innerHTML = notifications.map(n => `
                <div class="notif-item ${n.read ? '' : 'unread'}" onclick="openNotifTarget('${escHtml(n.id)}', '${escHtml(n.seq)}', '${escHtml(n.shot)}')">
                    <div class="notif-meta">
                        <span><strong style="color:var(--accent);">${escHtml(n.from_display || n.from_user)}</strong> tagged you on <strong>${escHtml(n.seq)}/${escHtml(n.shot)}</strong></span>
                        <span>${escHtml(n.timestamp)}</span>
                    </div>
                    <div class="notif-text">${escHtml(n.preview)}</div>
                </div>
            `).join('');
        }

        function toggleNotifDropdown() {
            document.getElementById('notif-dropdown').classList.toggle('open');
        }

        async function openNotifTarget(notifId, seq, shot) {
            document.getElementById('notif-dropdown').classList.remove('open');
            await fetch('/api/notifications/mark_read', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({ id: notifId })
            });
            notifications.forEach(n => { if (n.id === notifId) n.read = true; });
            renderNotifications();
            if (trackerData[seq]?.[shot]) {
                openShotDetailModal(seq, shot, true);
            }
        }

        async function markAllNotifsRead() {
            await fetch('/api/notifications/mark_read', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({ all: true })
            });
            notifications.forEach(n => n.read = true);
            renderNotifications();
            renderTable();
        }

        function openThumbModal(seq, shot) {
            activeThumbCtx = { seq, shot };
            const d = trackerData[seq]?.[shot];
            document.getElementById('thumb-modal-title').textContent = `🖼️ Thumbnail — ${seq} / ${shot}`;
            const wrap = document.getElementById('thumb-preview-wrap');
            if (d && d.thumbnail) {
                wrap.innerHTML = `<img src="/media/thumbnails/${encodeURIComponent(d.thumbnail)}" style="max-width:100%; max-height:300px; display:block;">`;
            } else {
                wrap.innerHTML = '<span style="color:var(--text-muted); font-size:13px;">No thumbnail set. Upload an image or press Ctrl+V to paste a screenshot.</span>';
            }
            document.getElementById('thumb-actions').style.display = (hasPerm('edit_status') || hasPerm('reply_notes')) ? 'flex' : 'none';
            document.getElementById('thumb-modal').classList.add('open');
        }

        function handleThumbFileChosen(ev) {
            const file = ev.target.files?.[0];
            if (!file) return;
            const reader = new FileReader();
            reader.onload = () => uploadThumbnailDataUrl(reader.result);
            reader.readAsDataURL(file);
            ev.target.value = '';
        }

        async function uploadThumbnailDataUrl(dataUrl) {
            if (!activeThumbCtx) return;
            const res = await fetch('/api/upload_thumbnail', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({
                    seq: activeThumbCtx.seq,
                    shot: activeThumbCtx.shot,
                    image_data: dataUrl
                })
            });
            const data = await safeJson(res);
            if (!res.ok) {
                showToast(data.error || 'Thumbnail upload failed', true);
                return;
            }
            trackerData[activeThumbCtx.seq][activeThumbCtx.shot] = data.shot;
            if (data.mtime) lastSyncMtime = data.mtime;
            if (data.sync) { syncInfo = data.sync; updateStorageBanner(); }
            renderTable();
            openThumbModal(activeThumbCtx.seq, activeThumbCtx.shot);
            if (activeDetailCtx && activeDetailCtx.seq === activeThumbCtx.seq && activeDetailCtx.shot === activeThumbCtx.shot && document.getElementById('shot-detail-modal').classList.contains('open')) {
                renderShotDetailModal();
            }
            showToast('Thumbnail updated!');
        }

        function formatMentionsHtml(text) {
            const safe = escHtml(text || '');
            return safe.replace(/@([a-zA-Z0-9_.-]+)/g, '<span class="mention-chip">@$1</span>');
        }

        function renderChatFeed() {
            if (!activeDetailCtx) return;
            const feed = document.getElementById('chat-feed');
            const d = trackerData[activeDetailCtx.seq]?.[activeDetailCtx.shot];
            const msgs = (d && d.note_history) ? d.note_history : [];

            if (msgs.length === 0) {
                feed.innerHTML = '<div style="text-align:center; color:var(--text-muted); margin:auto; font-size:12px;">No notes yet. Start the conversation or paste a screenshot!</div>';
                return;
            }

            feed.innerHTML = msgs.map(m => {
                const isMine = currentUser && (m.author === currentUser.username || m.author === currentUser.display_name);
                const targetTag = m.target_user ? `<span class="chat-target">→ @${escHtml(m.target_user)}</span>` : '';
                const attHtml = m.attachment ? `
                    <div class="chat-att-wrap">
                        <img class="chat-att-img" src="/media/attachments/${encodeURIComponent(m.attachment)}"
                             onclick="openLightbox('/media/attachments/${encodeURIComponent(m.attachment)}')" alt="Attachment">
                        ${m.attachment_caption ? `<div class="chat-att-cap">${escHtml(m.attachment_caption)}</div>` : ''}
                    </div>
                ` : '';

                return `
                    <div class="chat-msg ${isMine ? 'mine' : ''}">
                        <div class="chat-msg-hdr">
                            <div>
                                <span class="chat-author">${escHtml(m.author_display || m.author)}</span>
                                ${targetTag}
                            </div>
                            <span class="chat-time">${escHtml(m.timestamp)}</span>
                        </div>
                        ${m.text ? `<div class="chat-body">${formatMentionsHtml(m.text)}</div>` : ''}
                        ${attHtml}
                    </div>
                `;
            }).join('');

            feed.scrollTop = feed.scrollHeight;
        }

        function insertAtSymbol() {
            const ta = document.getElementById('chat-input');
            ta.focus();
            const pos = ta.selectionStart || ta.value.length;
            const before = ta.value.slice(0, pos);
            const after = ta.value.slice(pos);
            const needsSpace = before.length > 0 && !before.endsWith(' ') && !before.endsWith('\n');
            ta.value = before + (needsSpace ? ' @' : '@') + after;
            const newPos = before.length + (needsSpace ? 2 : 1);
            ta.setSelectionRange(newPos, newPos);
            checkMentionAutocomplete();
        }

        function checkMentionAutocomplete() {
            const ta = document.getElementById('chat-input');
            const popup = document.getElementById('mention-popup');
            const pos = ta.selectionStart || 0;
            const textBefore = ta.value.slice(0, pos);
            const m = textBefore.match(/(?:^|\s)@([a-zA-Z0-9_.-]*)$/);
            if (!m) { popup.classList.remove('open'); return; }
            const query = m[1].toLowerCase();
            const matches = visibleUsers.filter(u =>
                u.username.toLowerCase().includes(query) ||
                (u.display_name || '').toLowerCase().includes(query)
            );
            if (matches.length === 0) { popup.classList.remove('open'); return; }
            popup.innerHTML = matches.map(u => `
                <div class="mention-opt" onmousedown="pickMention('${escHtml(u.username)}')">
                    <strong>@${escHtml(u.username)}</strong>
                    <span style="color:var(--text-secondary);">${escHtml(u.display_name || '')}</span>
                </div>
            `).join('');
            popup.classList.add('open');
        }

        function pickMention(username) {
            const ta = document.getElementById('chat-input');
            const pos = ta.selectionStart || ta.value.length;
            const before = ta.value.slice(0, pos);
            const after = ta.value.slice(pos);
            const replaced = before.replace(/@([a-zA-Z0-9_.-]*)$/, `@${username} `);
            ta.value = replaced + after;
            ta.focus();
            ta.setSelectionRange(replaced.length, replaced.length);
            document.getElementById('mention-popup').classList.remove('open');
        }

        function handleChatFileChosen(ev) {
            const file = ev.target.files?.[0];
            if (!file) return;
            const reader = new FileReader();
            reader.onload = () => setPendingAttachment(reader.result);
            reader.readAsDataURL(file);
            ev.target.value = '';
        }

        function setPendingAttachment(dataUrl) {
            pendingAttachmentDataUrl = dataUrl;
            document.getElementById('pending-att-thumb').src = dataUrl;
            document.getElementById('pending-att-bar').classList.add('show');
        }

        function clearPendingAttachment() {
            pendingAttachmentDataUrl = '';
            document.getElementById('pending-att-thumb').src = '';
            document.getElementById('pending-att-caption').value = '';
            document.getElementById('pending-att-bar').classList.remove('show');
        }

        async function sendChatMessage() {
            if (!activeDetailCtx) return;
            const text = document.getElementById('chat-input').value.trim();
            const targetUser = document.getElementById('chat-target-user').value;
            const caption = document.getElementById('pending-att-caption').value.trim();

            if (!text && !pendingAttachmentDataUrl) {
                showToast('Write a message or attach an image first', true);
                return;
            }

            const res = await fetch('/api/add_comment', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({
                    seq: activeDetailCtx.seq,
                    shot: activeDetailCtx.shot,
                    text,
                    target_user: targetUser,
                    attachment_data: pendingAttachmentDataUrl,
                    attachment_caption: caption
                })
            });
            const data = await safeJson(res);
            if (!res.ok) {
                showToast(data.error || 'Could not send comment', true);
                return;
            }

            trackerData[activeDetailCtx.seq][activeDetailCtx.shot] = data.shot;
            if (data.mtime) lastSyncMtime = data.mtime;
            if (data.sync) { syncInfo = data.sync; updateStorageBanner(); }
            markShotNotesRead(activeDetailCtx.seq, activeDetailCtx.shot, data.shot);
            document.getElementById('chat-input').value = '';
            clearPendingAttachment();
            renderShotDetailModal();
            renderTable();
            showToast('Comment posted!');
        }

        function openAnnotatorModal() {
            if (!pendingAttachmentDataUrl) return;
            const canvas = document.getElementById('annot-canvas');
            const ctx = canvas.getContext('2d');
            const img = new Image();
            img.onload = () => {
                const maxW = 1400, maxH = 900;
                let w = img.naturalWidth, h = img.naturalHeight;
                const ratio = Math.min(1, maxW / w, maxH / h);
                canvas.width = Math.round(w * ratio);
                canvas.height = Math.round(h * ratio);
                ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
                annotBaseImg = img;
                annotHistory = [ctx.getImageData(0, 0, canvas.width, canvas.height)];
                document.getElementById('annot-modal').classList.add('open');
            };
            img.src = pendingAttachmentDataUrl;
        }

        function setAnnotTool(tool) {
            annotTool = tool;
            document.querySelectorAll('.annot-tool-btn').forEach(b => b.classList.remove('active'));
            document.getElementById('tool-' + tool).classList.add('active');
            document.getElementById('annot-text-input').style.display = (tool === 'text') ? 'inline-block' : 'none';
            if (tool === 'text') document.getElementById('annot-text-input').focus();
        }

        function setAnnotColor(hex, el) {
            annotColor = hex;
            document.querySelectorAll('.color-dot').forEach(d => d.classList.remove('active'));
            el.classList.add('active');
        }

        function getCanvasPoint(ev) {
            const canvas = document.getElementById('annot-canvas');
            const rect = canvas.getBoundingClientRect();
            return {
                x: (ev.clientX - rect.left) * (canvas.width / rect.width),
                y: (ev.clientY - rect.top) * (canvas.height / rect.height)
            };
        }

        function drawArrowOnCtx(ctx, fromX, fromY, toX, toY, size, color) {
            const headLen = Math.max(14, size * 4);
            const angle = Math.atan2(toY - fromY, toX - fromX);
            ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineWidth = size; ctx.lineCap = 'round';
            ctx.beginPath(); ctx.moveTo(fromX, fromY); ctx.lineTo(toX, toY); ctx.stroke();
            ctx.beginPath();
            ctx.moveTo(toX, toY);
            ctx.lineTo(toX - headLen * Math.cos(angle - Math.PI / 6), toY - headLen * Math.sin(angle - Math.PI / 6));
            ctx.lineTo(toX - headLen * Math.cos(angle + Math.PI / 6), toY - headLen * Math.sin(angle + Math.PI / 6));
            ctx.closePath(); ctx.fill();
        }

        function stampTextOnCtx(ctx, x, y, text, size, color) {
            const fontSize = Math.max(16, size * 4 + 6);
            ctx.font = `bold ${fontSize}px "Segoe UI", sans-serif`;
            const metrics = ctx.measureText(text);
            const padX = 8, padY = 5;
            const boxW = metrics.width + padX * 2;
            const boxH = fontSize + padY * 2;
            ctx.fillStyle = 'rgba(10, 12, 18, 0.78)';
            ctx.fillRect(x - padX, y - fontSize - padY + 4, boxW, boxH);
            ctx.strokeStyle = color; ctx.lineWidth = 2;
            ctx.strokeRect(x - padX, y - fontSize - padY + 4, boxW, boxH);
            ctx.fillStyle = color;
            ctx.fillText(text, x, y);
        }

        function undoAnnotation() {
            if (annotHistory.length <= 1) return;
            annotHistory.pop();
            document.getElementById('annot-canvas').getContext('2d').putImageData(annotHistory[annotHistory.length - 1], 0, 0);
        }

        function resetAnnotationCanvas() {
            if (!annotBaseImg) return;
            const canvas = document.getElementById('annot-canvas');
            const ctx = canvas.getContext('2d');
            ctx.drawImage(annotBaseImg, 0, 0, canvas.width, canvas.height);
            annotHistory = [ctx.getImageData(0, 0, canvas.width, canvas.height)];
        }

        function applyAnnotation() {
            setPendingAttachment(document.getElementById('annot-canvas').toDataURL('image/png'));
            closeModal('annot-modal');
            showToast('Annotation applied!');
        }

        function openLightbox(url) {
            document.getElementById('lightbox-img').src = url;
            document.getElementById('lightbox-modal').classList.add('open');
        }

        function openLoginModal(force = false) {
            document.getElementById('login-username-input').value = '';
            document.getElementById('login-pin-input').value = '';
            document.getElementById('login-error').style.display = 'none';
            document.getElementById('btn-close-login').style.display = (force && !currentUser) ? 'none' : 'inline-flex';
            const modeTxt = storageState.mode === 'gdrive_link'
                ? `☁️ Connected to Google Drive (${storageState.folder_name || 'Cloud'})`
                : `💾 Connected to Local Drive (.projectconfig/)`;
            document.getElementById('login-storage-note').textContent = modeTxt;
            document.getElementById('login-modal').classList.add('open');
            setTimeout(() => document.getElementById('login-username-input').focus(), 50);
        }

        async function submitLogin() {
            const username = document.getElementById('login-username-input').value.trim();
            const pin = document.getElementById('login-pin-input').value;
            const errEl = document.getElementById('login-error');
            const btn = document.getElementById('btn-login-submit');
            errEl.style.display = 'none';

            if (!username) {
                errEl.textContent = 'Please enter your username.';
                errEl.style.display = 'block';
                return;
            }

            btn.disabled = true;
            btn.textContent = 'Signing in...';
            try {
                const res = await fetch('/api/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ username, pin })
                });
                const data = await safeJson(res);
                if (!res.ok) {
                    errEl.textContent = data.error || 'Invalid username or PIN';
                    errEl.style.display = 'block';
                    return;
                }
                authToken = data.token;
                localStorage.setItem('jarvis_tracker_token', authToken);
                currentUser = data.user;
                updateTopbarUser();
                closeModal('login-modal');
                await loadAllData(false, false);
                startLiveSyncPolling();
                showToast(`Logged in as ${currentUser.display_name || currentUser.username}`);
            } catch (e) {
                errEl.textContent = String(e);
                errEl.style.display = 'block';
            } finally {
                btn.disabled = false;
                btn.textContent = 'Login';
            }
        }

        async function openAdminModal() {
            if (!currentUser || !currentUser.is_admin) return;
            document.getElementById('admin-storage-summary').textContent =
                storageState.mode === 'gdrive_link'
                    ? `☁️ Google Drive (${storageState.folder_name || 'Cloud'}) — Ready to share Project Key`
                    : `💾 Local Drive (.projectconfig/)`;
            resetAdminUserForm();
            document.getElementById('admin-modal').classList.add('open');
            await loadAdminUsers();
        }

        async function loadAdminUsers() {
            const res = await fetch('/api/admin/users', { headers: apiHeaders() });
            if (!res.ok) return;
            const data = await safeJson(res);
            adminUsersFull = data.users || [];
            adminSyncKey = data.sync_key || '';
            const keyBtn = document.getElementById('btn-copy-project-key');
            if (keyBtn) keyBtn.style.display = adminSyncKey ? 'inline-flex' : 'none';
            renderAdminUsersList();
        }

        const PERM_LABELS = {
            can_sync: '🔄 Sync Access',
            see_other_shots: 'See Other Shots',
            read_note_history: 'Note History',
            edit_frame_range: 'Frame Range',
            set_due_dates: 'Due Dates',
            assign_tasks: 'Assign Tasks',
            edit_status: 'Update Status',
            reply_notes: 'Reply Notes',
        };

        function renderAdminUsersList() {
            const wrap = document.getElementById('admin-users-list');
            wrap.innerHTML = adminUsersFull.map(u => {
                const chips = Object.keys(PERM_LABELS).map(k => {
                    const on = u.is_admin || (u.permissions && u.permissions[k]);
                    const extra = (k === 'can_sync' && on) ? 'sync-on' : '';
                    return `<span class="perm-chip ${on ? extra : 'off'}">${PERM_LABELS[k]}</span>`;
                }).join('');

                let syncScopeHtml = '';
                if (!u.is_admin && u.permissions && u.permissions.can_sync) {
                    const parts = [
                        ...(u.sync_folders || []),
                        ...(u.sync_keywords || []).map(k => `🔑${k}`)
                    ];
                    const txt = parts.length ? parts.join(', ') : 'All Shot Folders';
                    syncScopeHtml = `<div style="margin-top:6px; font-size:11px; color:#5eead4;">📁 Sync Scope: <span style="color:#cbd5e1;">${escHtml(txt)}</span></div>`;
                }

                return `
                    <div class="user-card">
                        <div class="user-card-top">
                            <div>
                                <strong>${escHtml(u.display_name || u.username)}</strong>
                                <span style="color:var(--text-muted); font-size:12px;">@${escHtml(u.username)}</span>
                                <span class="role-tag ${u.is_admin ? 'admin' : ''}" style="margin-left:6px;">${u.is_admin ? 'ADMIN' : escHtml(u.role || 'FX')}</span>
                            </div>
                            <div style="display:flex; gap:6px;">
                                <button class="btn btn-sm" onclick="editAdminUser('${escHtml(u.username)}')">Edit</button>
                                ${u.username !== currentUser.username ? `<button class="btn btn-danger btn-sm" onclick="deleteAdminUser('${escHtml(u.username)}')">Del</button>` : ''}
                            </div>
                        </div>
                        <div class="perm-chips">${chips}</div>
                        ${syncScopeHtml}
                    </div>
                `;
            }).join('');
        }

        function setAllSyncFolders(checked) {
            document.querySelectorAll('.adm-sync-folder-chk').forEach(cb => {
                if (!cb.disabled) cb.checked = checked;
            });
        }

        function resetAdminUserForm() {
            document.getElementById('adm-mode').value = 'create';
            document.getElementById('admin-form-title').textContent = 'Create New User';
            const uInp = document.getElementById('adm-username');
            uInp.value = ''; uInp.disabled = false;
            document.getElementById('adm-display').value = '';
            document.getElementById('adm-role').value = 'FX';
            document.getElementById('adm-pin').value = '';
            document.getElementById('adm-is-admin').checked = false;
            document.getElementById('perm-can_sync').checked = true;
            document.getElementById('perm-see_other_shots').checked = false;
            document.getElementById('perm-read_note_history').checked = true;
            document.getElementById('perm-edit_frame_range').checked = false;
            document.getElementById('perm-set_due_dates').checked = false;
            document.getElementById('perm-assign_tasks').checked = false;
            document.getElementById('perm-edit_status').checked = false;
            document.getElementById('perm-reply_notes').checked = true;
            document.querySelectorAll('.adm-sync-folder-chk').forEach(cb => cb.checked = false);
            document.getElementById('adm-sync-keywords').value = '';
            document.getElementById('admin-form-error').style.display = 'none';
            toggleAdminPermCheckboxes();
        }

        function editAdminUser(username) {
            const u = adminUsersFull.find(x => x.username === username);
            if (!u) return;
            document.getElementById('adm-mode').value = 'edit';
            document.getElementById('admin-form-title').textContent = `Edit User: ${u.username}`;
            const uInp = document.getElementById('adm-username');
            uInp.value = u.username; uInp.disabled = true;
            document.getElementById('adm-display').value = u.display_name || u.username;
            const roleSel = document.getElementById('adm-role');
            if ([...roleSel.options].some(o => o.value === u.role)) roleSel.value = u.role;
            document.getElementById('adm-pin').value = '';
            document.getElementById('adm-is-admin').checked = !!u.is_admin;
            document.getElementById('admin-form-error').style.display = 'none';
            Object.keys(PERM_LABELS).forEach(k => {
                document.getElementById('perm-' + k).checked = u.is_admin || !!(u.permissions && u.permissions[k]);
            });
            const userFolders = new Set((u.sync_folders || []).map(f => f.toLowerCase()));
            document.querySelectorAll('.adm-sync-folder-chk').forEach(cb => {
                cb.checked = userFolders.has(cb.value.toLowerCase());
            });
            document.getElementById('adm-sync-keywords').value = (u.sync_keywords || []).join(', ');
            toggleAdminPermCheckboxes();
        }

        function toggleAdminPermCheckboxes() {
            const isAdm = document.getElementById('adm-is-admin').checked;
            Object.keys(PERM_LABELS).forEach(k => {
                const el = document.getElementById('perm-' + k);
                if (isAdm) el.checked = true;
                el.disabled = isAdm;
            });
            const canSync = !isAdm && document.getElementById('perm-can_sync').checked;
            const box = document.getElementById('adm-sync-folders-box');
            if (box) box.style.display = canSync ? 'block' : 'none';
        }

        async function saveAdminUser() {
            const errEl = document.getElementById('admin-form-error');
            const btn = document.getElementById('btn-save-user');
            errEl.style.display = 'none';

            const username = document.getElementById('adm-username').value.trim();
            if (!username) {
                errEl.textContent = 'Username is required.';
                errEl.style.display = 'block';
                return;
            }
            const is_admin = document.getElementById('adm-is-admin').checked;
            const permissions = {};
            Object.keys(PERM_LABELS).forEach(k => {
                permissions[k] = is_admin ? true : document.getElementById('perm-' + k).checked;
            });

            const sync_folders = is_admin
                ? []
                : [...document.querySelectorAll('.adm-sync-folder-chk:checked')].map(cb => cb.value);
            const sync_keywords = is_admin
                ? []
                : document.getElementById('adm-sync-keywords').value
                    .split(',')
                    .map(s => s.trim())
                    .filter(Boolean);

            const payload = {
                mode: document.getElementById('adm-mode').value,
                username,
                display_name: document.getElementById('adm-display').value.trim() || username,
                role: document.getElementById('adm-role').value.trim() || 'FX',
                pin: document.getElementById('adm-pin').value,
                is_admin,
                permissions,
                sync_folders,
                sync_keywords,
            };

            btn.disabled = true;
            btn.textContent = 'Saving...';
            try {
                const res = await fetch('/api/admin/save_user', {
                    method: 'POST',
                    headers: apiHeaders(),
                    body: JSON.stringify(payload)
                });
                const data = await safeJson(res);
                if (!res.ok) {
                    errEl.textContent = data.error || 'Failed to save user';
                    errEl.style.display = 'block';
                    showToast(data.error || 'Failed to save user', true);
                    return;
                }
                adminUsersFull = data.users || [];
                visibleUsers = adminUsersFull.map(u => ({
                    username: u.username,
                    display_name: u.display_name,
                    role: u.role
                }));
                if (data.sync) { syncInfo = data.sync; updateStorageBanner(); }
                renderAdminUsersList();
                populateFilterDropdowns();
                renderTable();
                resetAdminUserForm();
                showToast(`Saved user: ${username}`);
            } catch (e) {
                errEl.textContent = String(e);
                errEl.style.display = 'block';
                showToast('Error saving user', true);
            } finally {
                btn.disabled = false;
                btn.textContent = '💾 Save User';
            }
        }

        async function deleteAdminUser(username) {
            if (!confirm(`Delete user "${username}"?`)) return;
            const res = await fetch('/api/admin/delete_user', {
                method: 'POST',
                headers: apiHeaders(),
                body: JSON.stringify({ username })
            });
            const data = await safeJson(res);
            if (!res.ok) {
                showToast(data.error || 'Could not delete user', true);
                return;
            }
            adminUsersFull = data.users || [];
            visibleUsers = adminUsersFull.map(u => ({
                username: u.username,
                display_name: u.display_name,
                role: u.role
            }));
            if (data.sync) { syncInfo = data.sync; updateStorageBanner(); }
            renderAdminUsersList();
            populateFilterDropdowns();
            renderTable();
            showToast(`Deleted user: ${username}`);
        }

        function closeModal(id) {
            document.getElementById(id).classList.remove('open');
        }

        document.getElementById('chat-input').addEventListener('input', checkMentionAutocomplete);
        document.getElementById('chat-input').addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                sendChatMessage();
            } else if (e.key === 'Escape') {
                document.getElementById('mention-popup').classList.remove('open');
            }
        });

        window.addEventListener('paste', (e) => {
            const items = e.clipboardData?.items || [];
            for (const item of items) {
                if (item.type && item.type.startsWith('image/')) {
                    const blob = item.getAsFile();
                    if (!blob) continue;
                    const reader = new FileReader();
                    if (document.getElementById('thumb-modal').classList.contains('open') && (hasPerm('edit_status') || hasPerm('reply_notes'))) {
                        reader.onload = () => uploadThumbnailDataUrl(reader.result);
                        reader.readAsDataURL(blob);
                    } else if (document.getElementById('shot-detail-modal').classList.contains('open') && hasPerm('reply_notes')) {
                        reader.onload = () => {
                            setPendingAttachment(reader.result);
                            showToast('Screenshot attached! Click Annotate to draw/add text.');
                        };
                        reader.readAsDataURL(blob);
                    }
                    break;
                }
            }
        });

        window.addEventListener('click', (e) => {
            if (!e.target.closest('.notif-wrap')) {
                document.getElementById('notif-dropdown').classList.remove('open');
            }
        });

        const annotCanvas = document.getElementById('annot-canvas');
        annotCanvas.addEventListener('mousedown', (e) => {
            const pt = getCanvasPoint(e);
            const ctx = annotCanvas.getContext('2d');
            const size = Number(document.getElementById('annot-size').value);

            if (annotTool === 'text') {
                let txt = document.getElementById('annot-text-input').value.trim();
                if (!txt) txt = (prompt('Enter annotation text:') || '').trim();
                if (txt) {
                    stampTextOnCtx(ctx, pt.x, pt.y, txt, size, annotColor);
                    annotHistory.push(ctx.getImageData(0, 0, annotCanvas.width, annotCanvas.height));
                    if (annotHistory.length > 25) annotHistory.shift();
                    document.getElementById('annot-text-input').value = '';
                }
                return;
            }

            isDrawing = true;
            startPt = pt;
            preStrokeSnapshot = ctx.getImageData(0, 0, annotCanvas.width, annotCanvas.height);

            if (annotTool === 'pen') {
                ctx.strokeStyle = annotColor; ctx.lineWidth = size; ctx.lineCap = 'round'; ctx.lineJoin = 'round';
                ctx.beginPath(); ctx.moveTo(pt.x, pt.y);
            }
        });

        annotCanvas.addEventListener('mousemove', (e) => {
            if (!isDrawing) return;
            const pt = getCanvasPoint(e);
            const ctx = annotCanvas.getContext('2d');
            const size = Number(document.getElementById('annot-size').value);

            if (annotTool === 'pen') {
                ctx.lineTo(pt.x, pt.y); ctx.stroke();
            } else if (annotTool === 'arrow' && preStrokeSnapshot) {
                ctx.putImageData(preStrokeSnapshot, 0, 0);
                drawArrowOnCtx(ctx, startPt.x, startPt.y, pt.x, pt.y, size, annotColor);
            }
        });

        window.addEventListener('mouseup', () => {
            if (!isDrawing) return;
            isDrawing = false;
            const ctx = annotCanvas.getContext('2d');
            annotHistory.push(ctx.getImageData(0, 0, annotCanvas.width, annotCanvas.height));
            if (annotHistory.length > 25) annotHistory.shift();
            preStrokeSnapshot = null;
        });

        bootstrap();
    </script>
</body>
</html>
"""


class TrackerHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _get_sync_snapshot(self):
        with CACHE_LOCK:
            return dict(SYNC_STATUS)

    def _get_auth_user(self):
        token = (self.headers.get("X-Auth-Token") or "").strip()
        if not token or token not in SESSIONS:
            return None
        username = SESSIONS[token]
        db = load_users_db()
        return db["users"].get(username)

    def _sanitize_user(self, u):
        return {
            "username": u["username"],
            "display_name": u.get("display_name", u["username"]),
            "role": u.get("role", "FX"),
            "is_admin": bool(u.get("is_admin", False)),
            "has_pin": bool(u.get("pin_hash")),
            "permissions": dict(ADMIN_PERMISSIONS if u.get("is_admin") else u.get("permissions", DEFAULT_PERMISSIONS)),
            "sync_folders": list(u.get("sync_folders", [])),
            "sync_keywords": list(u.get("sync_keywords", [])),
        }

    def _get_sanitized_admin_users(self, db):
        return [
            self._sanitize_user(u)
            for u in sorted(db["users"].values(), key=lambda x: (not x.get("is_admin", False), x["username"].lower()))
        ]

    def _serve_media(self, subfolder, raw_name):
        safe_name = os.path.basename(raw_name.split("?")[0])
        cfg = load_storage_config()
        ensure_local_dirs()

        if cfg["mode"] == "gdrive_link":
            cache_p = os.path.join(CLOUD_CACHE_DIR, subfolder, safe_name)
            if not os.path.isfile(cache_p):
                try:
                    res = cloud_request("get_media", {"subfolder": subfolder, "filename": safe_name})
                    raw_bytes = base64.b64decode(res["base64_data"])
                    with open(cache_p, "wb") as f:
                        f.write(raw_bytes)
                except Exception:
                    self.send_error(404, "Cloud media not found")
                    return
            full_p = cache_p
        else:
            full_p = os.path.join(LOCAL_CONFIG_DIR, subfolder, safe_name)
            if not os.path.isfile(full_p):
                self.send_error(404, "Media not found")
                return

        mime, _ = mimetypes.guess_type(full_p)
        with open(full_p, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            self._handle_get()
        except Exception as e:
            print(f"[GET Error] {self.path}: {e}")
            self._send_json(500, {"error": str(e)})

    def _handle_get(self):
        path_only = self.path.split("?")[0]
        force_sync = "force=1" in self.path

        if path_only == "/":
            body = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path_only == "/api/status":
            cfg = load_storage_config()
            self._send_json(200, {
                "project_name": os.path.basename(os.path.abspath(PROJECT_DIR)),
                "storage": cfg,
                "sync": self._get_sync_snapshot(),
            })
            return

        if path_only == "/api/studio_info":
            user = self._get_auth_user()
            if not user:
                self._send_json(401, {"error": "Unauthorized"})
                return
            scfg = studio_config.load_studio_config()
            is_adm = bool(user.get("is_admin"))
            skey = ""
            if is_adm and scfg.get("configured"):
                skey = scfg.get("studio_key") or studio_config.encode_studio_key(
                    scfg.get("studio_id", ""),
                    scfg.get("studio_name", ""),
                    scfg.get("webapp_url", ""),
                    scfg.get("gdrive_folder_id") or scfg.get("gdrive_folder_link", ""),
                )
            self._send_json(200, {
                "configured": bool(scfg.get("configured")),
                "studio_id": scfg.get("studio_id", ""),
                "studio_name": scfg.get("studio_name", ""),
                "studio_key": skey,
            })
            return

        if path_only == "/api/sync_access":
            ensure_cache_loaded()
            with CACHE_LOCK:
                manifest = build_sync_access_manifest(MEM_STORE["tracker"], MEM_STORE["users"])
            self._send_json(200, manifest)
            return

        if path_only.startswith("/media/thumbnails/"):
            self._serve_media("thumbnails", path_only[len("/media/thumbnails/"):])
            return

        if path_only.startswith("/media/attachments/"):
            self._serve_media("attachments", path_only[len("/media/attachments/"):])
            return

        if path_only == "/api/me":
            user = self._get_auth_user()
            if not user:
                self._send_json(401, {"error": "Unauthorized"})
                return
            persist_shared_session(user, notify_sync=False)
            self._send_json(200, {"user": self._sanitize_user(user)})
            return

        if path_only == "/api/sync_state":
            user = self._get_auth_user()
            if not user:
                self._send_json(401, {"error": "Unauthorized"})
                return
            with CACHE_LOCK:
                mt = MEM_STORE["tracker_mtime"]
            self._send_json(200, {"mtime": mt, "sync": self._get_sync_snapshot()})
            return

        if path_only == "/api/bootstrap_data":
            user = self._get_auth_user()
            if not user:
                self._send_json(401, {"error": "Please log in first"})
                return

            if force_sync:
                sync_from_store(force=True)

            is_admin = bool(user.get("is_admin"))
            perms = ADMIN_PERMISSIONS if is_admin else user.get("permissions", DEFAULT_PERMISSIONS)
            can_see_others = is_admin or perms.get("see_other_shots", False)
            can_read_history = is_admin or perms.get("read_note_history", True)

            full_data, mtime = load_merged_tracker_data()
            filtered_out = {}
            for seq, shots in full_data.items():
                seq_bucket = {}
                for shot, rec in shots.items():
                    if not can_see_others and not is_user_assigned_to_shot(rec, user["username"]):
                        continue
                    shot_copy = dict(rec)
                    if not can_read_history:
                        shot_copy["note_history"] = []
                    seq_bucket[shot] = shot_copy
                if seq_bucket:
                    filtered_out[seq] = seq_bucket

            db = load_users_db()
            if is_admin or perms.get("see_other_shots", False) or perms.get("assign_tasks", False):
                users_list = [
                    {
                        "username": u["username"],
                        "display_name": u.get("display_name", u["username"]),
                        "role": u.get("role", "FX"),
                    }
                    for u in sorted(db["users"].values(), key=lambda x: x["username"].lower())
                ]
            else:
                co_artists = {user["username"].lower()}
                for seq_shots in filtered_out.values():
                    for rec in seq_shots.values():
                        for a in rec.get("assignments", []):
                            co_artists.add((a.get("artist") or "").lower())
                users_list = [
                    {
                        "username": u["username"],
                        "display_name": u.get("display_name", u["username"]),
                        "role": u.get("role", "FX"),
                    }
                    for u in sorted(db["users"].values(), key=lambda x: x["username"].lower())
                    if u["username"].lower() in co_artists
                ]

            notifs = load_notifications_db().get(user["username"], [])
            self._send_json(200, {
                "shots": filtered_out,
                "users": users_list,
                "notifications": notifs,
                "mtime": mtime,
                "storage": load_storage_config(),
                "sync": self._get_sync_snapshot(),
            })
            return

        if path_only == "/api/admin/users":
            user = self._get_auth_user()
            if not user or not user.get("is_admin"):
                self._send_json(403, {"error": "Admin access required"})
                return
            db = load_users_db()
            cfg = load_storage_config()
            sync_key = (
                encode_sync_key(cfg.get("webapp_url", ""), cfg.get("gdrive_folder_link", ""))
                if cfg.get("mode") == "gdrive_link"
                else ""
            )
            self._send_json(200, {
                "users": self._get_sanitized_admin_users(db),
                "sync_key": sync_key,
            })
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        try:
            self._handle_post()
        except Exception as e:
            print(f"[POST Error] {self.path}: {e}")
            self._send_json(500, {"error": str(e)})

    def _handle_post(self):
        if self.path == "/api/configure_storage":
            payload = self._read_json_body()
            mode = (payload.get("mode") or "local").strip().lower()
            sync_key_in = (payload.get("sync_key") or "").strip()
            webapp_url = (payload.get("webapp_url") or "").strip()
            folder_link = (payload.get("gdrive_folder_link") or "").strip()

            if mode == "gdrive_link":
                candidate_key = sync_key_in or (webapp_url if webapp_url.startswith("JPIPE-") else "")
                if candidate_key.startswith("JPIPE-"):
                    try:
                        webapp_url, folder_link = decode_sync_key(candidate_key)
                    except ValueError as e:
                        self._send_json(400, {"error": str(e)})
                        return
                elif sync_key_in and not webapp_url:
                    webapp_url = sync_key_in

                if not webapp_url:
                    self._send_json(400, {"error": "Paste your Project Sync Key (JPIPE-...) or Web App URL."})
                    return
                if "drive.google.com" in webapp_url.lower():
                    self._send_json(400, {
                        "error": (
                            "That is a Google Drive folder link, not a Project Sync Key.\n"
                            "Paste the 'JPIPE-...' key from your Admin, or expand 'Admin First-Time Setup' below to enter both links."
                        )
                    })
                    return
                if not webapp_url.lower().startswith("https://"):
                    self._send_json(400, {"error": "Invalid key or URL. Paste a 'JPIPE-...' key or an https:// Web App URL."})
                    return

                ping = cloud_request("ping", webapp_url=webapp_url, folder_link=folder_link)
                cfg = save_storage_config(
                    "gdrive_link",
                    webapp_url=webapp_url,
                    gdrive_folder_link=folder_link,
                    folder_name=ping.get("folder_name", ""),
                )
                ensure_local_dirs()
                with CACHE_LOCK:
                    MEM_STORE["loaded"] = False
                    MEM_STORE["bundle_supported"] = True
                SESSIONS.clear()
                sync_from_store(force=True)
                self._send_json(200, {
                    "loaded_existing": bool(ping.get("loaded_existing")),
                    "storage": cfg,
                })
                return

            ensure_local_dirs()
            loaded_existing = (
                os.path.isfile(os.path.join(LOCAL_CONFIG_DIR, "tracker_users.json"))
                or os.path.isfile(os.path.join(LOCAL_CONFIG_DIR, "tracker.json"))
            )
            cfg = save_storage_config("local")
            with CACHE_LOCK:
                MEM_STORE["loaded"] = False
            SESSIONS.clear()
            sync_from_store(force=True)
            self._send_json(200, {"loaded_existing": loaded_existing, "storage": cfg})
            return

        if self.path == "/api/login":
            payload = self._read_json_body()
            raw_username = (payload.get("username") or "").strip()
            pin = payload.get("pin") or ""

            db = load_users_db()
            matched_key = next((k for k in db["users"].keys() if k.lower() == raw_username.lower()), None)
            if not matched_key:
                self._send_json(401, {"error": "Invalid username or PIN"})
                return

            user = db["users"][matched_key]
            stored_hash = user.get("pin_hash") or ""
            if stored_hash and hash_pin(pin) != stored_hash:
                self._send_json(401, {"error": "Invalid username or PIN"})
                return

            token = secrets.token_hex(24)
            SESSIONS[token] = matched_key
            # Share active login & access info with Sync Manager and Render Manager
            persist_shared_session(user, notify_sync=True)
            self._send_json(200, {"token": token, "user": self._sanitize_user(user)})
            return

        if self.path == "/api/studio/auto_login":
            scfg = studio_config.load_studio_config()
            if not scfg.get("configured"):
                uname = _get_standalone_username()
                matched_key, user = _ensure_standalone_local_user(uname)
                token = secrets.token_hex(24)
                SESSIONS[token] = matched_key
                persist_shared_session(user, notify_sync=False)
                self._send_json(200, {"token": token, "user": self._sanitize_user(user), "standalone": True})
                return
            if not scfg.get("session_valid"):
                self._send_json(401, {"error": "No active studio session"})
                return
            uname = (scfg.get("username") or "").strip()
            if not uname:
                self._send_json(401, {"error": "No studio username"})
                return
            db = load_users_db()
            matched_key = next((k for k in db["users"].keys() if k.lower() == uname.lower()), None)
            if not matched_key:
                self._send_json(401, {"error": "User not found in studio"})
                return
            user = db["users"][matched_key]
            token = secrets.token_hex(24)
            SESSIONS[token] = matched_key
            persist_shared_session(user, notify_sync=True)
            self._send_json(200, {"token": token, "user": self._sanitize_user(user)})
            return

        user = self._get_auth_user()
        if not user:
            self._send_json(401, {"error": "Unauthorized"})
            return

        is_admin = bool(user.get("is_admin"))
        perms = ADMIN_PERMISSIONS if is_admin else user.get("permissions", DEFAULT_PERMISSIONS)

        if self.path == "/api/apply_sync_filter":
            if not is_admin and not perms.get("can_sync", False):
                self._send_json(403, {"error": "Sync Access permission required from Admin."})
                return
            payload = self._read_json_body()
            sync_all = bool(payload.get("sync_all", False)) and is_admin
            u_folders = [] if is_admin else list(user.get("sync_folders", []))
            u_keywords = [] if is_admin else list(user.get("sync_keywords", []))

            count, shot_list = write_syncthing_ignore_for_user(
                user["username"],
                is_admin,
                sync_all=sync_all,
                sync_folders=u_folders,
                sync_keywords=u_keywords,
            )
            persist_shared_session(user, notify_sync=True)
            if sync_all:
                msg = f"Sync scope unlocked for all {count} project shots (Admin)."
            elif count == 0:
                msg = f"Sync scope updated: 0 shots assigned to @{user['username']}."
            else:
                scope = ", ".join(u_folders + u_keywords) if (u_folders or u_keywords) else "All Shot Folders"
                msg = f"Sync scope locked to {count} assigned shot(s) [{scope}]."
            self._send_json(200, {"status": "ok", "count": count, "shots": shot_list, "message": msg})
            return

        if self.path == "/api/update_assignments":
            payload = self._read_json_body()
            seq = payload.get("seq")
            shot = payload.get("shot")
            incoming = payload.get("assignments")
            if not isinstance(incoming, list):
                self._send_json(400, {"error": "Assignments list required"})
                return

            can_assign = is_admin or perms.get("assign_tasks", False)
            can_edit_own = is_admin or perms.get("edit_status", False)
            if not can_assign and not can_edit_own:
                self._send_json(403, {"error": "Permission denied"})
                return

            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            newly_assigned = []

            def _apply(rec):
                nonlocal newly_assigned
                old_list = list(rec.get("assignments", []))
                old_map = {(a["department"].lower(), a["artist"].lower()): a for a in old_list}
                old_artists = {(a.get("artist") or "").lower() for a in old_list}

                if can_assign:
                    cleaned = normalize_assignments(incoming)
                    new_map = {(a["department"].lower(), a["artist"].lower()): a for a in cleaned}

                    for key, a in new_map.items():
                        if key not in old_map:
                            append_activity(rec, user, "ASSIGN", f"Assigned {a['department']} task to @{a['artist']} ({a['status']})")
                            if a["artist"].lower() not in old_artists:
                                newly_assigned.append(a["artist"])
                        elif old_map[key].get("status") != a.get("status"):
                            append_activity(
                                rec, user, "STATUS",
                                f"{a['department']} (@{a['artist']}) status: {old_map[key].get('status')} → {a.get('status')}"
                            )

                    for key, old_a in old_map.items():
                        if key not in new_map:
                            append_activity(rec, user, "ASSIGN", f"Removed {old_a['department']} assignment from @{old_a['artist']}")

                    rec["assignments"] = cleaned
                else:
                    if not is_user_assigned_to_shot(rec, user["username"]):
                        return "You can only update shots assigned to you"
                    status_by_id = {
                        (a.get("id") or ""): a.get("status")
                        for a in incoming if isinstance(a, dict)
                    }
                    for a in rec.get("assignments", []):
                        if (a.get("artist") or "").lower() == user["username"].lower():
                            new_st = status_by_id.get(a.get("id"))
                            if new_st and str(new_st).strip() != a.get("status"):
                                old_st = a.get("status")
                                a["status"] = str(new_st).strip()
                                append_activity(
                                    rec, user, "STATUS",
                                    f"{a['department']} (@{a['artist']}) status: {old_st} → {a['status']}"
                                )

                rec["updated_at"] = now_str
                rec["updated_by"] = user["username"]
                return None

            rec, mtime, err = mutate_shot_atomically(seq, shot, _apply)
            if err:
                code = 403 if "only update" in err else 404
                self._send_json(code, {"error": err})
                return

            if newly_assigned:
                author_disp = user.get("display_name") or user["username"]
                push_mention_notifications(
                    list(set(newly_assigned)),
                    user["username"],
                    author_disp,
                    seq,
                    shot,
                    f"Assigned you to {seq}/{shot}",
                )

            if not is_admin and not perms.get("read_note_history", True):
                rec["note_history"] = []
            self._send_json(200, {"status": "success", "shot": rec, "mtime": mtime, "sync": self._get_sync_snapshot()})
            return

        if self.path == "/api/notifications/mark_read":
            payload = self._read_json_body()
            notifs = load_notifications_db()
            bucket = notifs.get(user["username"], [])
            if payload.get("all"):
                for n in bucket:
                    n["read"] = True
            else:
                target_id = payload.get("id")
                for n in bucket:
                    if n.get("id") == target_id:
                        n["read"] = True
            notifs[user["username"]] = bucket
            save_notifications_db(notifs)
            self._send_json(200, {"status": "ok"})
            return

        if self.path == "/api/upload_thumbnail":
            if not is_admin and not (perms.get("edit_status", False) or perms.get("reply_notes", False)):
                self._send_json(403, {"error": "Permission denied"})
                return
            payload = self._read_json_body()
            seq = payload.get("seq")
            shot = payload.get("shot")
            image_data = payload.get("image_data") or ""

            current_data, _ = load_merged_tracker_data()
            shot_rec = current_data.get(seq, {}).get(shot)
            if not shot_rec:
                self._send_json(404, {"error": "Shot not found"})
                return
            if not is_admin and not perms.get("see_other_shots", False):
                if not is_user_assigned_to_shot(shot_rec, user["username"]):
                    self._send_json(403, {"error": "You can only update shots assigned to you"})
                    return

            old_thumb = shot_rec.get("thumbnail", "")
            fname = save_media_base64(image_data, "thumbnails", f"{seq}_{shot}", old_filename=old_thumb)

            def _apply(rec):
                rec["thumbnail"] = fname
                rec["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                rec["updated_by"] = user["username"]
                append_activity(rec, user, "THUMB", "Updated shot thumbnail")
                return None

            rec, mtime, err = mutate_shot_atomically(seq, shot, _apply)
            if err:
                self._send_json(404, {"error": err})
                return

            if not is_admin and not perms.get("read_note_history", True):
                rec["note_history"] = []
            self._send_json(200, {"status": "success", "shot": rec, "mtime": mtime, "sync": self._get_sync_snapshot()})
            return

        if self.path == "/api/add_comment":
            if not is_admin and not perms.get("reply_notes", False):
                self._send_json(403, {"error": "Permission denied"})
                return

            payload = self._read_json_body()
            seq = payload.get("seq")
            shot = payload.get("shot")
            text = (payload.get("text") or "").strip()
            target_user = (payload.get("target_user") or "").strip()
            att_data = payload.get("attachment_data") or ""
            att_caption = (payload.get("attachment_caption") or "").strip()

            if not text and not att_data:
                self._send_json(400, {"error": "Comment text or image attachment is required"})
                return

            att_fname = save_media_base64(att_data, "attachments", f"{seq}_{shot}_att") if att_data else ""
            mentions = extract_mentions(text, [target_user] if target_user else [])
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            author_disp = user.get("display_name") or user["username"]

            def _apply(rec):
                if not is_admin and not perms.get("see_other_shots", False):
                    if not is_user_assigned_to_shot(rec, user["username"]):
                        return "You can only comment on shots assigned to you"
                entry = {
                    "id": uuid.uuid4().hex[:10],
                    "author": user["username"],
                    "author_display": author_disp,
                    "target_user": target_user,
                    "mentions": mentions,
                    "timestamp": now_str,
                    "text": text,
                    "attachment": att_fname,
                    "attachment_caption": att_caption,
                }
                rec.setdefault("note_history", []).append(entry)
                rec["notes"] = text if text else (f"[Image] {att_caption}" if att_caption else "[Image Attachment]")
                rec["updated_at"] = now_str
                rec["updated_by"] = user["username"]
                return None

            rec, mtime, err = mutate_shot_atomically(seq, shot, _apply)
            if err:
                code = 403 if "only comment" in err else 404
                self._send_json(code, {"error": err})
                return

            push_mention_notifications(mentions, user["username"], author_disp, seq, shot, rec["notes"])

            if not is_admin and not perms.get("read_note_history", True):
                rec["note_history"] = []
            self._send_json(200, {"status": "success", "shot": rec, "mtime": mtime, "sync": self._get_sync_snapshot()})
            return

        if self.path == "/api/update_shot":
            payload = self._read_json_body()
            seq = payload.get("seq")
            shot = payload.get("shot")
            field = payload.get("field")
            value = payload.get("value")

            field_perm_map = {
                "status": "edit_status",
                "frame_start": "edit_frame_range",
                "frame_end": "edit_frame_range",
                "due_date": "set_due_dates",
            }
            req_perm = field_perm_map.get(field)
            if not req_perm:
                self._send_json(400, {"error": f"Unsupported field: {field}"})
                return
            if not is_admin and not perms.get(req_perm, False):
                self._send_json(403, {"error": f"Permission denied for '{field}'"})
                return

            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

            def _apply(rec):
                if not is_admin and not perms.get("see_other_shots", False):
                    if not is_user_assigned_to_shot(rec, user["username"]):
                        return "You can only edit shots assigned to you"

                old_val = rec.get(field)
                if field in ("frame_start", "frame_end"):
                    try:
                        new_int = int(value)
                    except (ValueError, TypeError):
                        return "Frame value must be an integer"
                    rec[field] = new_int
                    if old_val != new_int:
                        lbl = "Start Frame" if field == "frame_start" else "End Frame"
                        append_activity(rec, user, "FRAMES", f"{lbl}: {old_val} → {new_int}")
                else:
                    clean_v = str(value or "").strip()
                    rec[field] = clean_v
                    if old_val != clean_v:
                        if field == "status":
                            append_activity(rec, user, "STATUS", f"Shot Status: {old_val or 'Not Started'} → {clean_v}")
                        elif field == "due_date":
                            append_activity(rec, user, "DUE", f"Due Date: {old_val or 'None'} → {clean_v or 'Cleared'}")

                rec["updated_at"] = now_str
                rec["updated_by"] = user["username"]
                return None

            rec, mtime, err = mutate_shot_atomically(seq, shot, _apply)
            if err:
                code = 403 if "only edit" in err else (400 if "integer" in err else 404)
                self._send_json(code, {"error": err})
                return

            if not is_admin and not perms.get("read_note_history", True):
                rec["note_history"] = []
            self._send_json(200, {"status": "success", "shot": rec, "mtime": mtime, "sync": self._get_sync_snapshot()})
            return

        if self.path == "/api/admin/save_user":
            if not is_admin:
                self._send_json(403, {"error": "Admin access required"})
                return

            payload = self._read_json_body()
            mode = (payload.get("mode") or "create").strip().lower()
            username = (payload.get("username") or "").strip()
            if not username:
                self._send_json(400, {"error": "Username is required"})
                return

            db = load_users_db()
            existing_key = next((k for k in db["users"].keys() if k.lower() == username.lower()), None)
            if mode == "create" and existing_key:
                self._send_json(400, {"error": f"Username '{existing_key}' already exists."})
                return

            target_key = existing_key or username
            existing = db["users"].get(target_key)
            make_admin = bool(payload.get("is_admin", False))

            if existing and existing.get("is_admin") and not make_admin:
                admin_count = sum(1 for u in db["users"].values() if u.get("is_admin"))
                if admin_count <= 1:
                    self._send_json(400, {"error": "Cannot remove Admin from the last remaining Admin account"})
                    return

            raw_pin = payload.get("pin") or ""
            if raw_pin:
                pin_hash = hash_pin(raw_pin)
            elif existing:
                pin_hash = existing.get("pin_hash", "")
            else:
                pin_hash = ""

            new_perms = dict(ADMIN_PERMISSIONS) if make_admin else dict(DEFAULT_PERMISSIONS)
            if not make_admin and isinstance(payload.get("permissions"), dict):
                for k in DEFAULT_PERMISSIONS:
                    if k in payload["permissions"]:
                        new_perms[k] = bool(payload["permissions"][k])

            raw_sf = payload.get("sync_folders")
            if make_admin or not new_perms.get("can_sync", False):
                sync_folders = []
                sync_keywords = []
            else:
                sync_folders = [str(x).strip() for x in raw_sf if str(x).strip()] if isinstance(raw_sf, list) else []
                raw_sk = payload.get("sync_keywords", [])
                if isinstance(raw_sk, str):
                    sync_keywords = [k.strip() for k in raw_sk.split(",") if k.strip()]
                elif isinstance(raw_sk, list):
                    sync_keywords = [str(k).strip() for k in raw_sk if str(k).strip()]
                else:
                    sync_keywords = []

            db["users"][target_key] = {
                "username": target_key,
                "display_name": (payload.get("display_name") or target_key).strip(),
                "role": (payload.get("role") or "FX").strip(),
                "is_admin": make_admin,
                "pin_hash": pin_hash,
                "has_pin": bool(pin_hash),
                "permissions": new_perms,
                "sync_folders": sync_folders,
                "sync_keywords": sync_keywords,
            }
            save_users_db(db)
            self._send_json(200, {
                "status": "saved",
                "users": self._get_sanitized_admin_users(db),
                "sync": self._get_sync_snapshot(),
            })
            return

        if self.path == "/api/admin/delete_user":
            if not is_admin:
                self._send_json(403, {"error": "Admin access required"})
                return
            payload = self._read_json_body()
            target = (payload.get("username") or "").strip()
            if target.lower() == user["username"].lower():
                self._send_json(400, {"error": "You cannot delete your own active account"})
                return

            db = load_users_db()
            matched = next((k for k in db["users"].keys() if k.lower() == target.lower()), None)
            if not matched:
                self._send_json(404, {"error": "User not found"})
                return
            if db["users"][matched].get("is_admin"):
                admin_count = sum(1 for u in db["users"].values() if u.get("is_admin"))
                if admin_count <= 1:
                    self._send_json(400, {"error": "Cannot delete the last remaining Admin"})
                    return

            del db["users"][matched]
            save_users_db(db)
            self._send_json(200, {
                "status": "deleted",
                "users": self._get_sanitized_admin_users(db),
                "sync": self._get_sync_snapshot(),
            })
            return

        self._send_json(404, {"error": "Not found"})


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    ensure_local_dirs()
    auto_configure_from_studio()
    start_background_workers()
    if load_storage_config().get("configured"):
        threading.Thread(target=lambda: sync_from_store(force=True), daemon=True).start()
    with ThreadedTCPServer(("", PORT), TrackerHandler) as httpd:
        print(f"Serving Master Shot Tracker at http://localhost:{PORT} (Project: {PROJECT_DIR})")
        httpd.serve_forever()