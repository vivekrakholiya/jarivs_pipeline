import http.server
import http.client
import socketserver
import ssl
import sys
import os
import json
import time
import uuid
import zlib
import socket
import fnmatch
import hashlib
import datetime
import threading
import urllib.request
import urllib.parse
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

PROJECT_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".")
PROJECT_NAME = os.path.basename(os.path.normpath(PROJECT_DIR))
PORT = 8083
DISCOVERY_PORT = 48083
RELAY_URL = "https://jarvisrelay.onrender.com"
RELAY_PARSED = urllib.parse.urlparse(RELAY_URL)


def _get_relay_endpoint():
    """Resolves active Relay (scheme, host, port) dynamically from studio_config.json / env."""
    url = RELAY_URL
    try:
        import studio_config
        url = studio_config.get_relay_url(base_dir=BASE_DIR) or RELAY_URL
    except Exception:
        pass
    parsed = urllib.parse.urlparse(url)
    r_scheme = parsed.scheme or "https"
    r_host = parsed.hostname or RELAY_PARSED.hostname
    r_port = parsed.port or (443 if r_scheme == "https" else 80)
    return r_scheme, r_host, r_port
RELAY_WORKERS = 6                # Concurrent Admin relay workers
POLICY_CHECK_INTERVAL = 60       # Seconds between non-blocking background access checks
CHUNK_SIZE = 4 * 1024 * 1024     # 4 MB chunks for fast cross-city streaming
MAX_WORKERS = 6                  # Parallel file transfer streams

BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
TRACKER_API_URL = "http://127.0.0.1:8082/api/sync_access"
SYNC_ACCESS_FILE = os.path.join(PROJECT_DIR, ".projectconfig", "sync_access.json")
SESSION_FILE = os.path.join(PROJECT_DIR, ".projectconfig", "jarvis_session.json")

TEMP_DIR = os.path.join(PROJECT_DIR, ".temp")
STAGING_DIR = os.path.join(TEMP_DIR, "staging")
HISTORY_FILE = os.path.join(TEMP_DIR, "sync_history.json")
REQUESTS_FILE = os.path.join(TEMP_DIR, "access_requests.json")
PEERS_FILE = os.path.join(TEMP_DIR, "sync_peers.json")

os.makedirs(STAGING_DIR, exist_ok=True)
try:
    studio_config.hide_project_internal_items(PROJECT_DIR)
except Exception:
    pass

SKIP_TOP_DIRS = {".temp", ".projectconfig", ".git", "__pycache__", ".stfolder"}
SKIP_FILES = {".stignore", ".jarvis_history.json", ".jarvis_cache_whitelist.json", "thumbs.db", "desktop.ini"}

# Compressible VFX file types (skip already-compressed .bgeo.sc, .exr, .png, .jpg, .mp4, .mov, .zip)
COMPRESSIBLE_EXTS = {
    ".hip", ".hipnc", ".nk", ".abc", ".usd", ".usda", ".bgeo", ".vdb",
    ".ass", ".obj", ".mtl", ".json", ".txt", ".py", ".xml", ".csv", ".log",
}

STATE_LOCK = threading.RLock()
TRANSFER_CANCEL = threading.Event()
DISCOVERED_ADMINS = {}      # {addr: {address, ip, port, project, admin_user, hostname, last_seen, source}}
CONNECTED_ARTISTS = {}      # On Admin: {key: {username, hostname, ip, address, last_seen, action, blade_ready}}
RELAY_STATUS = {"connected": False, "last_ok": 0.0, "error": ""}
THREAD_LOCAL = threading.local()

SYNC_JOB = {
    "running": False,
    "mode": "two_way",
    "status": "Idle",
    "current_file": "",
    "files_done": 0,
    "files_total": 0,
    "bytes_done": 0,
    "bytes_total": 0,
    "speed_bps": 0.0,
    "eta_sec": 0.0,
    "last_error": "",
    "revoked_notice": "",
    "queue": [],
}


# =========================================================================
# STUDIO ID, COMPRESSION & KEEP-ALIVE CONNECTION POOL
# =========================================================================

def load_json_safe(path, default):
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json_atomic(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
    os.replace(tmp, path)


def load_local_manifest():
    """Reads live Shot Tracker API first so new users/assignments reflect immediately; falls back to disk."""
    try:
        with urllib.request.urlopen(TRACKER_API_URL, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("users"), dict):
                return data
    except Exception:
        pass
    if os.path.isfile(SYNC_ACCESS_FILE):
        data = load_json_safe(SYNC_ACCESS_FILE, None)
        if isinstance(data, dict) and isinstance(data.get("users"), dict):
            return data
    return None


def get_studio_id():
    """Derives a shared Studio ID from studio_config.json or project admins so Admin and Artist always match."""
    env_sid = (os.environ.get("JARVIS_STUDIO_ID") or "").strip().lower()
    if env_sid:
        return env_sid
    try:
        import studio_config
        scfg = studio_config.load_studio_config()
        if scfg.get("configured") and scfg.get("studio_id"):
            return str(scfg["studio_id"]).strip().lower()
    except Exception:
        pass
    manifest = load_local_manifest()
    if isinstance(manifest, dict) and isinstance(manifest.get("users"), dict):
        admins = sorted(
            u.strip().lower()
            for u, info in manifest["users"].items()
            if isinstance(info, dict) and info.get("is_admin")
        )
        if admins:
            return hashlib.sha256(",".join(admins).encode("utf-8")).hexdigest()[:12]
    return "default"


STUDIO_ID = get_studio_id()


def is_compressible(rel_path):
    low = rel_path.lower()
    if low.endswith(".bgeo.sc"):
        return False
    _, ext = os.path.splitext(low)
    return ext in COMPRESSIBLE_EXTS


def maybe_compress(data, rel_path):
    if not data or len(data) < 4096 or not is_compressible(rel_path):
        return data, ""
    comp = zlib.compress(data, level=1)
    if len(comp) < int(len(data) * 0.92):
        return comp, "zlib"
    return data, ""


def _get_pooled_conn(scheme, host, port, timeout):
    pool = getattr(THREAD_LOCAL, "conns", None)
    if pool is None:
        pool = {}
        THREAD_LOCAL.conns = pool
    key = (scheme, host, port)
    conn = pool.get(key)
    if conn is None:
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        pool[key] = conn
    else:
        conn.timeout = timeout
    return key, conn


def _drop_pooled_conn(key):
    pool = getattr(THREAD_LOCAL, "conns", None)
    if pool and key in pool:
        try:
            pool[key].close()
        except Exception:
            pass
        pool.pop(key, None)


def http_keepalive_request(scheme, host, port, method, path, body=None, headers=None, timeout=45.0):
    """Performs an HTTP/1.1 Keep-Alive request with automatic 1-time retry on dropped sockets."""
    hdrs = dict(headers or {})
    hdrs["Connection"] = "keep-alive"
    if body is not None:
        hdrs["Content-Length"] = str(len(body))

    last_err = None
    for attempt in range(2):
        key, conn = _get_pooled_conn(scheme, host, port, timeout)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp_body
        except (http.client.HTTPException, OSError) as e:
            last_err = e
            _drop_pooled_conn(key)
            if attempt == 1:
                raise
    raise last_err


# =========================================================================
# IDENTITY, SHARED SHOT TRACKER LOGIN & FILE HELPERS
# =========================================================================

def normalize_ip(ip_str):
    s = (ip_str or "").strip()
    if s.startswith("::ffff:"):
        return s[7:]
    return s


def is_relay_addr(addr):
    return str(addr or "").startswith("relay:")


def format_host_port(host, port=PORT):
    h = normalize_ip(host).strip()
    if not h or h.startswith("relay:"):
        return h
    if h.startswith("http://"):
        h = h[7:]
    elif h.startswith("https://"):
        h = h[8:]
    h = h.rstrip("/")
    if h.startswith("["):
        return h if "]:" in h else f"{h}:{port}"
    if h.count(":") >= 2:
        return f"[{h}]:{port}"
    return h if ":" in h else f"{h}:{port}"


def split_host_port(addr):
    formatted = format_host_port(addr, PORT)
    if formatted.startswith("["):
        host_part, port_part = formatted[1:].rsplit("]:", 1)
        return host_part, int(port_part)
    host_part, port_part = formatted.rsplit(":", 1)
    return host_part, int(port_part)


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


get_local_lan_ip = get_local_ip


def get_active_username():
    """Carries login info from Shot Tracking session, VFX Launcher env, or projects_data.json."""
    session = load_json_safe(SESSION_FILE, {})
    if isinstance(session, dict):
        su = (session.get("username") or "").strip()
        if su:
            return su

    env_user = (os.environ.get("VFX_USER") or "").strip()
    if env_user:
        return env_user

    projects_file = os.path.join(BASE_DIR, "projects_data.json")
    if os.path.isfile(projects_file):
        try:
            with open(projects_file, "r", encoding="utf-8") as f:
                for item in json.load(f):
                    if isinstance(item, dict) and item.get("_type") == "user_config":
                        u = (item.get("username") or "").strip()
                        if u:
                            return u
        except Exception:
            pass
    return (os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()


def persist_shared_session(pol):
    """Saves active login & access info into .projectconfig/jarvis_session.json for Render Manager."""
    if not isinstance(pol, dict) or not pol.get("username"):
        return
    try:
        save_json_atomic(SESSION_FILE, {
            "username": pol.get("username", ""),
            "is_admin": bool(pol.get("is_admin", False)),
            "can_sync": bool(pol.get("can_sync", False)),
            "assigned_shots": pol.get("assigned_shots", []),
            "studio_id": STUDIO_ID,
            "project": PROJECT_NAME,
            "hostname": socket.gethostname(),
            "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    except Exception:
        pass


def file_sha256(filepath):
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def log_history(action, details, user_label=None):
    with STATE_LOCK:
        hist = load_json_safe(HISTORY_FILE, [])
        if not isinstance(hist, list):
            hist = []
        who = user_label or f"{socket.gethostname()} (@{get_active_username()})"
        hist.insert(0, {
            "time": datetime.datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
            "machine": who,
            "action": action,
            "details": details,
        })
        save_json_atomic(HISTORY_FILE, hist[:200])


def safe_project_join(rel_path):
    clean = rel_path.replace("\\", "/").lstrip("/")
    full = os.path.abspath(os.path.join(PROJECT_DIR, clean))
    if os.path.commonpath([PROJECT_DIR, full]) != PROJECT_DIR:
        return None
    top = clean.split("/")[0].lower() if clean else ""
    if top in SKIP_TOP_DIRS:
        return None
    return full


# =========================================================================
# SHOT TRACKER POLICY ENGINE (WITH FARM RENDER BYPASS FOR UNASSIGNED SHOTS)
# =========================================================================

def evaluate_policy_for_user(username, manifest):
    if not manifest or not manifest.get("users"):
        return {
            "tracker_ready": False,
            "username": username,
            "is_admin": False,
            "can_sync": False,
            "assigned_shots": [],
            "sync_folders": [],
            "sync_keywords": [],
            "admins": [],
            "unregistered": True,
        }

    users_map = manifest["users"]
    admins_list = sorted([u for u, info in users_map.items() if isinstance(info, dict) and info.get("is_admin")])
    matched_key = next((k for k in users_map.keys() if k.lower() == username.lower()), None)
    if not matched_key:
        return {
            "tracker_ready": True,
            "username": username,
            "is_admin": False,
            "can_sync": False,
            "assigned_shots": [],
            "sync_folders": [],
            "sync_keywords": [],
            "admins": admins_list,
            "unregistered": True,
        }

    entry = users_map[matched_key]
    is_admin = bool(entry.get("is_admin", False))
    return {
        "tracker_ready": True,
        "username": matched_key,
        "is_admin": is_admin,
        "can_sync": True if is_admin else bool(entry.get("can_sync", False)),
        "assigned_shots": sorted({s.replace("\\", "/").strip("/") for s in entry.get("assigned_shots", []) if "/" in str(s)}),
        "sync_folders": [] if is_admin else sorted({str(f).strip().strip("/\\") for f in entry.get("sync_folders", []) if str(f).strip()}),
        "sync_keywords": [] if is_admin else sorted({str(k).strip().strip("/\\") for k in entry.get("sync_keywords", []) if str(k).strip()}),
        "admins": admins_list,
        "unregistered": False,
    }


def get_tracker_users_summary():
    """Returns all Shot Tracking users & their assigned shots so Render Manager can list every studio user."""
    manifest = load_local_manifest()
    if not isinstance(manifest, dict) or not isinstance(manifest.get("users"), dict):
        return []
    out = []
    for uname, info in manifest["users"].items():
        if not isinstance(info, dict):
            continue
        out.append({
            "username": uname,
            "is_admin": bool(info.get("is_admin", False)),
            "can_sync": bool(info.get("is_admin", False) or info.get("can_sync", False)),
            "assigned_shots": sorted({s.replace("\\", "/").strip("/") for s in info.get("assigned_shots", []) if "/" in str(s)}),
        })
    return sorted(out, key=lambda x: x["username"].lower())


def policy_fingerprint(pol):
    raw = json.dumps({
        "u": pol.get("username", ""),
        "a": pol.get("is_admin", False),
        "c": pol.get("can_sync", False),
        "s": pol.get("assigned_shots", []),
        "f": pol.get("sync_folders", []),
        "k": pol.get("sync_keywords", []),
    }, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def path_allowed_by_policy(rel_path, policy, render_bypass=False):
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts or parts[0].lower() in SKIP_TOP_DIRS:
        return False
    if parts[-1].lower() in SKIP_FILES:
        return False
    if norm.lower() == "project_info.json":
        return False

    # .jarvis_render_queue must always be allowed for all artists/users regardless of folder/shot permissions
    if parts[0].lower() == ".jarvis_render_queue":
        return True

    # Farm Render Bypass: registered studio users can pull/push ANY shot (assigned or unassigned)
    # and .jarvis_render_queue metadata for distributed farm rendering.
    if render_bypass and not policy.get("unregistered"):
        return True

    if policy.get("is_admin"):
        return True
    if not policy.get("can_sync"):
        return False

    if len(parts) < 2:
        return False

    shot_key = f"{parts[0]}/{parts[1]}".lower()
    allowed_shots = {s.replace("\\", "/").strip("/").lower() for s in policy.get("assigned_shots", [])}
    if shot_key not in allowed_shots:
        return False

    folders = policy.get("sync_folders", [])
    keywords = policy.get("sync_keywords", [])
    if not folders and not keywords:
        return True

    if len(parts) < 3:
        return False

    sub_folder = parts[2].lower()
    for f in folders:
        if sub_folder == f.lower():
            return True
    for kw in keywords:
        pat = kw.lower() if ("*" in kw or "?" in kw) else f"*{kw.lower()}*"
        if fnmatch.fnmatch(sub_folder, pat):
            return True
    return False


def matches_exclude_filters(rel_path, filters):
    low = rel_path.replace("\\", "/").lower()
    if filters.get("caches") and (low.endswith(".bgeo.sc") or low.endswith(".vdb") or low.endswith(".sim")):
        return True
    if filters.get("abc") and low.endswith(".abc"):
        return True
    if filters.get("usd") and (low.endswith(".usd") or low.endswith(".usda") or low.endswith(".usdc")):
        return True
    if filters.get("renders") and (
        "/render/" in low or low.endswith(".exr") or low.endswith(".png") or low.endswith(".jpg") or low.endswith(".jpeg")
    ):
        return True
    if filters.get("plates") and ("/plate/" in low or "/plate_mov/" in low):
        return True

    raw_kws = filters.get("ignore_keywords", "")
    if isinstance(raw_kws, str):
        kw_list = [k.strip().lower() for k in raw_kws.split(",") if k.strip()]
    elif isinstance(raw_kws, list):
        kw_list = [str(k).strip().lower() for k in raw_kws if str(k).strip()]
    else:
        kw_list = []

    for kw in kw_list:
        if "*" in kw or "?" in kw:
            if fnmatch.fnmatch(low, kw) or fnmatch.fnmatch(os.path.basename(low), kw):
                return True
        elif kw in low:
            return True

    return False


def scan_project_files(policy, filters=None, selected_shots=None, subfolders=None, render_bypass=False):
    filters = filters or {}
    sel_set = {s.replace("\\", "/").strip("/").lower() for s in selected_shots} if selected_shots is not None else None
    sub_set = {f.strip().strip("/\\").lower() for f in subfolders if str(f).strip()} if subfolders else None
    result = {}

    for root, dirs, files in os.walk(PROJECT_DIR):
        rel_root = os.path.relpath(root, PROJECT_DIR).replace("\\", "/")
        if rel_root == ".":
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_TOP_DIRS]
            rel_root = ""
        else:
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_TOP_DIRS]

        for fn in files:
            if fn.lower() in SKIP_FILES:
                continue
            rel = f"{rel_root}/{fn}" if rel_root else fn
            parts = rel.split("/")
            is_queue_file = parts[0].lower() == ".jarvis_render_queue"
            if not path_allowed_by_policy(rel, policy, render_bypass=render_bypass):
                continue
            if not is_queue_file and matches_exclude_filters(rel, filters):
                continue
            if not is_queue_file:
                if sel_set is not None and len(parts) >= 2:
                    if f"{parts[0]}/{parts[1]}".lower() not in sel_set:
                        continue
                if sub_set is not None and len(parts) >= 3:
                    if parts[2].lower() not in sub_set:
                        continue
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
                result[rel] = {"size": st.st_size, "mtime": int(st.st_mtime)}
            except OSError:
                pass
    return result


def get_admin_shots_catalog(artist_pol):
    info = load_json_safe(os.path.join(PROJECT_DIR, "project_info.json"), {})
    seqs = info.get("sequences", {}) if isinstance(info, dict) else {}
    assigned_set = {s.lower() for s in artist_pol.get("assigned_shots", [])}
    rows = []

    for seq in sorted(seqs.keys()):
        for shot in seqs[seq]:
            shot_rel = f"{seq}/{shot}"
            shot_dir = os.path.join(PROJECT_DIR, seq, shot)
            subfolders = []
            if os.path.isdir(shot_dir):
                try:
                    subfolders = sorted([
                        d for d in os.listdir(shot_dir)
                        if os.path.isdir(os.path.join(shot_dir, d)) and not d.startswith(".")
                    ])
                except OSError:
                    pass
            has_shot = artist_pol.get("is_admin") or (artist_pol.get("can_sync") and shot_rel.lower() in assigned_set)
            rows.append({
                "seq": seq,
                "shot": shot,
                "shot_path": shot_rel,
                "folders": subfolders,
                "has_access": has_shot,
                "allowed_folders": artist_pol.get("sync_folders", []) if has_shot else [],
            })
    return rows


# =========================================================================
# CLOUD RELAY WORKERS (ADMIN, KEEP-ALIVE) + LAN & RELAY DISCOVERY (ARTIST)
# =========================================================================

def get_effective_local_policy():
    active_user = get_active_username()
    manifest = load_local_manifest()
    pol = evaluate_policy_for_user(active_user, manifest)
    if not pol.get("is_admin"):
        try:
            scfg = studio_config.load_studio_config()
            if (
                scfg.get("configured")
                and str(scfg.get("role") or "").strip().lower() == "admin"
                and str(scfg.get("username") or "").strip().lower() == str(active_user or "").strip().lower()
            ):
                pol["is_admin"] = True
                pol["can_sync"] = True
                pol["unregistered"] = False
        except Exception:
            pass
    if pol.get("tracker_ready"):
        persist_shared_session(pol)
    return pol


def admin_relay_worker_loop(worker_id):
    hostname = socket.gethostname()

    while True:
        try:
            pol = get_effective_local_policy()
            if not pol.get("is_admin"):
                time.sleep(5)
                continue

            r_scheme, r_host, r_port = _get_relay_endpoint()
            qs = urllib.parse.urlencode({
                "studio_id": STUDIO_ID,
                "project": PROJECT_NAME,
                "admin_user": pol["username"],
                "hostname": hostname,
                "role": "admin",
            })
            status, hdrs, req_body = http_keepalive_request(
                r_scheme, r_host, r_port, "GET", f"/relay/admin/poll?{qs}",
                headers={"X-Studio-Id": STUDIO_ID}, timeout=35.0
            )
            RELAY_STATUS.update({"connected": True, "last_ok": time.time(), "error": ""})
            if status == 204 or status != 200:
                continue

            req_id = hdrs.get("x-req-id") or ""
            if not req_id:
                continue

            method = (hdrs.get("x-relay-method") or "GET").upper()
            sync_path = hdrs.get("x-relay-path") or "/sync/ping"
            local_headers = {
                "Content-Type": hdrs.get("content-type") or "application/octet-stream",
                "X-Jarvis-User": hdrs.get("x-jarvis-user") or "",
                "X-Jarvis-Project": hdrs.get("x-jarvis-project") or PROJECT_NAME,
                "X-Jarvis-Machine": hdrs.get("x-jarvis-machine") or "",
                "X-Studio-Id": hdrs.get("x-studio-id") or STUDIO_ID,
                "X-Client-IP": hdrs.get("x-client-ip") or "",
                "X-Compressed": hdrs.get("x-compressed") or "",
                "X-Accept-Compressed": hdrs.get("x-accept-compressed") or "",
                "X-Render-Bypass": hdrs.get("x-render-bypass") or "",
            }

            try:
                l_status, l_hdrs, l_body = http_keepalive_request(
                    "http", "127.0.0.1", PORT, method, sync_path,
                    body=(req_body if method == "POST" else None),
                    headers=local_headers, timeout=60.0
                )
                reply_ctype = l_hdrs.get("content-type") or "application/octet-stream"
                reply_comp = l_hdrs.get("x-compressed") or ""
            except Exception as ex:
                l_status = 500
                reply_ctype = "application/json"
                reply_comp = ""
                l_body = json.dumps({"ok": False, "error": str(ex)}).encode("utf-8")

            http_keepalive_request(
                r_scheme, r_host, r_port, "POST", "/relay/admin/reply",
                body=l_body,
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Req-Id": req_id,
                    "X-Reply-Status": str(l_status),
                    "X-Reply-Content-Type": reply_ctype,
                    "X-Compressed": reply_comp,
                },
                timeout=45.0,
            )

        except Exception as e:
            RELAY_STATUS.update({"connected": False, "error": str(e)})
            time.sleep(3)


def admin_beacon_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    while True:
        try:
            pol = get_effective_local_policy()
            if pol.get("is_admin"):
                msg = json.dumps({
                    "service": "jarvis_sync_admin",
                    "studio_id": STUDIO_ID,
                    "project": PROJECT_NAME,
                    "admin_user": pol["username"],
                    "hostname": socket.gethostname(),
                    "ip": get_local_ip(),
                    "port": PORT,
                }).encode("utf-8")
                sock.sendto(msg, ("255.255.255.255", DISCOVERY_PORT))
        except Exception:
            pass
        time.sleep(4)


def discovery_listener_loop():
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", DISCOVERY_PORT))
        sock.settimeout(2.0)
    except Exception:
        return

    my_ip = get_local_ip()
    while True:
        try:
            raw, addr = sock.recvfrom(4096)
            info = json.loads(raw.decode("utf-8"))
            if info.get("service") != "jarvis_sync_admin":
                continue
            if str(info.get("project", "")).lower() != PROJECT_NAME.lower():
                continue
            if str(info.get("studio_id", "default")).lower() != STUDIO_ID.lower():
                continue
            ip = info.get("ip") or addr[0]
            if ip == my_ip and info.get("hostname") == socket.gethostname():
                continue
            formatted = format_host_port(ip, info.get("port", PORT))
            with STATE_LOCK:
                DISCOVERED_ADMINS[formatted] = {
                    "address": formatted,
                    "ip": ip,
                    "port": info.get("port", PORT),
                    "admin_user": info.get("admin_user", "admin"),
                    "hostname": info.get("hostname", ip),
                    "project": info.get("project", PROJECT_NAME),
                    "online": True,
                    "last_seen": time.time(),
                    "source": "LAN Direct",
                }
        except socket.timeout:
            continue
        except Exception:
            time.sleep(1)


def fetch_relay_admins():
    r_scheme, r_host, r_port = _get_relay_endpoint()
    try:
        qs = urllib.parse.urlencode({"studio_id": STUDIO_ID, "project": PROJECT_NAME, "role": "admin"})
        status, _, raw = http_keepalive_request(
            r_scheme, r_host, r_port, "GET", f"/relay/admins?{qs}",
            headers={"X-Studio-Id": STUDIO_ID}, timeout=8.0
        )
        if status == 200:
            data = json.loads(raw.decode("utf-8"))
            if data.get("ok"):
                out = []
                for a in data.get("admins", []):
                    out.append({
                        "address": f"relay:{a['admin_key']}",
                        "admin_user": a.get("admin_user", "admin"),
                        "hostname": a.get("hostname", "Admin"),
                        "project": a.get("project", PROJECT_NAME),
                        "online": True,
                        "last_seen": time.time(),
                        "source": "Cloud Relay",
                    })
                return out
    except Exception:
        pass
    return []


def get_online_admins():
    now = time.time()
    result = {}

    with STATE_LOCK:
        for addr, info in list(DISCOVERED_ADMINS.items()):
            if now - info.get("last_seen", 0) <= 20:
                result[addr] = dict(info)
            else:
                del DISCOVERED_ADMINS[addr]

    for ra in fetch_relay_admins():
        result[ra["address"]] = ra

    return sorted(result.values(), key=lambda x: (not x["online"], x["source"] != "LAN Direct", x["hostname"]))


def pick_primary_admin(preferred_addr=None):
    admins = [a for a in get_online_admins() if a.get("online")]
    if not admins:
        return None
    if preferred_addr:
        for a in admins:
            if a["address"] == preferred_addr:
                return a
    return admins[0]


# =========================================================================
# UNIFIED KEEP-ALIVE TRANSPORT (DIRECT LAN OR CLOUD RELAY)
# =========================================================================

def peer_request_raw(peer_addr, endpoint, body=None, method="GET", content_type="application/json", extra_headers=None, timeout=45.0):
    base_headers = {
        "X-Jarvis-User": get_active_username(),
        "X-Jarvis-Project": PROJECT_NAME,
        "X-Jarvis-Machine": socket.gethostname(),
        "X-Jarvis-Lan-IP": get_local_lan_ip(),
        "X-Studio-Id": STUDIO_ID,
        "Content-Type": content_type,
    }
    if extra_headers:
        base_headers.update(extra_headers)

    if is_relay_addr(peer_addr):
        admin_key = peer_addr[len("relay:"):]
        base_headers["X-Relay-Target"] = admin_key
        base_headers["X-Relay-Method"] = method
        base_headers["X-Relay-Path"] = endpoint
        r_scheme, r_host, r_port = _get_relay_endpoint()
        status, hdrs, raw = http_keepalive_request(
            r_scheme, r_host, r_port, "POST", "/relay/forward",
            body=(body if body is not None else b""),
            headers=base_headers, timeout=timeout
        )
    else:
        host, port = split_host_port(peer_addr)
        try:
            with socket.create_connection((host, port), timeout=5.0):
                pass
        except OSError as e:
            raise RuntimeError(
                f"Cannot reach {host}:{port} directly ({e}). "
                "Remote artists behind NAT/firewall must click 'Sync Now' from their own Sync Manager (via Cloud Relay)."
            )
        status, hdrs, raw = http_keepalive_request(
            "http", host, port, method, endpoint,
            body=(body if method == "POST" else None),
            headers=base_headers, timeout=timeout
        )

    if status >= 400:
        msg = f"HTTP {status}"
        try:
            err_json = json.loads(raw.decode("utf-8"))
            if err_json.get("error"):
                msg = err_json["error"]
        except Exception:
            pass
        raise RuntimeError(msg)

    return status, hdrs, raw


def peer_api_json(peer_addr, endpoint, payload=None, method="GET", extra_headers=None, timeout=20.0):
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        method = "POST"
    _, _, raw = peer_request_raw(
        peer_addr, endpoint, body=body, method=method,
        content_type="application/json", extra_headers=extra_headers, timeout=timeout
    )
    return json.loads(raw.decode("utf-8"))


# =========================================================================
# ALWAYS-SYNC project_info.json & 60-SECOND KILL-SWITCH MONITOR
# =========================================================================

CACHED_REMOTE_POLICY = {"policy": None, "fp": "", "checked_at": 0, "admin_addr": ""}


def sync_project_info_from_admin(admin_addr):
    try:
        res = peer_api_json(admin_addr, "/sync/project_info", timeout=10.0)
        if not res.get("ok") or not isinstance(res.get("data"), dict):
            return False
        remote_info = res["data"]
        local_path = os.path.join(PROJECT_DIR, "project_info.json")
        local_info = load_json_safe(local_path, None)
        if local_info != remote_info:
            save_json_atomic(local_path, remote_info)
            return True
    except Exception:
        pass
    return False


def get_current_policy():
    local_pol = get_effective_local_policy()
    if local_pol.get("is_admin"):
        return local_pol
    with STATE_LOCK:
        if CACHED_REMOTE_POLICY["policy"]:
            return CACHED_REMOTE_POLICY["policy"]
    return local_pol


def background_policy_monitor_loop():
    while True:
        try:
            local_pol = get_effective_local_policy()
            if local_pol.get("is_admin"):
                with STATE_LOCK:
                    if SYNC_JOB.get("revoked_notice"):
                        SYNC_JOB["revoked_notice"] = ""
                    if SYNC_JOB.get("status") == "Stopped (Access Revoked)":
                        SYNC_JOB["status"] = "Idle"
            else:
                admin = pick_primary_admin(CACHED_REMOTE_POLICY.get("admin_addr"))
                new_pol = None
                if admin:
                    sync_project_info_from_admin(admin["address"])
                    try:
                        res = peer_api_json(admin["address"], "/sync/policy", timeout=10.0)
                        if res.get("ok") and isinstance(res.get("policy"), dict):
                            new_pol = res["policy"]
                            CACHED_REMOTE_POLICY["admin_addr"] = admin["address"]
                            persist_shared_session(new_pol)
                    except Exception:
                        pass
                if new_pol is None:
                    new_pol = local_pol

                new_fp = policy_fingerprint(new_pol)
                with STATE_LOCK:
                    old_pol = CACHED_REMOTE_POLICY["policy"]
                    old_fp = CACHED_REMOTE_POLICY["fp"]
                    CACHED_REMOTE_POLICY["policy"] = new_pol
                    CACHED_REMOTE_POLICY["fp"] = new_fp
                    CACHED_REMOTE_POLICY["checked_at"] = time.time()

                    if new_pol.get("is_admin") or new_pol.get("can_sync"):
                        if SYNC_JOB.get("revoked_notice"):
                            SYNC_JOB["revoked_notice"] = ""
                        if SYNC_JOB.get("status") == "Stopped (Access Revoked)":
                            SYNC_JOB["status"] = "Idle"

                    revoked_now = (
                        bool(new_pol.get("tracker_ready"))
                        and (not new_pol.get("is_admin"))
                        and (not new_pol.get("can_sync"))
                        and (old_pol is not None and bool(old_pol.get("can_sync")))
                    )
                    scope_changed = bool(old_fp and old_fp != new_fp)

                    if revoked_now or (scope_changed and SYNC_JOB["running"]):
                        TRANSFER_CANCEL.set()
                        if not new_pol.get("can_sync"):
                            SYNC_JOB["revoked_notice"] = "Admin revoked your Sync Access. All running transfers were stopped immediately."
                            SYNC_JOB["status"] = "Stopped (Access Revoked)"
                            log_history("Access Revoked", "Sync stopped immediately by background policy check.")
                        else:
                            SYNC_JOB["revoked_notice"] = "Admin updated your folder/shot permissions. Active sync stopped to enforce new scope."
                            SYNC_JOB["status"] = "Stopped (Permissions Changed)"
                            log_history("Policy Updated", "Active sync halted to apply updated Admin permissions.")
        except Exception:
            pass

        time.sleep(POLICY_CHECK_INTERVAL)


# =========================================================================
# PARALLEL MULTI-STREAM SYNC ENGINE (6 STREAMS, 4 MB CHUNKS + ZLIB)
# =========================================================================

def compute_sync_plan(target_addr, mode, filters, selected_shots, subfolders=None, render_bypass=False):
    local_pol = get_effective_local_policy()
    is_admin_initiator = bool(local_pol.get("is_admin"))

    if not is_admin_initiator:
        sync_project_info_from_admin(target_addr)

    extra_hdrs = {"X-Render-Bypass": "1"} if render_bypass else None
    resp = peer_api_json(target_addr, "/sync/manifest", payload={
        "filters": filters,
        "selected_shots": selected_shots,
        "subfolders": subfolders,
        "render_bypass": render_bypass,
    }, extra_headers=extra_hdrs, timeout=30.0)
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or "Remote machine denied manifest request.")

    remote_pol = resp.get("policy", {})
    if not is_admin_initiator:
        with STATE_LOCK:
            CACHED_REMOTE_POLICY["policy"] = remote_pol
            CACHED_REMOTE_POLICY["fp"] = policy_fingerprint(remote_pol)
            CACHED_REMOTE_POLICY["checked_at"] = time.time()
        if not render_bypass and not remote_pol.get("can_sync") and not remote_pol.get("is_admin"):
            raise RuntimeError("Sync Access is disabled by Admin.")
        scan_pol = remote_pol
    else:
        scan_pol = remote_pol if remote_pol.get("tracker_ready") else local_pol

    remote_files = resp.get("files", {})
    local_files = scan_project_files(
        scan_pol, filters=filters, selected_shots=selected_shots,
        subfolders=subfolders, render_bypass=render_bypass
    )

    plan = []
    same_size_candidates = []
    all_paths = sorted(set(remote_files.keys()) | set(local_files.keys()))

    for rel in all_paths:
        r_meta = remote_files.get(rel)
        l_meta = local_files.get(rel)

        if r_meta and not l_meta:
            if mode in ("two_way", "pull"):
                plan.append({"rel": rel, "action": "pull", "size": r_meta["size"], "mtime": r_meta["mtime"], "reason": "new"})
        elif l_meta and not r_meta:
            if mode in ("two_way", "push"):
                plan.append({"rel": rel, "action": "push", "size": l_meta["size"], "mtime": l_meta["mtime"], "reason": "new"})
        elif r_meta and l_meta:
            mtime_diff = r_meta["mtime"] - l_meta["mtime"]
            if r_meta["size"] != l_meta["size"]:
                if mtime_diff >= 0 and mode in ("two_way", "pull"):
                    plan.append({"rel": rel, "action": "pull", "size": r_meta["size"], "mtime": r_meta["mtime"], "reason": "modified"})
                elif mtime_diff < 0 and mode in ("two_way", "push"):
                    plan.append({"rel": rel, "action": "push", "size": l_meta["size"], "mtime": l_meta["mtime"], "reason": "modified"})
            elif abs(mtime_diff) > 2:
                same_size_candidates.append((rel, r_meta, l_meta, mtime_diff))

    if same_size_candidates:
        try:
            hash_resp = peer_api_json(
                target_addr,
                "/sync/hashes",
                payload={"paths": [c[0] for c in same_size_candidates], "render_bypass": render_bypass},
                extra_headers=extra_hdrs,
                timeout=35.0,
            )
            remote_hashes = hash_resp.get("hashes", {}) if hash_resp.get("ok") else {}
        except Exception:
            remote_hashes = {}

        for rel, r_meta, l_meta, mtime_diff in same_size_candidates:
            r_hash = remote_hashes.get(rel)
            if r_hash:
                l_path = safe_project_join(rel)
                if l_path and os.path.isfile(l_path) and file_sha256(l_path) == r_hash:
                    try:
                        os.utime(l_path, (r_meta["mtime"], r_meta["mtime"]))
                    except OSError:
                        pass
                    continue
            if mtime_diff > 2 and mode in ("two_way", "pull"):
                plan.append({"rel": rel, "action": "pull", "size": r_meta["size"], "mtime": r_meta["mtime"], "reason": "modified"})
            elif mtime_diff < -2 and mode in ("two_way", "push"):
                plan.append({"rel": rel, "action": "push", "size": l_meta["size"], "mtime": l_meta["mtime"], "reason": "modified"})

    return plan, scan_pol


def download_file_from_peer(target_addr, rel_path, expected_mtime, expected_size=0, render_bypass=False):
    dest = safe_project_join(rel_path)
    if not dest:
        raise RuntimeError(f"Unsafe path blocked: {rel_path}")

    encoded = urllib.parse.quote(rel_path)
    os.makedirs(STAGING_DIR, exist_ok=True)
    part_path = os.path.join(STAGING_DIR, f"dl_{uuid.uuid4().hex}.part")
    bytes_written = 0
    hdrs_extra = {"X-Accept-Compressed": "zlib"}
    if render_bypass:
        hdrs_extra["X-Render-Bypass"] = "1"

    try:
        offset = 0
        with open(part_path, "wb") as out:
            while True:
                if TRANSFER_CANCEL.is_set():
                    raise InterruptedError("Transfer aborted (stopped or access revoked).")
                ep = f"/sync/download_chunk?path={encoded}&offset={offset}&size={CHUNK_SIZE}"
                _, hdrs, raw = peer_request_raw(
                    target_addr,
                    ep,
                    method="GET",
                    content_type="application/octet-stream",
                    extra_headers=hdrs_extra,
                    timeout=60.0,
                )
                if not raw:
                    break
                chunk = zlib.decompress(raw) if hdrs.get("x-compressed") == "zlib" else raw
                out.write(chunk)
                n = len(chunk)
                offset += n
                bytes_written += n
                with STATE_LOCK:
                    SYNC_JOB["bytes_done"] += n
                if n < CHUNK_SIZE or (expected_size > 0 and offset >= expected_size):
                    break

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(part_path, dest)
        if expected_mtime:
            try:
                os.utime(dest, (expected_mtime, expected_mtime))
            except OSError:
                pass
        return bytes_written
    except Exception:
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except OSError:
                pass
        raise


def upload_file_to_peer(target_addr, rel_path, render_bypass=False):
    src = safe_project_join(rel_path)
    if not src or not os.path.isfile(src):
        raise RuntimeError(f"Local file missing: {rel_path}")

    file_size = os.path.getsize(src)
    mtime = int(os.path.getmtime(src))
    encoded = urllib.parse.quote(rel_path)
    upload_id = uuid.uuid4().hex[:12]

    with open(src, "rb") as f:
        offset = 0
        while True:
            if TRANSFER_CANCEL.is_set():
                raise InterruptedError("Transfer aborted (stopped or access revoked).")
            raw_chunk = f.read(CHUNK_SIZE)
            is_last = (offset + len(raw_chunk) >= file_size)
            wire_chunk, comp_tag = maybe_compress(raw_chunk, rel_path)
            ep = f"/sync/upload_chunk?path={encoded}&uid={upload_id}&offset={offset}&final={1 if is_last else 0}&mtime={mtime}"
            hdrs_extra = {}
            if comp_tag:
                hdrs_extra["X-Compressed"] = comp_tag
            if render_bypass:
                hdrs_extra["X-Render-Bypass"] = "1"
            _, _, raw = peer_request_raw(
                target_addr,
                ep,
                body=wire_chunk,
                method="POST",
                content_type="application/octet-stream",
                extra_headers=hdrs_extra or None,
                timeout=60.0,
            )
            res = json.loads(raw.decode("utf-8"))
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "Remote machine rejected upload.")

            offset += len(raw_chunk)
            with STATE_LOCK:
                SYNC_JOB["bytes_done"] += len(raw_chunk)

            if is_last or not raw_chunk:
                break
    return file_size


def run_sync_worker(target_addr, mode, filters, selected_shots, subfolders=None, render_bypass=False):
    TRANSFER_CANCEL.clear()
    start_ts = time.time()
    with STATE_LOCK:
        SYNC_JOB.update({
            "running": True,
            "mode": mode,
            "status": "Comparing files...",
            "current_file": "",
            "files_done": 0,
            "files_total": 0,
            "bytes_done": 0,
            "bytes_total": 0,
            "speed_bps": 0.0,
            "eta_sec": 0.0,
            "last_error": "",
            "revoked_notice": "",
            "queue": [],
        })

    try:
        plan, _ = compute_sync_plan(
            target_addr, mode, filters, selected_shots,
            subfolders=subfolders, render_bypass=render_bypass
        )
        total_bytes = sum(item["size"] for item in plan)

        with STATE_LOCK:
            SYNC_JOB["files_total"] = len(plan)
            SYNC_JOB["bytes_total"] = total_bytes
            SYNC_JOB["queue"] = [dict(x, state="queued") for x in plan]
            SYNC_JOB["status"] = "Up to date!" if not plan else f"Syncing {len(plan)} file(s) ({MAX_WORKERS} streams)..."

        if not plan:
            if not render_bypass:
                log_history("Sync Checked", f"Already up to date with {target_addr}.")
            return {"ok": True, "pulled": 0, "pushed": 0}

        pulled = 0
        pushed = 0

        def _transfer_one(idx, item):
            if TRANSFER_CANCEL.is_set():
                raise InterruptedError("Sync stopped.")
            rel = item["rel"]
            act = item["action"]
            with STATE_LOCK:
                SYNC_JOB["current_file"] = f"{'↓' if act == 'pull' else '↑'} {rel}"
                if idx < len(SYNC_JOB["queue"]):
                    SYNC_JOB["queue"][idx]["state"] = "syncing"

            if act == "pull":
                download_file_from_peer(
                    target_addr, rel, item.get("mtime", 0), item.get("size", 0),
                    render_bypass=render_bypass
                )
            else:
                upload_file_to_peer(target_addr, rel, render_bypass=render_bypass)

            elapsed = max(0.1, time.time() - start_ts)
            with STATE_LOCK:
                SYNC_JOB["files_done"] += 1
                if idx < len(SYNC_JOB["queue"]):
                    SYNC_JOB["queue"][idx]["state"] = "done"
                spd = SYNC_JOB["bytes_done"] / elapsed
                SYNC_JOB["speed_bps"] = spd
                rem = max(0, SYNC_JOB["bytes_total"] - SYNC_JOB["bytes_done"])
                SYNC_JOB["eta_sec"] = (rem / spd) if spd > 100 else 0.0
            return act

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = [pool.submit(_transfer_one, i, item) for i, item in enumerate(plan)]
            for fut in as_completed(futures):
                act = fut.result()
                if act == "pull":
                    pulled += 1
                else:
                    pushed += 1

        with STATE_LOCK:
            SYNC_JOB["status"] = f"Completed ({pulled} pulled, {pushed} pushed)"
            SYNC_JOB["current_file"] = ""
            SYNC_JOB["eta_sec"] = 0.0
        tag = "Farm Render Sync" if render_bypass else "Sync Complete"
        log_history(tag, f"Pulled {pulled}, Pushed {pushed} file(s) via {target_addr}.")
        return {"ok": True, "pulled": pulled, "pushed": pushed}

    except InterruptedError as e:
        TRANSFER_CANCEL.set()
        with STATE_LOCK:
            if not SYNC_JOB["revoked_notice"]:
                SYNC_JOB["status"] = "Stopped by user"
            SYNC_JOB["last_error"] = str(e)
        return {"ok": False, "error": str(e)}
    except Exception as e:
        TRANSFER_CANCEL.set()
        with STATE_LOCK:
            SYNC_JOB["last_error"] = str(e)
            SYNC_JOB["status"] = "Error"
        log_history("Sync Error", str(e))
        return {"ok": False, "error": str(e)}
    finally:
        with STATE_LOCK:
            SYNC_JOB["running"] = False
            SYNC_JOB["speed_bps"] = 0.0


# =========================================================================
# ACCESS REQUESTS (MULTI-ADMIN SUPPORT, STORED IN .temp/access_requests.json)
# =========================================================================

def load_requests():
    data = load_json_safe(REQUESTS_FILE, [])
    return data if isinstance(data, list) else []


def save_requests(reqs):
    save_json_atomic(REQUESTS_FILE, reqs[:200])


def grant_access_in_manifest(username, shot_path, folder_name):
    manifest = load_local_manifest() or {"users": {}}
    users = manifest.setdefault("users", {})
    matched_key = next((k for k in users.keys() if k.lower() == username.lower()), username)
    entry = users.setdefault(matched_key, {
        "is_admin": False,
        "can_sync": True,
        "assigned_shots": [],
        "sync_folders": [],
        "sync_keywords": [],
    })
    entry["can_sync"] = True

    if shot_path and "/" in shot_path:
        norm_shot = shot_path.replace("\\", "/").strip("/")
        if norm_shot not in entry.setdefault("assigned_shots", []):
            entry["assigned_shots"].append(norm_shot)

    if folder_name:
        clean_f = folder_name.strip().strip("/\\")
        if clean_f and clean_f.lower() != "all":
            if clean_f not in entry.setdefault("sync_folders", []):
                entry["sync_folders"].append(clean_f)

    save_json_atomic(SYNC_ACCESS_FILE, manifest)


# =========================================================================
# MODERN FAST WEB UI
# =========================================================================

HTML_UI = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Jarvis Pipe — Direct Sync Manager</title>
<style>
  :root {
    --bg: #0f1117; --panel: #161922; --card: #1d212e; --border: #2a3040;
    --accent: #0ea5e9; --accent-h: #0284c7; --green: #22c55e; --amber: #f59e0b; --red: #ef4444;
    --text: #f1f5f9; --muted: #94a3b8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: 'Segoe UI', system-ui, sans-serif; background: var(--bg); color: var(--text); display: flex; height: 100vh; overflow: hidden; font-size: 13px; }

  #sidebar { width: 340px; background: var(--panel); border-right: 1px solid var(--border); padding: 16px; display: flex; flex-direction: column; gap: 12px; overflow-y: auto; flex-shrink: 0; }
  #main { flex: 1; display: flex; flex-direction: column; padding: 16px 20px; gap: 14px; overflow: hidden; }

  .brand { display: flex; align-items: center; justify-content: space-between; }
  .brand-title { font-size: 17px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  .pill { font-size: 10px; font-weight: 700; padding: 2px 8px; border-radius: 99px; text-transform: uppercase; letter-spacing: .5px; }
  .pill-admin { background: rgba(34,197,94,.16); color: #4ade80; border: 1px solid #16a34a; }
  .pill-artist { background: rgba(14,165,233,.16); color: #38bdf8; border: 1px solid #0284c7; }
  .pill-locked { background: rgba(239,68,68,.16); color: #f87171; border: 1px solid #dc2626; }

  .box { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .box-title { font-size: 11px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: .8px; margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; }

  .chip { display: inline-block; background: #0f172a; border: 1px solid #334155; color: #cbd5e1; padding: 2px 7px; border-radius: 4px; font-size: 11px; margin: 2px 3px 2px 0; font-family: Consolas, monospace; }
  .chip.kw { border-color: #0d9488; color: #5eead4; }

  .chk-row { display: flex; align-items: center; gap: 8px; margin: 6px 0; cursor: pointer; color: #e2e8f0; }
  .chk-row input { accent-color: var(--accent); width: 15px; height: 15px; cursor: pointer; }

  .input { background: #0c0e14; border: 1px solid #334155; color: #fff; padding: 7px 9px; border-radius: 5px; font-size: 12px; width: 100%; outline: none; }
  .input:focus { border-color: var(--accent); }
  select.input { cursor: pointer; }

  .btn { border: none; border-radius: 6px; padding: 8px 14px; font-weight: 600; font-size: 12px; cursor: pointer; color: #fff; background: #2d3548; transition: .15s; display: inline-flex; align-items: center; gap: 6px; }
  .btn:hover { filter: brightness(1.12); }
  .btn:disabled { opacity: .45; cursor: not-allowed; }
  .btn-primary { background: var(--accent); }
  .btn-green { background: #16a34a; }
  .btn-red { background: #dc2626; }
  .btn-sm { padding: 4px 9px; font-size: 11px; }

  .tree-wrap { flex: 1; min-height: 120px; overflow-y: auto; }
  .tree-shots { margin-left: 18px; border-left: 1px solid #334155; padding-left: 10px; margin-top: 4px; }
  .shot-row { display: flex; justify-content: space-between; align-items: center; margin: 4px 0; }

  .alert-banner { padding: 12px 14px; border-radius: 8px; display: none; font-weight: 600; }
  .alert-red { background: rgba(239,68,68,.15); border: 1px solid #dc2626; color: #fecaca; }
  .alert-amber { background: rgba(245,158,11,.15); border: 1px solid #d97706; color: #fde68a; }

  .top-cards { display: grid; grid-template-columns: 1.35fr 1.05fr; gap: 12px; flex-shrink: 0; }
  .prog-track { width: 100%; height: 10px; background: #0c0e14; border-radius: 99px; overflow: hidden; border: 1px solid var(--border); margin: 8px 0; }
  .prog-bar { height: 100%; background: linear-gradient(90deg, #0ea5e9, #38bdf8); width: 0%; transition: width .25s; }

  .tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); padding-bottom: 8px; flex-shrink: 0; }
  .tab-btn { background: transparent; color: var(--muted); border: 1px solid transparent; padding: 7px 14px; border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 12px; }
  .tab-btn.active { background: var(--card); color: #fff; border-color: var(--border); }
  .badge-cnt { background: var(--red); color: #fff; font-size: 10px; padding: 1px 6px; border-radius: 99px; margin-left: 5px; }

  .tab-panel { display: none; flex: 1; overflow-y: auto; }
  .tab-panel.active { display: flex; flex-direction: column; gap: 12px; }

  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; color: var(--muted); font-weight: 600; padding: 8px 6px; border-bottom: 1px solid var(--border); font-size: 11px; text-transform: uppercase; }
  td { padding: 7px 6px; border-bottom: 1px solid #1f2433; }

  .grp-row { background: #141824; cursor: pointer; user-select: none; }
  .grp-row:hover { background: #1c2233; }
  .grp-child td:nth-child(2) { padding-left: 26px; color: #cbd5e1; }

  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; }
  .dot-on { background: var(--green); box-shadow: 0 0 6px var(--green); }
  .dot-off { background: #64748b; }

  .admin-row { display: flex; justify-content: space-between; align-items: center; padding: 6px 8px; background: #11141d; border: 1px solid var(--border); border-radius: 6px; margin-bottom: 6px; gap: 8px; }
  .req-grid { display: grid; grid-template-columns: 1fr 1fr 1.5fr auto; gap: 8px; align-items: end; }
  .status-tag { font-size: 10px; font-weight: 700; padding: 2px 7px; border-radius: 4px; text-transform: uppercase; }
  .st-pending { background: rgba(245,158,11,.2); color: #fcd34d; }
  .st-approved { background: rgba(34,197,94,.2); color: #4ade80; }
  .st-denied { background: rgba(239,68,68,.2); color: #f87171; }
</style>
</head>
<body>

<div id="sidebar">
  <div class="brand">
    <div class="brand-title"><span style="color:var(--accent);">⚡</span> Jarvis Sync</div>
    <span id="role-pill" class="pill pill-locked">Loading</span>
  </div>

  <div class="box" id="policy-box">
    <div class="box-title"><span id="user-title">Checking Shot Tracker...</span><span id="proj-badge" style="color:var(--accent);"></span></div>
    <div id="policy-details" style="color:var(--muted); font-size:11px;">Loading permissions...</div>
  </div>

  <div class="box">
    <div class="box-title"><span>Sync Mode &amp; Exclude Filters</span></div>
    <select id="sync-mode" class="input" style="margin-bottom:8px;">
      <option value="two_way">⇄ Two-Way Sync (Pull + Push)</option>
      <option value="pull">↓ Pull Only (Download)</option>
      <option value="push">↑ Push Only (Upload)</option>
    </select>
    <label class="chk-row"><input type="checkbox" id="f-caches"> Exclude Sim Caches (.bgeo.sc, .vdb)</label>
    <label class="chk-row"><input type="checkbox" id="f-abc"> Exclude Alembic (.abc)</label>
    <label class="chk-row"><input type="checkbox" id="f-usd"> Exclude USD (.usd, .usda)</label>
    <label class="chk-row"><input type="checkbox" id="f-renders"> Exclude Renders (.exr, .png, .jpg)</label>
    <label class="chk-row"><input type="checkbox" id="f-plates"> Exclude Plates (plate/)</label>

    <div style="margin-top:10px; padding-top:8px; border-top:1px solid var(--border);">
      <div style="font-size:11px; color:var(--muted); font-weight:600; margin-bottom:4px;">Ignore Keywords (comma-separated):</div>
      <input id="f-keywords" class="input" placeholder="e.g. backup, _bak, temp, .hipnc" oninput="saveIgnoreKeywords()">
    </div>
  </div>

  <div class="box tree-wrap">
    <div class="box-title">
      <span id="tree-hdr">Shot Scope</span>
      <button class="btn btn-sm" onclick="toggleAllShots(true)">All</button>
    </div>
    <div id="tree-container" style="color:var(--muted);">Loading project shots...</div>
  </div>
</div>

<div id="main">
  <div id="revoked-banner" class="alert-banner alert-red"></div>
  <div id="tracker-banner" class="alert-banner alert-amber"></div>

  <div class="top-cards">
    <div class="box">
      <div class="box-title">
        <span>Transfer Control <span id="target-badge" style="color:#4ade80; font-weight:600;"></span></span>
        <span id="sync-state-txt" style="color:var(--accent);">Idle</span>
      </div>
      <div id="curr-file" style="font-family:Consolas,monospace; font-size:11px; color:#cbd5e1; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-height:16px;">Ready to sync.</div>
      <div class="prog-track"><div id="prog-bar" class="prog-bar"></div></div>
      <div style="display:flex; justify-content:space-between; font-size:11px; color:var(--muted); margin-bottom:10px;">
        <span id="prog-files">0 / 0 files</span>
        <span id="prog-speed">0 B/s • ETA --</span>
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button id="btn-sync" class="btn btn-primary" onclick="startSync()">🚀 Sync Now</button>
        <button id="btn-scan" class="btn" onclick="previewChanges()">🔍 Compare Files</button>
        <button id="btn-stop" class="btn btn-red" onclick="stopSync()" disabled>⏹ Stop</button>
      </div>
    </div>

    <div class="box">
      <div class="box-title">
        <span id="conn-title">Connection</span>
        <button class="btn btn-sm" onclick="refreshAll()">⟳</button>
      </div>
      <div id="admins-list" style="max-height:105px; overflow-y:auto;"></div>
    </div>
  </div>

  <div class="tabs">
    <button class="tab-btn active" onclick="switchTab('queue', this)">📦 Sync Queue / Changes</button>
    <button class="tab-btn" onclick="switchTab('requests', this)">📩 Access Requests <span id="req-badge" class="badge-cnt" style="display:none;">0</span></button>
    <button class="tab-btn" id="tab-clients-btn" style="display:none;" onclick="switchTab('clients', this)">💻 Connected Artists</button>
    <button class="tab-btn" onclick="switchTab('history', this)">📜 Sync History &amp; Change Log</button>
  </div>

  <!-- TAB 1: GROUPED QUEUE -->
  <div id="tab-queue" class="tab-panel active">
    <div class="box" style="flex:1; overflow-y:auto;">
      <table>
        <thead><tr><th width="12%">Action</th><th width="58%">Folder / File Path (Click Folder to Expand)</th><th width="14%">Size</th><th width="16%">Status</th></tr></thead>
        <tbody id="queue-body"><tr><td colspan="4" style="text-align:center; color:var(--muted); padding:24px;">Click <b>Compare Files</b> to preview differences or <b>Sync Now</b> to start.</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- TAB 2: ACCESS REQUESTS + ADMIN SHOTS TABLE -->
  <div id="tab-requests" class="tab-panel">
    <div class="box" id="artist-req-form">
      <div class="box-title"><span>Request Shot / Folder / File Access from All Online Admins</span></div>
      <div class="req-grid">
        <div>
          <div style="font-size:11px; color:var(--muted); margin-bottom:4px;">Shot (e.g. seq01/sh010)</div>
          <input id="req-shot" class="input" placeholder="pipe/pipe10">
        </div>
        <div>
          <div style="font-size:11px; color:var(--muted); margin-bottom:4px;">Folder / File Name</div>
          <input id="req-folder" class="input" placeholder="Houdini, nuke, alembic, plate...">
        </div>
        <div>
          <div style="font-size:11px; color:var(--muted); margin-bottom:4px;">Reason / Note</div>
          <input id="req-note" class="input" placeholder="Need latest camera & plate for lighting...">
        </div>
        <button class="btn btn-primary" onclick="submitAccessRequest()">Send Request</button>
      </div>
    </div>

    <div class="box" style="max-height:240px; overflow-y:auto;">
      <div class="box-title">
        <span>Project Shots on Admin System</span>
        <button class="btn btn-sm" onclick="loadAdminShots()">⟳ Refresh Shots</button>
      </div>
      <table>
        <thead><tr><th>Sequence</th><th>Shot</th><th>Available Folders on Admin</th><th>Access</th><th>Action</th></tr></thead>
        <tbody id="admin-shots-body"><tr><td colspan="5" style="text-align:center; color:var(--muted);">Loading shots from Admin...</td></tr></tbody>
      </table>
    </div>

    <div class="box" style="flex:1; overflow-y:auto;">
      <div class="box-title"><span>Access Request Log</span></div>
      <table>
        <thead><tr><th>Time</th><th>Artist</th><th>Shot</th><th>Folder / File</th><th>Note</th><th>Status</th><th>Action</th></tr></thead>
        <tbody id="req-body"><tr><td colspan="7" style="text-align:center; color:var(--muted);">No requests yet.</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- TAB 3: CONNECTED ARTISTS (ADMIN ONLY) -->
  <div id="tab-clients" class="tab-panel">
    <div class="box" style="flex:1; overflow-y:auto;">
      <div class="box-title"><span>Live Connected Artist &amp; Render Blade Machines</span></div>
      <table>
        <thead><tr><th>Artist</th><th>Machine</th><th>IP Address</th><th>Last Activity</th><th>Last Seen</th><th>Sync Target</th></tr></thead>
        <tbody id="clients-body"><tr><td colspan="6" style="text-align:center; color:var(--muted);">No artist machines connected yet.</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- TAB 4: HISTORY -->
  <div id="tab-history" class="tab-panel">
    <div class="box" style="flex:1; overflow-y:auto;">
      <table>
        <thead><tr><th width="18%">Time</th><th width="22%">Machine / User</th><th width="18%">Action</th><th width="42%">Details</th></tr></thead>
        <tbody id="history-body"><tr><td colspan="4" style="text-align:center; color:var(--muted);">No history yet.</td></tr></tbody>
      </table>
    </div>
  </div>
</div>

<script>
let policy = {};
let selectedPeerAddr = "";
let selectedPeerLabel = "";
let lastQueueItems = [];
let lastShotScopeKey = "";
const expandedGroups = new Set();

document.getElementById('f-keywords').value = localStorage.getItem('jarvis-ignore-keywords') || '';
function saveIgnoreKeywords() {
  localStorage.setItem('jarvis-ignore-keywords', document.getElementById('f-keywords').value);
}

function esc(s) {
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function fmtBytes(b) {
  if (!b || b <= 0) return '0 B';
  const k = 1024, u = ['B','KB','MB','GB','TB'];
  const i = Math.min(u.length - 1, Math.floor(Math.log(b) / Math.log(k)));
  return (b / Math.pow(k, i)).toFixed(i ? 1 : 0) + ' ' + u[i];
}
function fmtEta(sec) {
  if (!sec || sec <= 0 || !isFinite(sec)) return '--';
  if (sec < 60) return Math.round(sec) + 's';
  if (sec < 3600) return Math.round(sec / 60) + 'm';
  return (sec / 3600).toFixed(1) + 'h';
}

function switchTab(name, btn) {
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('tab-' + name).classList.add('active');
  if (name === 'requests') loadAdminShots();
}

function getFilters() {
  return {
    caches: document.getElementById('f-caches').checked,
    abc: document.getElementById('f-abc').checked,
    usd: document.getElementById('f-usd').checked,
    renders: document.getElementById('f-renders').checked,
    plates: document.getElementById('f-plates').checked,
    ignore_keywords: document.getElementById('f-keywords').value.trim(),
  };
}

function getSelectedShots() {
  const arr = [];
  document.querySelectorAll('.shot-chk:checked').forEach(c => arr.push(c.dataset.path));
  return arr;
}

function toggleAllShots(checked) {
  document.querySelectorAll('.shot-chk, .seq-chk').forEach(c => c.checked = checked);
}

function isolateShot(path) {
  document.querySelectorAll('.shot-chk, .seq-chk').forEach(c => c.checked = false);
  const el = document.querySelector(`.shot-chk[data-path="${CSS.escape(path)}"]`);
  if (el) el.checked = true;
}

function toggleSeq(seq, checked) {
  document.querySelectorAll(`.shot-chk[data-seq="${CSS.escape(seq)}"]`).forEach(c => c.checked = checked);
}

function toggleGroup(dirKey) {
  if (expandedGroups.has(dirKey)) expandedGroups.delete(dirKey);
  else expandedGroups.add(dirKey);
  renderQueue(lastQueueItems);
}

function selectTargetPeer(addr, label) {
  selectedPeerAddr = addr;
  selectedPeerLabel = label || addr;
  pollState();
}

function prefillRequest(shotPath, folder) {
  document.getElementById('req-shot').value = shotPath || '';
  if (folder) document.getElementById('req-folder').value = folder;
  document.getElementById('req-note').focus();
}

function renderPolicy(p, projName) {
  policy = p;
  document.getElementById('proj-badge').textContent = projName;
  const pill = document.getElementById('role-pill');
  const title = document.getElementById('user-title');
  const det = document.getElementById('policy-details');
  const trackerBanner = document.getElementById('tracker-banner');

  if (!p.tracker_ready) {
    pill.className = 'pill pill-locked'; pill.textContent = 'Tracker Required';
    title.textContent = '@' + p.username;
    det.innerHTML = 'Open <b>Shot Tracking</b> first and log in for this project.';
    trackerBanner.style.display = 'block';
    trackerBanner.textContent = '⚠ Shot Tracker permissions (sync_access.json) not found for this project yet. Open Shot Tracker first.';
    return;
  }
  trackerBanner.style.display = 'none';

  if (p.is_admin) {
    pill.className = 'pill pill-admin'; pill.textContent = 'Admin Host';
    title.textContent = '🛡️ @' + p.username + ' (Admin)';
    det.innerHTML = 'Serving LAN + Cloud Relay (4 MB compressed Keep-Alive streams).';
    document.getElementById('tab-clients-btn').style.display = 'inline-flex';
    document.getElementById('artist-req-form').style.display = 'none';
    document.getElementById('conn-title').textContent = 'Admin Sync Server Status';
  } else if (p.can_sync) {
    pill.className = 'pill pill-artist'; pill.textContent = 'Authorized';
    title.textContent = '👤 @' + p.username;
    const fChips = (p.sync_folders || []).map(f => `<span class="chip">📁 ${esc(f)}</span>`).join('');
    const kChips = (p.sync_keywords || []).map(k => `<span class="chip kw">🔑 *${esc(k)}*</span>`).join('');
    det.innerHTML = `Assigned Shots: <b>${(p.assigned_shots||[]).length}</b><div style="margin-top:4px;">${fChips || kChips ? (fChips + kChips) : '<span class="chip">All Shot Folders</span>'}</div>`;
    document.getElementById('tab-clients-btn').style.display = 'none';
    document.getElementById('artist-req-form').style.display = 'block';
    document.getElementById('conn-title').textContent = 'Connected Admin Host';
  } else {
    pill.className = 'pill pill-locked'; pill.textContent = 'Locked';
    title.textContent = '🔒 @' + p.username;
    det.innerHTML = '<span style="color:#fca5a5;">Sync access is disabled by Admin. Submit an Access Request to unlock.</span>';
    document.getElementById('tab-clients-btn').style.display = 'none';
    document.getElementById('artist-req-form').style.display = 'block';
    document.getElementById('conn-title').textContent = 'Connected Admin Host';
  }
}

function renderTree(tree) {
  const c = document.getElementById('tree-container');
  const seqs = tree.sequences || {};
  const keys = Object.keys(seqs);
  if (!keys.length) {
    c.innerHTML = '<div style="font-size:11px; color:var(--muted);">No shots available in your sync scope.</div>';
    return;
  }
  let html = '';
  keys.forEach(seq => {
    html += `<div style="margin-bottom:8px;">
      <label class="chk-row" style="font-weight:700;"><input type="checkbox" class="seq-chk" checked onchange="toggleSeq('${esc(seq)}', this.checked)"> ${esc(seq)}</label>
      <div class="tree-shots">`;
    seqs[seq].forEach(sh => {
      const p = `${seq}/${sh}`;
      html += `<div class="shot-row">
        <label class="chk-row" style="margin:0;"><input type="checkbox" class="shot-chk" data-seq="${esc(seq)}" data-path="${esc(p)}" checked> ${esc(sh)}</label>
        <button class="btn btn-sm" onclick="isolateShot('${esc(p)}')">Isolate</button>
      </div>`;
    });
    html += `</div></div>`;
  });
  c.innerHTML = html;
}

function renderConnectionCard(admins, clients, localInfo) {
  const el = document.getElementById('admins-list');
  if (policy.is_admin) {
    const relayOn = localInfo.relay_connected;
    let html = `<div class="admin-row">
      <div>
        <span class="dot ${relayOn ? 'dot-on' : 'dot-off'}"></span><b>${esc(localInfo.hostname)}</b>
        <div style="font-size:11px; color:var(--muted);">LAN: ${esc(localInfo.ip)}:${localInfo.port} • Relay: <b style="color:${relayOn ? '#4ade80' : '#f59e0b'};">${relayOn ? 'ONLINE' : 'Waking up...'}</b> • Studio: <code>${esc(localInfo.studio_id)}</code></div>
      </div>
      <span class="pill pill-admin">Serving</span>
    </div>`;
    if (clients && clients.length) {
      if (!selectedPeerAddr || !clients.some(c => c.address === selectedPeerAddr)) {
        selectedPeerAddr = clients[0].address;
        selectedPeerLabel = `@${clients[0].username} (${clients[0].hostname})`;
      }
      html += `<div style="font-size:11px; color:var(--muted);">Active Artist: <b style="color:#38bdf8;">${esc(selectedPeerLabel)}</b></div>`;
    } else {
      selectedPeerAddr = "";
      selectedPeerLabel = "";
      html += `<div style="font-size:11px; color:var(--muted);">Waiting for artist machines to connect...</div>`;
    }
    el.innerHTML = html;
    return;
  }

  if (!admins.length) {
    el.innerHTML = `<div style="font-size:11px; color:var(--muted); padding:6px 0;">Searching LAN &amp; Cloud Relay (Studio: <code>${esc(localInfo.studio_id)}</code>)...</div>`;
    return;
  }
  if (!selectedPeerAddr || !admins.some(a => a.address === selectedPeerAddr)) {
    const firstOn = admins.find(a => a.online) || admins[0];
    selectedPeerAddr = firstOn.address;
    selectedPeerLabel = `@${firstOn.admin_user} (${firstOn.hostname})`;
  }
  el.innerHTML = admins.map(a => `
    <div class="admin-row" style="border-color:${a.address === selectedPeerAddr ? 'var(--accent)' : 'var(--border)'}; cursor:pointer;" onclick="selectTargetPeer('${esc(a.address)}', '@${esc(a.admin_user)} (${esc(a.hostname)})')">
      <div style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
        <span class="dot ${a.online ? 'dot-on' : 'dot-off'}"></span>
        <b>${esc(a.hostname)}</b> <span style="color:var(--muted); font-size:11px;">(@${esc(a.admin_user)} • ${esc(a.source)})</span>
      </div>
      <span style="font-size:10px; color:${a.online ? '#4ade80' : '#94a3b8'};">${a.online ? 'ONLINE' : 'OFFLINE'}</span>
    </div>
  `).join('');
}

function renderQueue(items) {
  lastQueueItems = items || [];
  const tb = document.getElementById('queue-body');
  if (!lastQueueItems.length) {
    tb.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--muted); padding:20px;">Everything in selected scope is up to date.</td></tr>';
    return;
  }

  const groups = new Map();
  lastQueueItems.forEach(it => {
    const idx = it.rel.lastIndexOf('/');
    const dir = idx > 0 ? it.rel.slice(0, idx) : '(Project Root)';
    const fname = idx > 0 ? it.rel.slice(idx + 1) : it.rel;
    if (!groups.has(dir)) groups.set(dir, { dir, items: [], totalSize: 0, pulls: 0, pushes: 0, done: 0, syncing: 0 });
    const g = groups.get(dir);
    g.items.push({ ...it, fname });
    g.totalSize += (it.size || 0);
    if (it.action === 'pull') g.pulls++; else g.pushes++;
    if (it.state === 'done') g.done++;
    if (it.state === 'syncing') g.syncing++;
  });

  let html = '';
  groups.forEach(g => {
    const isOpen = expandedGroups.has(g.dir);
    const arrow = isOpen ? '▼' : '▶';
    const actBadge = g.pulls && g.pushes
      ? '<span style="color:#f59e0b; font-weight:700;">⇄ MIXED</span>'
      : (g.pulls ? '<span style="color:#38bdf8; font-weight:700;">↓ PULL</span>' : '<span style="color:#4ade80; font-weight:700;">↑ PUSH</span>');
    let stText = `${g.done}/${g.items.length} done`;
    let stColor = '#94a3b8';
    if (g.done === g.items.length) { stText = 'done'; stColor = '#4ade80'; }
    else if (g.syncing > 0) { stText = `syncing (${g.done}/${g.items.length})`; stColor = '#38bdf8'; }
    else if (g.done === 0) { stText = 'pending'; }

    const safeDir = esc(g.dir).replace(/'/g, "\\'");
    html += `<tr class="grp-row" onclick="toggleGroup('${safeDir}')">
      <td>${actBadge}</td>
      <td style="font-family:Consolas,monospace; font-weight:600; color:#f8fafc;">${arrow} 📁 ${esc(g.dir)} <span style="color:var(--muted); font-weight:400;">(${g.items.length} file${g.items.length > 1 ? 's' : ''})</span></td>
      <td>${fmtBytes(g.totalSize)}</td>
      <td style="color:${stColor}; font-weight:600;">${stText}</td>
    </tr>`;

    if (isOpen) {
      g.items.forEach(it => {
        const subAct = it.action === 'pull'
          ? '<span style="color:#38bdf8;">↓ pull</span>'
          : '<span style="color:#4ade80;">↑ push</span>';
        const subColor = it.state === 'done' ? '#4ade80' : (it.state === 'syncing' ? '#38bdf8' : '#94a3b8');
        html += `<tr class="grp-child">
          <td>${subAct}</td>
          <td style="font-family:Consolas,monospace;">↳ ${esc(it.fname)}</td>
          <td>${fmtBytes(it.size)}</td>
          <td style="color:${subColor};">${esc(it.state || 'pending')}</td>
        </tr>`;
      });
    }
  });
  tb.innerHTML = html;
}

function loadAdminShots() {
  fetch('/api/admin_shots?admin_addr=' + encodeURIComponent(selectedPeerAddr || ''))
    .then(r => r.json())
    .then(d => {
      const tb = document.getElementById('admin-shots-body');
      const rows = d.shots || [];
      if (!rows.length) {
        tb.innerHTML = '<tr><td colspan="5" style="text-align:center; color:var(--muted);">No shots found on Admin system.</td></tr>';
        return;
      }
      tb.innerHTML = rows.map(r => {
        const fChips = (r.folders || []).map(f => `<span class="chip" style="cursor:pointer;" title="Click to request this folder" onclick="prefillRequest('${esc(r.shot_path)}','${esc(f)}')">${esc(f)}</span>`).join('') || '<span style="color:var(--muted);">-</span>';
        const acc = r.has_access
          ? '<span class="status-tag st-approved">✓ Allowed</span>'
          : '<span class="status-tag st-denied">🔒 Locked</span>';
        const btn = policy.is_admin
          ? '<span style="color:var(--muted);">Admin</span>'
          : `<button class="btn btn-sm btn-primary" onclick="prefillRequest('${esc(r.shot_path)}','')">Request</button>`;
        return `<tr>
          <td style="font-weight:600;">${esc(r.seq)}</td>
          <td style="font-family:Consolas,monospace; color:#38bdf8;">${esc(r.shot)}</td>
          <td>${fChips}</td>
          <td>${acc}</td>
          <td>${btn}</td>
        </tr>`;
      }).join('');
    }).catch(() => {});
}

function renderRequests(reqs) {
  const tb = document.getElementById('req-body');
  const pendingCnt = reqs.filter(r => r.status === 'pending').length;
  const badge = document.getElementById('req-badge');
  badge.style.display = pendingCnt > 0 ? 'inline' : 'none';
  badge.textContent = pendingCnt;

  if (!reqs.length) {
    tb.innerHTML = '<tr><td colspan="7" style="text-align:center; color:var(--muted); padding:18px;">No access requests yet.</td></tr>';
    return;
  }
  tb.innerHTML = reqs.map(r => {
    const stCls = r.status === 'approved' ? 'st-approved' : (r.status === 'denied' ? 'st-denied' : 'st-pending');
    let actions = '<span style="color:var(--muted);">—</span>';
    if (policy.is_admin && r.status === 'pending') {
      actions = `<button class="btn btn-sm btn-green" onclick="resolveReq('${esc(r.id)}','approved')">✓ Approve</button>
                 <button class="btn btn-sm btn-red" onclick="resolveReq('${esc(r.id)}','denied')">✕ Deny</button>`;
    }
    return `<tr>
      <td style="color:var(--muted);">${esc(r.time)}</td>
      <td style="font-weight:600; color:#38bdf8;">@${esc(r.username)}</td>
      <td style="font-family:Consolas,monospace;">${esc(r.shot || '-')}</td>
      <td style="font-family:Consolas,monospace;">${esc(r.folder || '-')}</td>
      <td>${esc(r.note || '')}</td>
      <td><span class="status-tag ${stCls}">${esc(r.status)}</span></td>
      <td>${actions}</td>
    </tr>`;
  }).join('');
}

function previewChanges() {
  if (!selectedPeerAddr) return alert(policy.is_admin ? 'No connected artist machine selected yet.' : 'No online Admin machine found.');
  document.getElementById('sync-state-txt').textContent = 'Scanning...';
  fetch('/api/preview', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ target_addr: selectedPeerAddr, mode: document.getElementById('sync-mode').value, filters: getFilters(), selected_shots: getSelectedShots() })
  }).then(r => r.json()).then(d => {
    if (d.error) { alert(d.error); document.getElementById('sync-state-txt').textContent = 'Error'; return; }
    document.getElementById('sync-state-txt').textContent = `${d.plan.length} change(s) found`;
    renderQueue(d.plan);
  });
}

function startSync() {
  if (!selectedPeerAddr) return alert(policy.is_admin ? 'No connected artist machine selected yet.' : 'No online Admin machine found.');
  fetch('/api/start_sync', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ target_addr: selectedPeerAddr, mode: document.getElementById('sync-mode').value, filters: getFilters(), selected_shots: getSelectedShots() })
  }).then(r => r.json()).then(d => {
    if (d.error) alert(d.error);
    pollState();
  });
}

function stopSync() {
  fetch('/api/stop_sync', { method: 'POST' }).then(() => pollState());
}

function submitAccessRequest() {
  const shot = document.getElementById('req-shot').value.trim();
  const folder = document.getElementById('req-folder').value.trim();
  const note = document.getElementById('req-note').value.trim();
  if (!shot && !folder) return alert('Enter at least a Shot or Folder/File name.');
  fetch('/api/request_access', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ shot, folder, note })
  }).then(r => r.json()).then(d => {
    if (d.error) alert(d.error);
    else {
      document.getElementById('req-shot').value = '';
      document.getElementById('req-folder').value = '';
      document.getElementById('req-note').value = '';
      pollState();
    }
  });
}

function resolveReq(id, decision) {
  fetch('/api/resolve_request', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ id, decision })
  }).then(() => { refreshAll(); loadAdminShots(); });
}

function refreshAll() {
  fetch('/api/init').then(r => r.json()).then(d => {
    renderPolicy(d.policy, d.project);
    lastShotScopeKey = (!d.policy.is_admin && d.policy.can_sync) ? (d.policy.assigned_shots || []).join('|') : "";
    renderTree(d.tree);
    pollState();
    loadAdminShots();
  });
}

function pollState() {
  fetch('/api/state').then(r => r.json()).then(d => {
    renderPolicy(d.policy, d.project);

    if (!d.policy.is_admin) {
      const shots = d.policy.can_sync ? (d.policy.assigned_shots || []) : [];
      const scopeKey = shots.join('|');
      if (scopeKey !== lastShotScopeKey) {
        lastShotScopeKey = scopeKey;
        const seqs = {};
        shots.forEach(rel => {
          const parts = rel.split('/');
          if (parts.length >= 2) {
            if (!seqs[parts[0]]) seqs[parts[0]] = [];
            if (!seqs[parts[0]].includes(parts[1])) seqs[parts[0]].push(parts[1]);
          }
        });
        renderTree({ sequences: seqs });
      }
    }

    renderConnectionCard(d.admins, d.clients || [], d.local_info);
    renderRequests(d.requests || []);

    const job = d.job;
    document.getElementById('target-badge').textContent = selectedPeerLabel ? `• ${selectedPeerLabel}` : '';
    document.getElementById('sync-state-txt').textContent = job.status;
    document.getElementById('curr-file').textContent = job.current_file || (job.last_error ? 'Error: ' + job.last_error : 'Ready.');
    const pct = job.bytes_total > 0 ? Math.min(100, (job.bytes_done / job.bytes_total) * 100) : (job.files_total > 0 ? (job.files_done / job.files_total) * 100 : 0);
    document.getElementById('prog-bar').style.width = pct.toFixed(1) + '%';
    document.getElementById('prog-files').textContent = `${job.files_done} / ${job.files_total} files (${fmtBytes(job.bytes_done)} / ${fmtBytes(job.bytes_total)})`;
    document.getElementById('prog-speed').textContent = `${fmtBytes(job.speed_bps)}/s • ETA ${fmtEta(job.eta_sec)}`;

    const canRun = (d.policy.is_admin ? Boolean(selectedPeerAddr) : d.policy.can_sync) && !job.running;
    document.getElementById('btn-sync').disabled = !canRun;
    document.getElementById('btn-scan').disabled = !canRun;
    document.getElementById('btn-stop').disabled = !job.running;

    const rev = document.getElementById('revoked-banner');
    if (job.revoked_notice && !d.policy.is_admin) { rev.style.display = 'block'; rev.textContent = '🛑 ' + job.revoked_notice; }
    else rev.style.display = 'none';

    if (job.queue && job.queue.length) renderQueue(job.queue);

    const hb = document.getElementById('history-body');
    const hist = d.history || [];
    hb.innerHTML = hist.length
      ? hist.map(h => `<tr><td style="color:var(--muted);">${esc(h.time)}</td><td style="color:#38bdf8; font-weight:600;">${esc(h.machine)}</td><td>${esc(h.action)}</td><td style="color:var(--muted);">${esc(h.details)}</td></tr>`).join('')
      : '<tr><td colspan="4" style="text-align:center; color:var(--muted); padding:18px;">No history yet.</td></tr>';

    if (d.policy.is_admin) {
      const cb = document.getElementById('clients-body');
      const cl = d.clients || [];
      cb.innerHTML = cl.length
        ? cl.map(c => {
            const isSel = c.address === selectedPeerAddr;
            const btn = isSel
              ? `<span class="status-tag st-approved">✓ Selected</span>`
              : `<button class="btn btn-sm btn-primary" onclick="selectTargetPeer('${esc(c.address)}', '@${esc(c.username)} (${esc(c.hostname)})')">⚡ Select to Sync</button>`;
            return `<tr><td style="color:#38bdf8; font-weight:600;">@${esc(c.username)}</td><td>${esc(c.hostname)}</td><td style="font-family:Consolas,monospace;">${esc(c.ip)}</td><td>${esc(c.action)}</td><td style="color:var(--muted);">${esc(c.last_seen_str)}</td><td>${btn}</td></tr>`;
          }).join('')
        : '<tr><td colspan="6" style="text-align:center; color:var(--muted); padding:18px;">No artists connected yet.</td></tr>';
    }
  }).catch(() => {});
}

refreshAll();
setInterval(pollState, 3000);
</script>
</body>
</html>
"""


# =========================================================================
# HTTP SERVER (HTTP/1.1 KEEP-ALIVE + DUAL-STACK + RENDER MANAGER BRIDGE)
# =========================================================================

class JarvisSyncHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def _is_render_bypass(self, body=None):
        if (self.headers.get("X-Render-Bypass") or "").strip() == "1":
            return True
        if isinstance(body, dict) and body.get("render_bypass"):
            return True
        return False

    def _verify_remote_peer(self, action_label):
        req_studio = (self.headers.get("X-Studio-Id") or STUDIO_ID).strip().lower()
        if req_studio != STUDIO_ID.lower():
            self._send_json({"ok": False, "error": "Studio ID mismatch."}, 403)
            return None

        req_proj = (self.headers.get("X-Jarvis-Project") or "").strip()
        if req_proj.lower() != PROJECT_NAME.lower():
            self._send_json({"ok": False, "error": f"Project mismatch (active project: '{PROJECT_NAME}')."}, 403)
            return None

        remote_user = (self.headers.get("X-Jarvis-User") or "").strip()
        client_ip = normalize_ip(self.headers.get("X-Client-IP") or self.client_address[0])
        lan_ip = normalize_ip(self.headers.get("X-Jarvis-Lan-IP") or "")
        my_lan = get_local_lan_ip()
        # Prefer LAN IP when both machines share the same private subnet (even if relayed)
        effective_ip = client_ip
        if lan_ip and my_lan and lan_ip.rsplit(".", 1)[0] == my_lan.rsplit(".", 1)[0]:
            effective_ip = lan_ip
        machine = (self.headers.get("X-Jarvis-Machine") or client_ip).strip()
        if not remote_user:
            self._send_json({"ok": False, "error": "Missing user identity."}, 403)
            return None

        local_pol = get_effective_local_policy()

        if local_pol.get("is_admin"):
            manifest = load_local_manifest()
            peer_pol = evaluate_policy_for_user(remote_user, manifest)
            with STATE_LOCK:
                CONNECTED_ARTISTS[f"{remote_user.lower()}@{machine}"] = {
                    "username": remote_user,
                    "hostname": machine,
                    "ip": effective_ip,
                    "address": format_host_port(effective_ip, PORT),
                    "action": action_label,
                    "assigned_shots": peer_pol.get("assigned_shots", []),
                    "is_admin": peer_pol.get("is_admin", False),
                    "last_seen": time.time(),
                    "last_seen_str": datetime.datetime.now().strftime("%I:%M:%S %p"),
                }
            return peer_pol

        cur_pol = get_current_policy()
        admins_lower = {a.lower() for a in cur_pol.get("admins", [])}
        if remote_user.lower() not in admins_lower:
            self._send_json({"ok": False, "error": "Only a verified project Admin can sync with this artist machine."}, 403)
            return None

        return cur_pol

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            body = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/init":
            pol = get_current_policy()
            if not pol.get("is_admin"):
                adm = pick_primary_admin()
                if adm:
                    sync_project_info_from_admin(adm["address"])
                    try:
                        res = peer_api_json(adm["address"], "/sync/policy", timeout=8.0)
                        if res.get("ok") and isinstance(res.get("policy"), dict):
                            pol = res["policy"]
                            with STATE_LOCK:
                                CACHED_REMOTE_POLICY["policy"] = pol
                                CACHED_REMOTE_POLICY["fp"] = policy_fingerprint(pol)
                                CACHED_REMOTE_POLICY["checked_at"] = time.time()
                                CACHED_REMOTE_POLICY["admin_addr"] = adm["address"]
                            persist_shared_session(pol)
                    except Exception:
                        pass
            tree = {"sequences": {}}
            if pol.get("is_admin"):
                info = load_json_safe(os.path.join(PROJECT_DIR, "project_info.json"), {})
                tree["sequences"] = info.get("sequences", {})
            elif pol.get("can_sync"):
                for rel in pol.get("assigned_shots", []):
                    parts = rel.split("/")
                    if len(parts) >= 2:
                        tree["sequences"].setdefault(parts[0], [])
                        if parts[1] not in tree["sequences"][parts[0]]:
                            tree["sequences"][parts[0]].append(parts[1])
            self._send_json({"project": PROJECT_NAME, "studio_id": STUDIO_ID, "policy": pol, "tree": tree})
            return

        if path == "/api/admin_shots":
            pol = get_current_policy()
            if pol.get("is_admin"):
                self._send_json({"ok": True, "shots": get_admin_shots_catalog(pol)})
                return
            pref = (qs.get("admin_addr", [""])[0] or "").strip()
            adm = pick_primary_admin(pref)
            if not adm:
                self._send_json({"ok": True, "shots": []})
                return
            try:
                res = peer_api_json(adm["address"], "/sync/admin_shots", timeout=10.0)
                self._send_json({"ok": True, "shots": res.get("shots", [])})
            except Exception:
                self._send_json({"ok": True, "shots": []})
            return

        if path == "/api/state":
            pol = get_current_policy()
            admins = [] if pol.get("is_admin") else get_online_admins()
            reqs = load_requests()
            tracker_users = get_tracker_users_summary()
            if not pol.get("is_admin"):
                adm = pick_primary_admin()
                if adm:
                    try:
                        r = peer_api_json(adm["address"], "/sync/requests_list", timeout=6.0)
                        if r.get("ok"):
                            reqs = r.get("requests", reqs)
                    except Exception:
                        pass
            with STATE_LOCK:
                job_copy = dict(SYNC_JOB)
                clients = sorted(CONNECTED_ARTISTS.values(), key=lambda x: x["last_seen"], reverse=True)
            self._send_json({
                "project": PROJECT_NAME,
                "policy": pol,
                "admins": admins,
                "tracker_users": tracker_users,
                "local_info": {
                    "ip": get_local_ip(),
                    "port": PORT,
                    "hostname": socket.gethostname(),
                    "username": pol.get("username") or get_active_username(),
                    "project": PROJECT_NAME,
                    "studio_id": STUDIO_ID,
                    "relay_connected": bool(RELAY_STATUS["connected"]),
                },
                "job": job_copy,
                "history": load_json_safe(HISTORY_FILE, []),
                "requests": reqs,
                "clients": clients,
            })
            return

        # ---- Remote Sync Endpoints ----
        if path == "/sync/ping":
            local_pol = get_effective_local_policy()
            self._send_json({
                "ok": bool(local_pol.get("is_admin")),
                "project": PROJECT_NAME,
                "studio_id": STUDIO_ID,
                "admin_user": local_pol.get("username", ""),
                "hostname": socket.gethostname(),
            })
            return

        if path == "/sync/project_info":
            peer_pol = self._verify_remote_peer("Project Info Sync")
            if peer_pol is None:
                return
            info = load_json_safe(os.path.join(PROJECT_DIR, "project_info.json"), {})
            self._send_json({"ok": True, "data": info})
            return

        if path == "/sync/admin_shots":
            peer_pol = self._verify_remote_peer("Browse Shots")
            if peer_pol is None:
                return
            self._send_json({"ok": True, "shots": get_admin_shots_catalog(peer_pol)})
            return

        if path == "/sync/policy":
            peer_pol = self._verify_remote_peer("Policy Check")
            if peer_pol is None:
                return
            self._send_json({"ok": True, "policy": peer_pol, "tracker_users": get_tracker_users_summary()})
            return

        if path == "/sync/requests_list":
            peer_pol = self._verify_remote_peer("Check Requests")
            if peer_pol is None:
                return
            all_reqs = load_requests()
            if not peer_pol.get("is_admin"):
                all_reqs = [r for r in all_reqs if r.get("username", "").lower() == peer_pol["username"].lower()]
            self._send_json({"ok": True, "requests": all_reqs})
            return

        if path == "/sync/download_chunk":
            render_bypass = self._is_render_bypass()
            peer_pol = self._verify_remote_peer("Farm Pull" if render_bypass else "Downloading")
            if peer_pol is None:
                return
            rel = (qs.get("path", [""])[0] or "").replace("\\", "/").lstrip("/")
            offset = int(qs.get("offset", ["0"])[0] or "0")
            size = min(int(qs.get("size", [str(CHUNK_SIZE)])[0] or str(CHUNK_SIZE)), CHUNK_SIZE * 2)

            if not path_allowed_by_policy(rel, peer_pol, render_bypass=render_bypass):
                self._send_json({"ok": False, "error": f"Permission denied for '{rel}'."}, 403)
                return
            full = safe_project_join(rel)
            if not full or not os.path.isfile(full):
                self._send_json({"ok": False, "error": "File not found."}, 404)
                return

            with open(full, "rb") as f:
                f.seek(offset)
                raw_chunk = f.read(size)

            accept_comp = (self.headers.get("X-Accept-Compressed") or "").lower()
            if "zlib" in accept_comp:
                wire_chunk, comp_tag = maybe_compress(raw_chunk, rel)
            else:
                wire_chunk, comp_tag = raw_chunk, ""

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(wire_chunk)))
            self.send_header("Connection", "keep-alive")
            if comp_tag:
                self.send_header("X-Compressed", comp_tag)
            self.end_headers()
            if wire_chunk:
                self.wfile.write(wire_chunk)
            return

        self._send_json({"ok": False, "error": "Not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # ---- Remote Sync Endpoints ----
        if path == "/sync/manifest":
            body = self._read_json()
            render_bypass = self._is_render_bypass(body)
            peer_pol = self._verify_remote_peer("Farm Manifest" if render_bypass else "Manifest Scan")
            if peer_pol is None:
                return
            if not render_bypass and not peer_pol.get("can_sync") and not peer_pol.get("is_admin"):
                self._send_json({"ok": False, "error": "Sync Access is disabled by Admin.", "policy": peer_pol}, 403)
                return
            files = scan_project_files(
                peer_pol,
                filters=body.get("filters") or {},
                selected_shots=body.get("selected_shots"),
                subfolders=body.get("subfolders"),
                render_bypass=render_bypass,
            )
            self._send_json({"ok": True, "policy": peer_pol, "files": files})
            return

        if path == "/sync/hashes":
            body = self._read_json()
            render_bypass = self._is_render_bypass(body)
            peer_pol = self._verify_remote_peer("Hash Check")
            if peer_pol is None:
                return
            hashes = {}
            for rel in (body.get("paths") or []):
                norm = str(rel).replace("\\", "/").lstrip("/")
                if not path_allowed_by_policy(norm, peer_pol, render_bypass=render_bypass):
                    continue
                full = safe_project_join(norm)
                if full and os.path.isfile(full):
                    try:
                        hashes[norm] = file_sha256(full)
                    except OSError:
                        pass
            self._send_json({"ok": True, "hashes": hashes})
            return

        if path == "/sync/upload_chunk":
            render_bypass = self._is_render_bypass()
            peer_pol = self._verify_remote_peer("Farm Push" if render_bypass else "Uploading")
            if peer_pol is None:
                return
            rel = (qs.get("path", [""])[0] or "").replace("\\", "/").lstrip("/")
            uid = (qs.get("uid", ["x"])[0] or "x")[:16]
            offset = int(qs.get("offset", ["0"])[0] or "0")
            is_final = qs.get("final", ["0"])[0] == "1"
            mtime = int(qs.get("mtime", ["0"])[0] or "0")

            if not path_allowed_by_policy(rel, peer_pol, render_bypass=render_bypass):
                self._send_json({"ok": False, "error": f"Upload denied for '{rel}'."}, 403)
                return
            dest = safe_project_join(rel)
            if not dest:
                self._send_json({"ok": False, "error": "Invalid path."}, 403)
                return

            n = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(n) if n > 0 else b""
            chunk = zlib.decompress(raw_body) if self.headers.get("X-Compressed") == "zlib" else raw_body

            os.makedirs(STAGING_DIR, exist_ok=True)
            part_file = os.path.join(STAGING_DIR, f"up_{uid}.part")

            mode = "wb" if offset == 0 else "ab"
            with open(part_file, mode) as f:
                f.write(chunk)

            if is_final:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                os.replace(part_file, dest)
                if mtime:
                    try:
                        os.utime(dest, (mtime, mtime))
                    except OSError:
                        pass
                remote_u = (self.headers.get("X-Jarvis-User") or peer_pol["username"]).strip()
                tag = "Farm Render Received" if render_bypass else "Received Push"
                log_history(tag, f"@{remote_u} uploaded {rel}")

            self._send_json({"ok": True})
            return

        if path == "/sync/request_access":
            peer_pol = self._verify_remote_peer("Requested Access")
            if peer_pol is None:
                return
            body = self._read_json()
            req_item = {
                "id": body.get("id") or uuid.uuid4().hex[:10],
                "time": datetime.datetime.now().strftime("%Y-%m-%d %I:%M %p"),
                "username": peer_pol["username"],
                "shot": str(body.get("shot", "")).strip(),
                "folder": str(body.get("folder", "")).strip(),
                "note": str(body.get("note", "")).strip(),
                "status": "pending",
            }
            with STATE_LOCK:
                reqs = load_requests()
                if not any(r.get("id") == req_item["id"] for r in reqs):
                    reqs.insert(0, req_item)
                    save_requests(reqs)
            log_history("Access Requested", f"@{req_item['username']} requested {req_item['shot']} / {req_item['folder']}")
            self._send_json({"ok": True, "request": req_item})
            return

        # ---- Local UI & Render Manager Actions ----
        body = self._read_json()

        if path == "/api/farm_heartbeat":
            """Called by Render Manager on startup to activate this machine on the Admin's farm list."""
            pol = get_current_policy()
            if not pol.get("is_admin"):
                adm = pick_primary_admin()
                if adm:
                    try:
                        peer_api_json(adm["address"], "/sync/policy", timeout=6.0)
                        self._send_json({"ok": True, "admin": adm["hostname"], "username": get_active_username()})
                        return
                    except Exception as e:
                        self._send_json({"ok": False, "error": str(e)}, 503)
                        return
            self._send_json({"ok": True, "username": get_active_username(), "is_admin": bool(pol.get("is_admin"))})
            return

        if path == "/api/render_sync":
            """
            Headless hook for Jarvis Render Manager / Blade nodes:
            Supports render_bypass=True so any machine can render assigned OR unassigned shots
            and push rendered frames back to the submitter/Admin.
            """
            with STATE_LOCK:
                if SYNC_JOB["running"]:
                    self._send_json({"ok": False, "error": "Sync Manager is busy with another transfer."}, 409)
                    return
            target = (body.get("target_addr") or "").strip()
            if not target:
                adm = pick_primary_admin()
                target = adm["address"] if adm else ""
            if not target:
                self._send_json({"ok": False, "error": "No online Admin machine available for render sync."}, 503)
                return

            mode = body.get("mode", "pull")
            filters = body.get("filters") or {}
            shots = body.get("selected_shots")
            subfolders = body.get("subfolders")
            render_bypass = bool(body.get("render_bypass", True))

            if body.get("blocking", True):
                res = run_sync_worker(
                    target, mode, filters, shots,
                    subfolders=subfolders, render_bypass=render_bypass
                )
                self._send_json(res, 200 if res.get("ok") else 500)
            else:
                threading.Thread(
                    target=run_sync_worker,
                    args=(target, mode, filters, shots, subfolders, render_bypass),
                    daemon=True,
                ).start()
                self._send_json({"ok": True, "started": True})
            return

        if path == "/api/preview":
            target = (body.get("target_addr") or "").strip()
            if not target:
                adm = pick_primary_admin()
                target = adm["address"] if adm else ""
            if not target:
                self._send_json({"error": "No target machine selected or online."})
                return
            try:
                plan, _ = compute_sync_plan(
                    target,
                    body.get("mode", "two_way"),
                    body.get("filters") or {},
                    body.get("selected_shots"),
                )
                self._send_json({"ok": True, "plan": plan})
            except Exception as e:
                self._send_json({"error": str(e)})
            return

        if path == "/api/start_sync":
            with STATE_LOCK:
                if SYNC_JOB["running"]:
                    self._send_json({"error": "A sync job is already running."})
                    return
            target = (body.get("target_addr") or "").strip()
            if not target:
                adm = pick_primary_admin()
                target = adm["address"] if adm else ""
            if not target:
                self._send_json({"error": "No target machine selected or online."})
                return
            threading.Thread(
                target=run_sync_worker,
                args=(target, body.get("mode", "two_way"), body.get("filters") or {}, body.get("selected_shots")),
                daemon=True,
            ).start()
            self._send_json({"ok": True})
            return

        if path == "/api/stop_sync":
            TRANSFER_CANCEL.set()
            self._send_json({"ok": True})
            return

        if path == "/api/request_access":
            admins = [a for a in get_online_admins() if a.get("online")]
            if not admins:
                self._send_json({"error": "No online Admin machine available to receive your request."})
                return
            req_id = uuid.uuid4().hex[:10]
            payload = {
                "id": req_id,
                "shot": body.get("shot", ""),
                "folder": body.get("folder", ""),
                "note": body.get("note", ""),
            }
            sent = 0
            for adm in admins:
                try:
                    res = peer_api_json(adm["address"], "/sync/request_access", payload=payload, timeout=10.0)
                    if res.get("ok"):
                        sent += 1
                except Exception:
                    pass
            if sent == 0:
                self._send_json({"error": "Could not deliver request to any online Admin."})
                return
            log_history("Sent Access Request", f"Delivered to {sent} Admin(s): {payload['shot']} / {payload['folder']}")
            self._send_json({"ok": True, "delivered": sent})
            return

        if path == "/api/resolve_request":
            local_pol = get_effective_local_policy()
            if not local_pol.get("is_admin"):
                self._send_json({"error": "Admin privileges required."}, 403)
                return
            req_id = body.get("id")
            decision = body.get("decision")
            with STATE_LOCK:
                reqs = load_requests()
                for r in reqs:
                    if r.get("id") == req_id:
                        r["status"] = decision
                        if decision == "approved":
                            grant_access_in_manifest(r["username"], r.get("shot", ""), r.get("folder", ""))
                            log_history("Approved Access", f"Granted @{r['username']} -> {r.get('shot','')} / {r.get('folder','')}")
                        else:
                            log_history("Denied Access", f"Denied @{r['username']} -> {r.get('shot','')} / {r.get('folder','')}")
                        break
                save_requests(reqs)
            self._send_json({"ok": True})
            return

        self._send_json({"error": "Unknown endpoint"}, 404)


class DualStackTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    address_family = socket.AF_INET6
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


class IPv4FallbackTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    threading.Thread(target=admin_beacon_loop, daemon=True).start()
    threading.Thread(target=discovery_listener_loop, daemon=True).start()
    threading.Thread(target=background_policy_monitor_loop, daemon=True).start()
    for i in range(RELAY_WORKERS):
        threading.Thread(target=admin_relay_worker_loop, args=(i,), daemon=True).start()

    try:
        httpd = DualStackTCPServer(("::", PORT), JarvisSyncHandler)
        mode_lbl = "Dual-Stack + Keep-Alive Cloud Relay"
    except OSError:
        httpd = IPv4FallbackTCPServer(("", PORT), JarvisSyncHandler)
        mode_lbl = "IPv4 + Keep-Alive Cloud Relay"

    with httpd:
        print(f"Jarvis Direct Sync Manager ({mode_lbl}) [Studio: {STUDIO_ID}] running for '{PROJECT_NAME}' on http://localhost:{PORT}")
        httpd.serve_forever()