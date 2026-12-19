import base64
import datetime
import hashlib
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
import uuid

BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)

STUDIO_CONFIG_FILE = os.path.join(BASE_DIR, "studio_config.json")
REMOTE_STUDIO_FILENAME = "_studio_config.json"
REMOTE_STUDIO_CONFIG_FOLDER = "_Studio_Config"
REMOTE_PROJECTS_FOLDER = "Projects"
DEFAULT_RELAY_URL = "https://jarvisrelay.onrender.com"
LOCAL_STUDIO_SCHEME = "local://"


def _normalize_local_path(raw_path):
    s = str(raw_path or "").strip()
    if s.lower().startswith(LOCAL_STUDIO_SCHEME):
        s = s[len(LOCAL_STUDIO_SCHEME):].strip()
    if not s:
        return ""
    # Preserve UNC prefix \\server\share while normalizing separators
    if s.startswith("\\\\") or s.startswith("//"):
        body = s.lstrip("\\/").replace("\\", "/")
        return "//" + body.rstrip("/")
    return s.replace("\\", "/").rstrip("/")


def is_local_path_string(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return False
    low = s.lower()
    if low.startswith(LOCAL_STUDIO_SCHEME):
        return True
    if low.startswith("http://") or low.startswith("https://"):
        return False
    # UNC path (\\server\share or //server/share), Windows drive (C:\ or C:/), or POSIX abs path (/mnt/...)
    if s.startswith("\\\\") or s.startswith("//") or s.startswith("/"):
        return True
    if re.match(r"^[a-zA-Z]:[\\/]", s):
        return True
    return False


def make_local_studio_url(folder_path):
    norm = _normalize_local_path(folder_path)
    return f"{LOCAL_STUDIO_SCHEME}{norm}" if norm else ""


def is_local_studio(cfg=None, webapp_url=None, folder_id=None, base_dir=None):
    """Returns True if the given config/url/folder represents a Local (LAN/Shared Folder) Studio."""
    url = str(webapp_url or "").strip()
    if url.lower().startswith(LOCAL_STUDIO_SCHEME):
        return True
    if url.lower().startswith("http://") or url.lower().startswith("https://"):
        return False
    if isinstance(cfg, dict):
        if str(cfg.get("studio_mode") or "").strip().lower() == "local":
            return True
        if str(cfg.get("webapp_url") or "").strip().lower().startswith(LOCAL_STUDIO_SCHEME):
            return True
        if cfg.get("local_studio_path") and not str(cfg.get("webapp_url") or "").strip().lower().startswith("http"):
            return True
    if folder_id and is_local_path_string(folder_id):
        return True
    if cfg is None and not url:
        loaded = load_studio_config(base_dir=base_dir)
        if str(loaded.get("studio_mode") or "").strip().lower() == "local":
            return True
        if str(loaded.get("webapp_url") or "").strip().lower().startswith(LOCAL_STUDIO_SCHEME):
            return True
    return False


def get_local_studio_path(cfg=None, webapp_url=None, folder_id=None, base_dir=None):
    """Extracts the normalized local/UNC root folder path for a Local Studio."""
    for cand in (webapp_url, folder_id):
        if cand and is_local_path_string(cand):
            return _normalize_local_path(cand)
    src = cfg if isinstance(cfg, dict) else load_studio_config(base_dir=base_dir)
    if isinstance(src, dict):
        for k in ("local_studio_path", "webapp_url", "gdrive_folder_id", "gdrive_folder_link"):
            val = src.get(k)
            if val and is_local_path_string(val):
                return _normalize_local_path(val)
    return ""

_GDRIVE_SUBFOLDER_CACHE = {}
_GDRIVE_SUBFOLDER_LOCK = threading.Lock()


def get_relay_url(base_dir=None):
    """Returns active Relay URL from JARVIS_RELAY_URL env, studio_config.json, or default."""
    env_url = (os.environ.get("JARVIS_RELAY_URL") or "").strip().rstrip("/")
    if env_url:
        return env_url
    cfg = load_studio_config(base_dir=base_dir)
    cfg_url = (cfg.get("relay_url") or "").strip().rstrip("/")
    if cfg_url:
        return cfg_url
    return DEFAULT_RELAY_URL


def hash_pin(pin_str):
    if not pin_str:
        return ""
    return hashlib.sha256(str(pin_str).encode("utf-8")).hexdigest()


def extract_gdrive_folder_id(raw_link):
    if not raw_link:
        return ""
    s = str(raw_link).strip()
    if is_local_path_string(s):
        return _normalize_local_path(s)
    m = re.search(r"/folders/([a-zA-Z0-9_-]+)", s) or re.search(r"[?&]id=([a-zA-Z0-9_-]+)", s)
    return m.group(1) if m else s


def generate_studio_id(license_key=""):
    """Generates a unique, immutable Studio ID (e.g. STU-A1B2C3D4)."""
    seed = f"{license_key.strip().upper()}|{uuid.uuid4().hex}|{datetime.datetime.now(datetime.timezone.utc).isoformat()}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8].upper()
    return f"STU-{digest}"


def encode_studio_key(studio_id, studio_name, webapp_url, gdrive_folder_link="", relay_url="", studio_mode=""):
    """Packs Studio ID, Studio Name, Apps Script URL (or Local Studio path), Drive Folder ID, and Relay URL into JSTUDIO-..."""
    if not webapp_url or not studio_id:
        return ""
    is_local = (str(studio_mode or "").strip().lower() == "local") or str(webapp_url).strip().lower().startswith(LOCAL_STUDIO_SCHEME)
    payload = {
        "v": 2,
        "sid": str(studio_id).strip(),
        "sn": str(studio_name or "").strip(),
        "u": str(webapp_url).strip(),
        "f": extract_gdrive_folder_id(gdrive_folder_link),
    }
    if is_local:
        payload["m"] = "local"
        payload["p"] = _normalize_local_path(gdrive_folder_link or webapp_url)
    if relay_url:
        payload["r"] = str(relay_url).strip().rstrip("/")
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"JSTUDIO-{token}"


def decode_studio_key(raw_key):
    """Unpacks a JSTUDIO-... (or legacy JPIPE-...) key into a dict (supports both Cloud & Local Studio)."""
    s = (raw_key or "").strip()
    if re.match(r"^(?:JPIPE|JTRIAL)-[A-Z0-9]{4}(?:-[A-Z0-9]{4})+$", s.upper()):
        raise ValueError("That is a License Key, not a Studio Login Key. Paste the JSTUDIO-... key shared by your Admin.")
    if s.startswith("JSTUDIO-"):
        b64 = s[8:].strip()
    elif s.startswith("JPIPE-"):
        b64 = s[6:].strip()
    else:
        raise ValueError("Invalid Studio Key format. Expected a JSTUDIO-... key from your Admin.")

    b64 += "=" * (-len(b64) % 4)
    try:
        raw_json = base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8")
        data = json.loads(raw_json)
    except Exception:
        raise ValueError("Invalid or corrupted Studio Key. Ask your Admin to copy the JSTUDIO-... key again.")

    if not isinstance(data, dict):
        raise ValueError("Invalid Studio Key payload.")
    webapp_url = (data.get("u") or "").strip()
    folder_id = (data.get("f") or "").strip()
    studio_id = (data.get("sid") or "").strip()
    studio_name = (data.get("sn") or "").strip()
    relay_url = (data.get("r") or "").strip().rstrip("/")
    studio_mode = (data.get("m") or "").strip().lower()
    local_path = _normalize_local_path(data.get("p") or "")

    if studio_mode == "local" or webapp_url.lower().startswith(LOCAL_STUDIO_SCHEME):
        resolved_local = local_path or _normalize_local_path(folder_id or webapp_url)
        if not resolved_local:
            raise ValueError("Local Studio Key does not contain a valid studio folder path.")
        return {
            "studio_mode": "local",
            "local_studio_path": resolved_local,
            "studio_id": studio_id,
            "studio_name": studio_name,
            "webapp_url": make_local_studio_url(resolved_local),
            "folder_id": resolved_local,
            "relay_url": relay_url,
        }

    if not webapp_url.lower().startswith("https://"):
        raise ValueError("Studio Key does not contain a valid HTTPS Google Script URL.")
    return {
        "studio_mode": "cloud",
        "local_studio_path": "",
        "studio_id": studio_id,
        "studio_name": studio_name,
        "webapp_url": webapp_url,
        "folder_id": folder_id,
        "relay_url": relay_url,
    }


def load_studio_config(base_dir=None):
    path = os.path.join(base_dir, "studio_config.json") if base_dir else STUDIO_CONFIG_FILE
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_studio_config(cfg, base_dir=None):
    path = os.path.join(base_dir, "studio_config.json") if base_dir else STUDIO_CONFIG_FILE
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=4)
    os.replace(tmp, path)
    return cfg


def _local_studio_request(action, payload=None, local_root="", folder_id=""):
    """
    Executes studio actions directly against a Local / LAN shared folder without Google Drive.
    Supports: ping, ensure_folder, read_json, write_json, upload_file, download_file.
    """
    body = dict(payload or {})
    base_dir = _normalize_local_path(folder_id) if (folder_id and is_local_path_string(folder_id)) else _normalize_local_path(local_root)
    if not base_dir:
        raise RuntimeError("Local Studio folder path is not configured.")
    fs_base = os.path.normpath(base_dir)

    if action == "ping":
        if not os.path.isdir(fs_base):
            try:
                os.makedirs(fs_base, exist_ok=True)
            except Exception as e:
                raise RuntimeError(f"Cannot access or create Local Studio folder '{fs_base}': {e}")
        # Verify read/write access on the shared LAN folder
        probe = os.path.join(fs_base, f".jarvis_probe_{uuid.uuid4().hex[:6]}.tmp")
        try:
            with open(probe, "w", encoding="utf-8") as pf:
                pf.write("ok")
            os.remove(probe)
        except Exception as e:
            raise RuntimeError(f"Local Studio folder '{fs_base}' is not writable: {e}")
        return {"ok": True, "mode": "local", "path": base_dir}

    if action == "ensure_folder":
        rel_path = str(body.get("path") or body.get("name") or "").replace("\\", "/").strip("/")
        parts = [p.strip() for p in rel_path.split("/") if p.strip() and p.strip() not in (".", "..")]
        target = os.path.join(fs_base, *parts) if parts else fs_base
        try:
            os.makedirs(target, exist_ok=True)
        except Exception as e:
            raise RuntimeError(f"Could not create Local Studio subfolder '{target}': {e}")
        norm_target = _normalize_local_path(target)
        return {"ok": True, "folder_id": norm_target, "id": norm_target}

    if action == "read_json":
        fname = str(body.get("file") or "").strip().lstrip("/\\")
        if not fname:
            raise RuntimeError("Missing 'file' parameter for read_json.")
        direct = bool(body.get("direct"))
        candidates = (
            [os.path.join(fs_base, fname)]
            if direct
            else [os.path.join(fs_base, ".projectconfig", fname), os.path.join(fs_base, fname)]
        )
        for cand in candidates:
            if os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    mtime_ms = int(os.path.getmtime(cand) * 1000)
                    return {"ok": True, "data": data, "mtime": mtime_ms}
                except Exception as e:
                    raise RuntimeError(f"Failed to read '{cand}': {e}")
        return {"ok": True, "data": {}, "mtime": 0}

    if action == "write_json":
        fname = str(body.get("file") or "").strip().lstrip("/\\")
        if not fname:
            raise RuntimeError("Missing 'file' parameter for write_json.")
        direct = bool(body.get("direct"))
        target_dir = fs_base if direct else os.path.join(fs_base, ".projectconfig")
        os.makedirs(target_dir, exist_ok=True)
        if not direct:
            hide_path_windows(target_dir)
        target_path = os.path.join(target_dir, fname)
        write_json_safe(target_path, body.get("data"), indent=2, hide=False)
        return {"ok": True, "path": _normalize_local_path(target_path)}

    if action == "upload_file":
        fname = str(body.get("file") or "").strip().lstrip("/\\")
        b64_data = body.get("data") or ""
        if not fname:
            raise RuntimeError("Missing 'file' parameter for upload_file.")
        direct = bool(body.get("direct"))
        target_dir = fs_base if direct else os.path.join(fs_base, ".projectconfig")
        target_path = os.path.join(target_dir, fname)
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        raw_bytes = base64.b64decode(b64_data) if b64_data else b""
        tmp = f"{target_path}.{uuid.uuid4().hex[:6]}.tmp"
        with open(tmp, "wb") as f:
            f.write(raw_bytes)
        os.replace(tmp, target_path)
        return {"ok": True, "path": _normalize_local_path(target_path)}

    if action == "download_file":
        fname = str(body.get("file") or "").strip().lstrip("/\\")
        if not fname:
            raise RuntimeError("Missing 'file' parameter for download_file.")
        direct = bool(body.get("direct"))
        candidates = (
            [os.path.join(fs_base, fname)]
            if direct
            else [os.path.join(fs_base, ".projectconfig", fname), os.path.join(fs_base, fname)]
        )
        for cand in candidates:
            if os.path.isfile(cand):
                with open(cand, "rb") as f:
                    b64_data = base64.b64encode(f.read()).decode("ascii")
                return {"ok": True, "data": b64_data}
        return {"ok": False, "error": f"File not found: {fname}"}

    raise RuntimeError(f"Unsupported Local Studio action: '{action}'")


def studio_cloud_request(action, payload=None, webapp_url=None, folder_id=None, timeout=20, base_dir=None):
    cfg = load_studio_config(base_dir=base_dir)
    url = (webapp_url or cfg.get("webapp_url") or "").strip()
    fid = extract_gdrive_folder_id(folder_id if folder_id is not None else (cfg.get("gdrive_folder_id") or cfg.get("gdrive_folder_link") or ""))

    if is_local_studio(cfg=cfg if not webapp_url else None, webapp_url=url, folder_id=fid, base_dir=base_dir):
        local_root = get_local_studio_path(cfg=cfg if not webapp_url else None, webapp_url=url, folder_id=fid, base_dir=base_dir)
        return _local_studio_request(action, payload=payload, local_root=local_root, folder_id=fid)

    if not url:
        raise RuntimeError("Google Apps Script Web App URL is not configured.")

    body = dict(payload or {})
    body["action"] = action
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
        raise RuntimeError("Invalid response from Google Apps Script URL (must be deployed Web App /exec URL).")

    if not parsed.get("ok"):
        raise RuntimeError(parsed.get("error") or f"Cloud action '{action}' failed.")
    return parsed


def try_ensure_gdrive_folder(folder_path, webapp_url=None, folder_id=None, timeout=15, base_dir=None):
    """
    Creates or resolves a subfolder (or nested path like 'Projects/MyShow') inside the given Google Drive folder.
    Returns the subfolder's Drive ID, or "" if the deployed Apps Script does not implement 'ensure_folder'.
    """
    clean_parts = [p.strip() for p in str(folder_path or "").replace("\\", "/").split("/") if p.strip()]
    if not clean_parts:
        return ""
    norm_path = "/".join(clean_parts)
    cfg = load_studio_config(base_dir=base_dir)
    root_fid = extract_gdrive_folder_id(
        folder_id if folder_id is not None else (cfg.get("gdrive_folder_id") or cfg.get("gdrive_folder_link") or "")
    )
    cache_key = (root_fid, norm_path.lower())
    if root_fid and cache_key in _GDRIVE_SUBFOLDER_CACHE:
        return _GDRIVE_SUBFOLDER_CACHE[cache_key]
    with _GDRIVE_SUBFOLDER_LOCK:
        if root_fid and cache_key in _GDRIVE_SUBFOLDER_CACHE:
            return _GDRIVE_SUBFOLDER_CACHE[cache_key]
        try:
            res = studio_cloud_request(
                "ensure_folder",
                {"path": norm_path, "name": clean_parts[-1]},
                webapp_url=webapp_url,
                folder_id=root_fid or folder_id,
                timeout=timeout,
                base_dir=base_dir,
            )
            sub_id = (res.get("folder_id") or res.get("id") or "").strip()
            if sub_id:
                if root_fid:
                    _GDRIVE_SUBFOLDER_CACHE[cache_key] = sub_id
                return sub_id
        except Exception:
            pass
    return ""


def ensure_studio_drive_layout(webapp_url=None, folder_id=None, timeout=15, base_dir=None):
    """
    Ensures the organized Studio Google Drive folder layout exists inside the Studio root folder:
      <Studio Root>/
        _Studio_Config/   (holds _studio_config.json)
        Projects/         (holds one subfolder per project by project name)
    """
    cfg_fid = try_ensure_gdrive_folder(
        REMOTE_STUDIO_CONFIG_FOLDER,
        webapp_url=webapp_url,
        folder_id=folder_id,
        timeout=timeout,
        base_dir=base_dir,
    )
    proj_root_fid = try_ensure_gdrive_folder(
        REMOTE_PROJECTS_FOLDER,
        webapp_url=webapp_url,
        folder_id=folder_id,
        timeout=timeout,
        base_dir=base_dir,
    )
    return {
        "config_folder_id": cfg_fid,
        "projects_folder_id": proj_root_fid,
    }


def fetch_remote_studio_config(webapp_url=None, folder_id=None, timeout=20, base_dir=None):
    """
    Fetches _studio_config.json from <Studio Root>/_Studio_Config/ on Google Drive.
    Automatically falls back to legacy <Studio Root>/.projectconfig/_studio_config.json for existing studios.
    """
    cfg_fid = try_ensure_gdrive_folder(
        REMOTE_STUDIO_CONFIG_FOLDER,
        webapp_url=webapp_url,
        folder_id=folder_id,
        timeout=min(timeout, 15),
        base_dir=base_dir,
    )
    if cfg_fid:
        try:
            res = studio_cloud_request(
                "read_json",
                {"file": REMOTE_STUDIO_FILENAME, "direct": True},
                webapp_url=webapp_url,
                folder_id=cfg_fid,
                timeout=timeout,
                base_dir=base_dir,
            )
            data = res.get("data")
            if isinstance(data, dict) and data:
                return data
        except Exception:
            pass

    # Fallback: legacy location directly under Studio root folder
    res = studio_cloud_request(
        "read_json",
        {"file": REMOTE_STUDIO_FILENAME},
        webapp_url=webapp_url,
        folder_id=folder_id,
        timeout=timeout,
        base_dir=base_dir,
    )
    data = res.get("data")
    if isinstance(data, dict):
        return data
    return {}


def push_remote_studio_config(remote_cfg, webapp_url=None, folder_id=None, timeout=20, base_dir=None):
    """
    Writes _studio_config.json into <Studio Root>/_Studio_Config/ on Google Drive.
    Falls back to root folder if the deployed Apps Script does not yet implement 'ensure_folder'.
    """
    remote_cfg["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cfg_fid = try_ensure_gdrive_folder(
        REMOTE_STUDIO_CONFIG_FOLDER,
        webapp_url=webapp_url,
        folder_id=folder_id,
        timeout=min(timeout, 15),
        base_dir=base_dir,
    )
    if cfg_fid:
        return studio_cloud_request(
            "write_json",
            {"file": REMOTE_STUDIO_FILENAME, "data": remote_cfg, "direct": True},
            webapp_url=webapp_url,
            folder_id=cfg_fid,
            timeout=timeout,
            base_dir=base_dir,
        )
    return studio_cloud_request(
        "write_json",
        {"file": REMOTE_STUDIO_FILENAME, "data": remote_cfg},
        webapp_url=webapp_url,
        folder_id=folder_id,
        timeout=timeout,
        base_dir=base_dir,
    )


def try_ensure_project_gdrive_folder(proj_name, webapp_url=None, folder_id=None, base_dir=None):
    """
    Creates or resolves a dedicated per-project subfolder '<Studio Root>/Projects/<proj_name>' on Google Drive.
    Falls back to parent Studio folder_id if the deployed Apps Script does not implement 'ensure_folder'.
    """
    clean_name = str(proj_name or "").strip().strip("/\\")
    if clean_name:
        sub_id = try_ensure_gdrive_folder(
            f"{REMOTE_PROJECTS_FOLDER}/{clean_name}",
            webapp_url=webapp_url,
            folder_id=folder_id,
            timeout=15,
            base_dir=base_dir,
        )
        if sub_id:
            return sub_id
    return extract_gdrive_folder_id(folder_id) if folder_id else ""


def get_project_tracker_filename(proj_name):
    """Returns a project-scoped cloud tracker JSON filename so projects sharing a Drive folder never collide."""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (proj_name or "").strip().lower()).strip("_")
    return f"tracker_{slug}.json" if slug else "tracker.json"


def verify_studio_user_credentials(username, password, remote_studio):
    """
    Verifies username & password against remote _studio_config.json['users'].
    Returns (ok: bool, error_msg: str, user_record: dict | None).
    """
    uname = (username or "").strip()
    if not uname:
        return False, "Username is required.", None
    users = (remote_studio or {}).get("users") or {}
    if not isinstance(users, dict) or not users:
        return False, "No users found in Studio config. Ask your Admin to set up the studio.", None

    matched_key = next((k for k in users.keys() if k.lower() == uname.lower()), None)
    if not matched_key:
        return False, f"User '{uname}' is not registered in this studio (or was removed by Admin).", None

    rec = users[matched_key]
    if not isinstance(rec, dict) or rec.get("removed"):
        return False, f"User '{matched_key}' has been removed from this studio.", None

    stored_hash = (rec.get("pin_hash") or "").strip()
    if stored_hash and hash_pin(password) != stored_hash:
        return False, "Incorrect password / PIN.", None

    return True, "", dict(rec, username=matched_key)


def check_user_still_in_studio(username, remote_studio):
    """Returns True if username exists in remote_studio['users'] and is not marked removed."""
    if not isinstance(remote_studio, dict) or not isinstance(remote_studio.get("users"), dict):
        return True  # Cannot verify if remote config is empty/unavailable
    users = remote_studio["users"]
    if not users:
        return True
    uname = (username or "").strip().lower()
    if not uname:
        return False
    matched_key = next((k for k in users.keys() if k.lower() == uname), None)
    if not matched_key:
        return False
    rec = users[matched_key]
    if isinstance(rec, dict) and rec.get("removed"):
        return False
    return True


def fetch_shot_frame_range(project_root, seq, shot, timeout=15):
    """
    Fetches (frame_start, frame_end) for (seq, shot) from Shot Tracker's cloud/local tracker DB.
    When logged into a Studio (studio_config.json configured), ALWAYS queries Google Drive first
    from the project's dedicated Drive folder (Projects/<ProjectName>/.projectconfig/), checking both
    project-scoped tracker_<slug>.json and tracker.json (picking the newest mtime if both exist).
    Falls back to local .projectconfig/tracker.json only in Standalone mode or if Google Drive is unreachable.
    Returns {"ok": bool, "frame_start": int, "frame_end": int, "source": str, "error": str}.
    """
    proj_dir = (project_root or "").strip()
    seq_name = (seq or "").strip()
    shot_name = (shot or "").strip()
    if not proj_dir or not os.path.isdir(proj_dir):
        return {"ok": False, "error": "Active project folder not found."}
    if not seq_name or not shot_name:
        return {"ok": False, "error": "Sequence or Shot context is not set."}

    cfg_dir = os.path.join(proj_dir, ".projectconfig")
    storage_file = os.path.join(cfg_dir, "storage_config.json")
    local_tracker = os.path.join(cfg_dir, "tracker.json")
    proj_name = os.path.basename(os.path.normpath(proj_dir))

    tracker_data = None
    source = "local"
    cloud_err = ""

    wurl = ""
    fid = ""
    if os.path.isfile(storage_file):
        try:
            with open(storage_file, "r", encoding="utf-8") as f:
                scfg = json.load(f)
            if isinstance(scfg, dict):
                if scfg.get("project_name"):
                    proj_name = str(scfg["project_name"]).strip() or proj_name
                if scfg.get("mode") in ("gdrive", "gdrive_link"):
                    wurl = (scfg.get("webapp_url") or "").strip()
                    fid = extract_gdrive_folder_id(scfg.get("gdrive_folder_link") or scfg.get("gdrive_folder_id") or "")
        except Exception:
            pass

    # If user is logged into a Cloud Studio, ALWAYS resolve Google Drive config & project folder from Studio Cloud.
    # In Local Studio Mode, the project folder on the LAN is already authoritative, so read local tracker.json first.
    studio_cfg = load_studio_config()
    if studio_cfg.get("configured") and is_local_studio(studio_cfg):
        if os.path.isfile(local_tracker):
            try:
                with open(local_tracker, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    tracker_data = data
                    source = "local_studio"
            except Exception:
                pass
        if tracker_data is None:
            local_root = get_local_studio_path(studio_cfg)
            if local_root:
                wurl = make_local_studio_url(local_root)
                fid = try_ensure_project_gdrive_folder(proj_name, webapp_url=wurl, folder_id=local_root) or local_root
    elif studio_cfg.get("configured"):
        studio_wurl = (studio_cfg.get("webapp_url") or "").strip()
        studio_root_fid = extract_gdrive_folder_id(
            studio_cfg.get("gdrive_folder_id") or studio_cfg.get("gdrive_folder_link") or ""
        )
        wurl = studio_wurl or wurl
        if wurl and studio_root_fid:
            # If local storage_config didn't have a project-specific folder ID (or still pointed at Studio root),
            # resolve the project's dedicated folder from _Studio_Config/_studio_config.json or Projects/<proj_name>.
            if not fid or fid == studio_root_fid:
                resolved_proj_fid = ""
                try:
                    remote = fetch_remote_studio_config(webapp_url=wurl, folder_id=studio_root_fid, timeout=min(timeout, 12))
                    r_projs = (remote.get("projects") or {}) if isinstance(remote, dict) else {}
                    if isinstance(r_projs, dict):
                        p_key = next((k for k in r_projs.keys() if str(k).lower() == proj_name.lower()), None)
                        if p_key and isinstance(r_projs.get(p_key), dict):
                            pf = extract_gdrive_folder_id(r_projs[p_key].get("gdrive_folder_id") or "")
                            if pf and pf != studio_root_fid:
                                resolved_proj_fid = pf
                except Exception:
                    pass
                if not resolved_proj_fid and proj_name:
                    ensured = try_ensure_project_gdrive_folder(proj_name, webapp_url=wurl, folder_id=studio_root_fid)
                    if ensured and ensured != studio_root_fid:
                        resolved_proj_fid = ensured
                fid = resolved_proj_fid or fid or studio_root_fid

    if wurl and fid:
        # Check both project-scoped tracker_<slug>.json and tracker.json; pick newest mtime if both exist
        candidate_files = []
        scoped_file = get_project_tracker_filename(proj_name)
        if scoped_file and scoped_file != "tracker.json":
            candidate_files.append(scoped_file)
        candidate_files.append("tracker.json")

        best_data = None
        best_mtime = -1
        for fname in candidate_files:
            try:
                res = studio_cloud_request(
                    "read_json",
                    {"file": fname},
                    webapp_url=wurl,
                    folder_id=fid,
                    timeout=timeout,
                )
                data = res.get("data")
                if isinstance(data, dict) and data:
                    mt = res.get("mtime") or 0
                    if best_data is None or mt > best_mtime:
                        best_data = data
                        best_mtime = mt
            except Exception as e:
                cloud_err = str(e)

        if isinstance(best_data, dict):
            tracker_data = best_data
            source = "gdrive"
            try:
                os.makedirs(cfg_dir, exist_ok=True)
                hide_path_windows(cfg_dir)
                with open(local_tracker, "w", encoding="utf-8") as tf:
                    json.dump(tracker_data, tf, indent=2)
            except Exception:
                pass

    if tracker_data is None and os.path.isfile(local_tracker):
        try:
            with open(local_tracker, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                tracker_data = data
                source = "local"
        except Exception as e:
            return {"ok": False, "error": f"Failed to read tracker.json: {e}"}

    if not isinstance(tracker_data, dict):
        if cloud_err:
            return {"ok": False, "error": f"Could not fetch Shot Tracker from Google Drive: {cloud_err}"}
        return {"ok": False, "error": "Shot Tracker database (tracker.json) not found for this project."}

    seq_key = next((k for k in tracker_data.keys() if k.lower() == seq_name.lower()), None)
    if not seq_key or not isinstance(tracker_data.get(seq_key), dict):
        return {"ok": False, "error": f"Sequence '{seq_name}' not found in Shot Tracker."}

    shots_map = tracker_data[seq_key]
    shot_key = next((k for k in shots_map.keys() if k.lower() == shot_name.lower()), None)
    if not shot_key or not isinstance(shots_map.get(shot_key), dict):
        return {"ok": False, "error": f"Shot '{seq_name}/{shot_name}' not found in Shot Tracker."}

    rec = shots_map[shot_key]
    try:
        f_start = int(rec.get("frame_start", 1001))
        f_end = int(rec.get("frame_end", 1100))
    except (TypeError, ValueError):
        return {"ok": False, "error": f"Invalid frame range in Shot Tracker for {seq_name}/{shot_name}."}

    if f_end < f_start:
        f_end = f_start

    return {
        "ok": True,
        "frame_start": f_start,
        "frame_end": f_end,
        "source": source,
        "seq": seq_key,
        "shot": shot_key,
    }


def hide_path_windows(path):
    """Sets the Windows Hidden file attribute (FILE_ATTRIBUTE_HIDDEN) on a file or folder."""
    if os.name != "nt" or not path or not os.path.exists(path):
        return False
    try:
        import ctypes
        FILE_ATTRIBUTE_HIDDEN = 0x02
        INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
        k32 = ctypes.windll.kernel32
        attrs = k32.GetFileAttributesW(str(path))
        if attrs == INVALID_FILE_ATTRIBUTES:
            return False
        if not (attrs & FILE_ATTRIBUTE_HIDDEN):
            k32.SetFileAttributesW(str(path), attrs | FILE_ATTRIBUTE_HIDDEN)
        return True
    except Exception:
        return False


def unhide_path_windows(path):
    """Clears Windows Hidden & ReadOnly attributes so an existing file can be overwritten safely."""
    if os.name != "nt" or not path or not os.path.exists(path):
        return False
    try:
        import ctypes
        FILE_ATTRIBUTE_READONLY = 0x01
        FILE_ATTRIBUTE_HIDDEN = 0x02
        INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
        k32 = ctypes.windll.kernel32
        attrs = k32.GetFileAttributesW(str(path))
        if attrs == INVALID_FILE_ATTRIBUTES:
            return False
        new_attrs = attrs & ~(FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_READONLY)
        if new_attrs != attrs:
            k32.SetFileAttributesW(str(path), new_attrs)
        return True
    except Exception:
        return False


def write_json_safe(path, data, indent=4, hide=False):
    """Atomically writes JSON to path even if path is currently Hidden or ReadOnly on Windows."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.exists(path):
        unhide_path_windows(path)
    tmp = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent)
    os.replace(tmp, path)
    if hide:
        hide_path_windows(path)
    return path


def hide_project_internal_items(proj_dir):
    """Hides all internal config/dot folders & metadata files at the root of a project folder on Windows."""
    if os.name != "nt" or not proj_dir or not os.path.isdir(proj_dir):
        return
    internal_files = {
        "project_info.json",
        ".jarvis_history.json",
        ".jarvis_cache_whitelist.json",
        ".stignore",
    }
    try:
        for entry in os.listdir(proj_dir):
            low = entry.lower()
            if entry.startswith(".") or low in internal_files:
                hide_path_windows(os.path.join(proj_dir, entry))
    except Exception:
        pass
