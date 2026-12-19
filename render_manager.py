import http.server
import socketserver
import sys
import os
import re
import json
import time
import uuid
import shutil
import socket
import hashlib
import threading
import subprocess
import datetime
import urllib.request
import urllib.parse

PROJECT_DIR = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".")
PROJECT_NAME = os.path.basename(os.path.normpath(PROJECT_DIR))
PORT = 8084
SYNC_MANAGER_URL = "http://127.0.0.1:8083"
TRACKER_API_URL = "http://127.0.0.1:8082/api/sync_access"
RELAY_URL = "https://jarvisrelay.onrender.com"

BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)

ACTIVE_PROCESSES = {}  # proc_key -> {"proc": subprocess.Popen, "current_frame": int}
LOCAL_BLADE_STATE_FILE = os.path.join(BASE_DIR, "blade_config.json")
PROJECTS_FILE = os.path.join(BASE_DIR, "projects_data.json")
SYNC_ACCESS_FILE = os.path.join(PROJECT_DIR, ".projectconfig", "sync_access.json")
SESSION_FILE = os.path.join(PROJECT_DIR, ".projectconfig", "jarvis_session.json")
SYNC_THROTTLE_LOCK = threading.Lock()
LAST_SYNC_TS = {}

CACHE_EXTENSIONS = (
    ".bgeo", ".bgeo.sc", ".vdb", ".abc", ".usd", ".usda", ".usdc", ".sim",
    ".hdr", ".exr", ".tx", ".rat", ".png", ".jpg", ".jpeg", ".tif", ".tiff",
    ".tga", ".bmp", ".webp", ".fbx", ".obj", ".mtl", ".dpx", ".mov", ".mp4", ".blend",
)

DEFAULT_GROUPS = {"houdini": [], "nuke": [], "blender": []}


def default_chunk_for_dcc(dcc):
    return 5 if (dcc or "").strip().lower() == "nuke" else 1


def load_json_safe(path, default):
    if os.path.exists(path) and os.path.getsize(path) > 0:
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
    env_sid = (os.environ.get("JARVIS_STUDIO_ID") or "").strip().lower()
    if env_sid:
        return env_sid
    session = load_json_safe(SESSION_FILE, {})
    if isinstance(session, dict) and session.get("studio_id"):
        return str(session["studio_id"]).strip().lower()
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


def get_blade_mode():
    data = load_json_safe(LOCAL_BLADE_STATE_FILE, {})
    if isinstance(data, dict):
        if data.get("mode") in ("all", "local_only", "disabled"):
            return data["mode"]
        if "enabled" in data:
            return "all" if data["enabled"] else "disabled"
    return "all"


def set_blade_mode(mode: str):
    if mode not in ("all", "local_only", "disabled"):
        mode = "all"
    try:
        with open(LOCAL_BLADE_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"mode": mode, "enabled": (mode != "disabled")}, f, indent=4)
    except Exception:
        pass


def get_local_configured_username():
    session = load_json_safe(SESSION_FILE, {})
    if isinstance(session, dict):
        su = (session.get("username") or "").strip()
        if su:
            return su

    env_user = (os.environ.get("VFX_USER") or "").strip()
    if env_user:
        return env_user

    pdata = load_json_safe(PROJECTS_FILE, [])
    if isinstance(pdata, list):
        for item in pdata:
            if isinstance(item, dict) and item.get("_type") == "user_config":
                u = (item.get("username") or "").strip()
                if u:
                    return u
    return os.environ.get("USERNAME") or os.environ.get("USER") or "artist"


def is_local_user_admin():
    sm_state = sync_manager_request("/api/state", timeout=1.5)
    if isinstance(sm_state, dict) and isinstance(sm_state.get("policy"), dict):
        return bool(sm_state["policy"].get("is_admin", False))
    session = load_json_safe(SESSION_FILE, {})
    if isinstance(session, dict) and "is_admin" in session:
        return bool(session.get("is_admin", False))
    manifest = load_local_manifest()
    if isinstance(manifest, dict) and isinstance(manifest.get("users"), dict):
        u = get_local_configured_username().lower()
        for k, info in manifest["users"].items():
            if k.lower() == u and isinstance(info, dict):
                return bool(info.get("is_admin", False))
    return False


def get_local_machine_info():
    my_name = socket.gethostname() or os.environ.get("COMPUTERNAME") or "LocalMachine"
    user = get_local_configured_username()
    my_id = f"{user.lower()}@{my_name}"
    return my_id, my_name


def can_manage_job_machines(job):
    """Only Admin or the Job Submitter can view the full system list and edit blade allocation."""
    if is_local_user_admin():
        return True
    my_id, my_name = get_local_machine_info()
    local_user = get_local_configured_username().lower()
    if (job.get("submitter_id") or "") == my_id:
        return True
    if (job.get("submitter_name") or "").lower() == my_name.lower():
        return True
    if local_user and (job.get("user") or "").lower() == local_user:
        return True
    return False


def does_task_match_local_node(job, task, local_user, my_id, my_name):
    """Returns True if this task targets this local machine OR this local user's @username pending blade."""
    if not isinstance(task, dict):
        return False
    os_hostname = (os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "").lower()
    local_names = {n for n in ((my_name or "").lower(), os_hostname) if n}
    user_low = (local_user or "").strip().lower()

    assigned_id = (task.get("device_id") or "").strip()
    assigned_id_low = assigned_id.lower()
    assigned_name_low = (task.get("device_name") or "").strip().lower()
    submitter_name_low = (job.get("submitter_name") or "").strip().lower()

    if assigned_id and my_id and assigned_id_low == my_id.lower():
        return True
    if assigned_name_low and assigned_name_low in local_names:
        return True
    if assigned_id == "LOCAL" and submitter_name_low in local_names:
        return True

    # Match tasks assigned to '@username' / '<username>@pending' for the logged-in user
    if user_low:
        t_user_low = (task.get("username") or "").strip().lower()
        is_user_target = (
            assigned_id_low == f"{user_low}@pending"
            or assigned_name_low == f"@{user_low}"
            or (t_user_low == user_low and (assigned_id_low.endswith("@pending") or assigned_name_low.startswith("@")))
        )
        if is_user_target:
            return True

    return False


def is_job_visible_to_local_user(job, local_is_admin, local_user, my_id, my_name):
    """
    Admins see all jobs across all systems.
    Non-admin users see:
      1) Their own jobs (running locally or on other systems).
      2) Jobs assigned to this local system or to this user's @username blade.
    """
    if local_is_admin:
        return True

    user_low = (local_user or "").strip().lower()
    job_user_low = (job.get("user") or "").strip().lower()
    if user_low and job_user_low == user_low:
        return True
    if my_id and (job.get("submitter_id") or "").lower() == my_id.lower():
        return True

    for t_key, task in (job.get("tasks") or {}).items():
        if does_task_match_local_node(job, task, local_user, my_id, my_name):
            return True

    return False


def sync_manager_request(endpoint, method="GET", payload=None, timeout=5.0):
    try:
        url = f"{SYNC_MANAGER_URL}{endpoint}"
        headers = {}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
            method = "POST"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def extract_shot_key(rel_path):
    parts = [p for p in str(rel_path or "").replace("\\", "/").strip("/").split("/") if p]
    if len(parts) >= 2 and not parts[0].startswith("."):
        return f"{parts[0]}/{parts[1]}"
    return ""


def extract_subfolder(rel_path):
    parts = [p for p in str(rel_path or "").replace("\\", "/").strip("/").split("/") if p]
    if len(parts) >= 3 and not parts[0].startswith("."):
        return parts[2]
    return ""


def trigger_jarvis_sync(mode, shot_key="", subfolders=None, blocking=False, min_interval=8.0, render_bypass=True):
    throttle_key = f"{mode}:{shot_key}:{','.join(subfolders or [])}"
    now = time.time()
    with SYNC_THROTTLE_LOCK:
        if not blocking and (now - LAST_SYNC_TS.get(throttle_key, 0.0) < min_interval):
            return {"ok": True, "throttled": True}
        LAST_SYNC_TS[throttle_key] = now

    payload = {
        "mode": mode,
        "blocking": blocking,
        "render_bypass": render_bypass,
        "filters": {},
    }
    if shot_key:
        payload["selected_shots"] = [shot_key]
    if subfolders:
        payload["subfolders"] = list(subfolders)

    timeout = 300.0 if blocking else 5.0
    return sync_manager_request("/api/render_sync", method="POST", payload=payload, timeout=timeout)


def get_jobs_dir():
    jdir = os.path.join(PROJECT_DIR, ".jarvis_render_queue")
    os.makedirs(jdir, exist_ok=True)
    try:
        studio_config.hide_path_windows(jdir)
    except Exception:
        pass
    return jdir


def get_job_frames_dir(job_id):
    fdir = os.path.join(get_jobs_dir(), f"frames_{job_id}")
    os.makedirs(fdir, exist_ok=True)
    return fdir


def get_groups_file():
    return os.path.join(get_jobs_dir(), "render_groups.json")


def get_changes_file():
    return os.path.join(get_jobs_dir(), "farm_changes.json")


def log_farm_change(action, details):
    cfile = get_changes_file()
    entries = load_json_safe(cfile, [])
    if not isinstance(entries, list):
        entries = []
    _, host = get_local_machine_info()
    user = get_local_configured_username()
    entries.insert(0, {
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "user": f"@{user} ({host})",
        "action": action,
        "details": details,
    })
    save_json_atomic(cfile, entries[:250])


def detect_local_installed_dccs():
    """Returns set of installed DCC keys ('houdini', 'nuke', 'blender') from blade_config, launcher_data, or Program Files."""
    found = set()
    # 1. Check blade_config.json written by installer
    bcfg = load_json_safe(os.path.join(BASE_DIR, "blade_config.json"), {})
    if isinstance(bcfg, dict) and isinstance(bcfg.get("detected_dccs"), list):
        for d in bcfg["detected_dccs"]:
            dl = str(d).strip().lower()
            if dl in ("houdini", "nuke", "blender"):
                found.add(dl)
    # 2. Check launcher_data.json configured app paths
    ldata = load_json_safe(os.path.join(BASE_DIR, "launcher_data.json"), [])
    if isinstance(ldata, list):
        for item in ldata:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip().lower()
            path = (item.get("path") or "").strip()
            if name in ("houdini", "nuke", "blender") and path and os.path.isfile(path):
                found.add(name)
    # 3. Fallback quick check in standard Windows Program Files locations
    if os.name == "nt":
        for dcc, pat in (
            ("houdini", r"C:\Program Files\Side Effects Software\Houdini*\bin\houdini*.exe"),
            ("nuke",    r"C:\Program Files\Nuke*\Nuke*.exe"),
            ("blender", r"C:\Program Files\Blender Foundation\Blender*\blender.exe"),
        ):
            if dcc not in found and glob.glob(pat):
                found.add(dcc)
    return found


def load_render_groups():
    gfile = get_groups_file()
    data = load_json_safe(gfile, None)
    out = {k: list(v) for k, v in DEFAULT_GROUPS.items()}
    if isinstance(data, dict):
        for k in ("houdini", "nuke", "blender"):
            if isinstance(data.get(k), list):
                out[k] = sorted({str(m).strip() for m in data[k] if str(m).strip()})
        return out
    # First-time initialization: auto-enable local machine for all DCCs installed on this PC
    _, my_name = get_local_machine_info()
    installed = detect_local_installed_dccs()
    if my_name and installed:
        for dcc in installed:
            if dcc in out and my_name not in out[dcc]:
                out[dcc].append(my_name)
        try:
            save_json_atomic(gfile, out)
        except Exception:
            pass
    return out


def save_render_groups(groups):
    clean = {}
    for k in ("houdini", "nuke", "blender"):
        clean[k] = sorted({str(m).strip() for m in (groups.get(k) or []) if str(m).strip()})
    save_json_atomic(get_groups_file(), clean)
    return clean


def farm_heartbeat_loop():
    while True:
        try:
            sync_manager_request("/api/farm_heartbeat", method="POST", payload={}, timeout=6.0)
        except Exception:
            pass
        time.sleep(25)


def find_hython_executable(preferred_path=""):
    if preferred_path and os.path.exists(preferred_path):
        return preferred_path
    search_roots = [r"C:\Program Files\Side Effects Software", "/opt/hfs"]
    found = []
    for root in search_roots:
        if os.path.exists(root):
            for d in sorted(os.listdir(root), reverse=True):
                candidate_win = os.path.join(root, d, "bin", "hython.exe")
                candidate_lin = os.path.join(root, d, "bin", "hython")
                if os.path.exists(candidate_win):
                    found.append(candidate_win)
                elif os.path.exists(candidate_lin):
                    found.append(candidate_lin)
    if found:
        return found[0]
    return shutil.which("hython") or "hython"


def find_blender_executable(preferred_path=""):
    if preferred_path and os.path.exists(preferred_path):
        return preferred_path
    win_root = r"C:\Program Files\Blender Foundation"
    if os.path.isdir(win_root):
        for d in sorted(os.listdir(win_root), reverse=True):
            cand = os.path.join(win_root, d, "blender.exe")
            if os.path.isfile(cand):
                return cand
    return shutil.which("blender") or ""


def find_nuke_executable(preferred_path=""):
    if preferred_path and os.path.exists(preferred_path):
        return preferred_path
    pf = r"C:\Program Files"
    if os.path.isdir(pf):
        for d in sorted(os.listdir(pf), reverse=True):
            if d.lower().startswith("nuke"):
                d_path = os.path.join(pf, d)
                if os.path.isdir(d_path):
                    for fn in sorted(os.listdir(d_path), reverse=True):
                        if re.match(r"^nuke[\d._v]*\.exe$", fn, re.IGNORECASE):
                            return os.path.join(d_path, fn)
    return shutil.which("Nuke") or shutil.which("nuke") or ""


def count_direct_files_on_disk(abs_dir):
    if not os.path.exists(abs_dir):
        return 0, 0
    valid_count = 0
    tmp_count = 0
    try:
        for f in os.listdir(abs_dir):
            full_f = os.path.join(abs_dir, f)
            if not os.path.isfile(full_f):
                continue
            f_lower = f.lower()
            if f_lower.endswith(".tmp") or f_lower.endswith(".part"):
                tmp_count += 1
                continue
            if f_lower.startswith(".") or f_lower in ("thumbs.db", "desktop.ini"):
                continue
            if any(f_lower.endswith(ext) for ext in CACHE_EXTENSIONS):
                valid_count += 1
    except Exception:
        pass
    return valid_count, tmp_count


def filter_redundant_parent_deps(dependencies):
    if not dependencies:
        return []
    rels = [d.get("rel", "").rstrip("/") if isinstance(d, dict) else str(d).rstrip("/") for d in dependencies]
    filtered = []
    for i, d in enumerate(dependencies):
        r = rels[i]
        if any(other != r and other.startswith(r + "/") for other in rels):
            continue
        filtered.append(d)
    return filtered


def check_dependencies_on_disk_or_sync(dependencies, hip_rel_path="", expected_job_frames=None):
    clean_deps = filter_redundant_parent_deps(dependencies)
    if not clean_deps:
        return True, 100.0, "Ready (No external assets required)"

    missing_rels = []
    total_expected = 0
    total_present = 0

    for dep in clean_deps:
        if isinstance(dep, dict):
            rel_p = dep.get("rel", "")
            expected_count = max(1, int(dep.get("file_count", 1)))
        else:
            rel_p = str(dep)
            expected_count = 1

        abs_p = os.path.join(PROJECT_DIR, rel_p)
        local_count, tmp_count = count_direct_files_on_disk(abs_p)

        is_folder_ready = False
        if tmp_count == 0 and local_count > 0:
            if local_count >= expected_count:
                is_folder_ready = True
            elif expected_job_frames and local_count >= expected_job_frames:
                is_folder_ready = True
            elif expected_count > 1 and local_count >= (expected_count - 1):
                is_folder_ready = True

        total_expected += expected_count
        if is_folder_ready:
            total_present += expected_count
        else:
            total_present += min(expected_count, local_count)
            missing_rels.append(rel_p)

    if not missing_rels:
        return True, 100.0, "All caches, HDRIs & textures verified on disk (100%)"

    grouped = {}
    for rp in missing_rels:
        sk = extract_shot_key(rp) or extract_shot_key(hip_rel_path)
        sf = extract_subfolder(rp)
        grouped.setdefault(sk, set())
        if sf:
            grouped[sk].add(sf)

    for sk, sfs in grouped.items():
        trigger_jarvis_sync("pull", shot_key=sk, subfolders=sorted(sfs) or None, blocking=False, min_interval=15.0, render_bypass=True)

    pct = round((total_present / float(max(1, total_expected))) * 100.0, 1)
    return False, pct, f"Pulling {len(missing_rels)} asset folder(s) via Jarvis Sync ({total_present}/{total_expected} files)"


def format_duration_str(seconds):
    if seconds is None or seconds < 0:
        return "-"
    seconds = float(seconds)
    if seconds < 60:
        return f"{seconds:.1f}s"
    m = int(seconds // 60)
    s = int(seconds % 60)
    if m < 60:
        return f"{m:02d}m {s:02d}s"
    h = int(m // 60)
    m = int(m % 60)
    return f"{h:02d}h {m:02d}m {s:02d}s"


def remove_rendered_frame_files_on_disk(out_rel_dir, frame_num):
    if not out_rel_dir:
        return
    out_abs = os.path.join(PROJECT_DIR, out_rel_dir)
    if not os.path.exists(out_abs):
        return
    pat = re.compile(rf"(?<!\d)0*{frame_num}(?!\d)")
    try:
        for fn in os.listdir(out_abs):
            if pat.search(fn):
                try:
                    os.remove(os.path.join(out_abs, fn))
                except Exception:
                    pass
    except Exception:
        pass


def get_frame_details_list(job_id, out_rel_dir, start_f, end_f, tasks):
    fdir = get_job_frames_dir(job_id)
    done_meta = {}
    claim_meta = {}
    pause_meta = {}
    skip_meta = {}

    if os.path.exists(fdir):
        for fn in os.listdir(fdir):
            fpath = os.path.join(fdir, fn)
            if fn.endswith(".done"):
                try:
                    fnum = int(fn.split(".")[0])
                    mtime = os.path.getmtime(fpath)
                    dt_str = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
                    with open(fpath, "r", encoding="utf-8") as fp:
                        raw = fp.read().strip()
                    try:
                        j_info = json.loads(raw)
                        done_meta[fnum] = {
                            "worker": j_info.get("worker", "Unknown"),
                            "completed_at": j_info.get("completed_at", dt_str),
                            "duration": j_info.get("duration", "-"),
                        }
                    except Exception:
                        done_meta[fnum] = {"worker": raw or "Unknown", "completed_at": dt_str, "duration": "-"}
                except Exception:
                    pass
            elif fn.endswith(".skip"):
                try:
                    fnum = int(fn.split(".")[0])
                    mtime = os.path.getmtime(fpath)
                    skip_meta[fnum] = {"datetime": datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")}
                except Exception:
                    pass
            elif fn.endswith(".pause"):
                try:
                    fnum = int(fn.split(".")[0])
                    mtime = os.path.getmtime(fpath)
                    pause_meta[fnum] = {"datetime": datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")}
                except Exception:
                    pass
            elif fn.endswith(".claim"):
                try:
                    fnum = int(fn.split(".")[0])
                    mtime = os.path.getmtime(fpath)
                    if time.time() - mtime < 900:
                        dt_str = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
                        with open(fpath, "r", encoding="utf-8") as fp:
                            raw = fp.read().strip()
                        try:
                            j_info = json.loads(raw)
                            claim_meta[fnum] = {
                                "worker": j_info.get("worker", "Rendering"),
                                "started_at": j_info.get("started_at", dt_str),
                                "start_ts": float(j_info.get("start_ts", mtime)),
                                "state": j_info.get("state", "rendering"),
                            }
                        except Exception:
                            claim_meta[fnum] = {"worker": raw or "Rendering", "started_at": dt_str, "start_ts": mtime, "state": "rendering"}
                except Exception:
                    pass

    retried_marker_dir = os.path.join(fdir, "_retried")
    retried_frames = set()
    if os.path.exists(retried_marker_dir):
        for rfn in os.listdir(retried_marker_dir):
            if rfn.isdigit():
                retried_frames.add(int(rfn))

    log_regex = re.compile(r"\[(.*?)\]\s+\[(.*?)\]\s+Frame\s+(\d+)\s+complete(?:\s+in\s+([^\(]+))?")
    for t in (tasks or {}).values():
        t_worker = t.get("device_name", "Blade")
        for line in t.get("logs", []):
            m = log_regex.search(line)
            if m:
                ts_val, w_val, f_str, dur_val = m.group(1), m.group(2), m.group(3), m.group(4)
                fnum = int(f_str)
                if start_f <= fnum <= end_f and fnum not in done_meta and fnum not in retried_frames and fnum not in pause_meta and fnum not in skip_meta:
                    done_meta[fnum] = {
                        "worker": w_val or t_worker,
                        "completed_at": ts_val,
                        "duration": dur_val.strip() if dur_val else "-",
                    }

    if out_rel_dir:
        out_abs = os.path.join(PROJECT_DIR, out_rel_dir)
        if os.path.exists(out_abs):
            for fn in os.listdir(out_abs):
                if fn.endswith(".tmp") or fn.endswith(".part"):
                    continue
                matches = re.findall(r"(\d{4,})", fn)
                for m in matches:
                    fnum = int(m)
                    if start_f <= fnum <= end_f and fnum not in done_meta and fnum not in pause_meta and fnum not in skip_meta:
                        fpath = os.path.join(out_abs, fn)
                        mtime = os.path.getmtime(fpath)
                        done_meta[fnum] = {
                            "worker": "Synced / Disk",
                            "completed_at": datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
                            "duration": "-",
                        }

    active_blade_frames = {}
    for t in (tasks or {}).values():
        if t.get("status") == "rendering" and t.get("current_frame") is not None:
            active_blade_frames[int(t["current_frame"])] = t.get("device_name", "Blade")

    frame_rows = []
    now = time.time()
    finished_or_skipped_count = 0

    for idx, fnum in enumerate(range(start_f, end_f + 1)):
        if fnum in skip_meta:
            finished_or_skipped_count += 1
            frame_rows.append({
                "task_id": idx, "frame": fnum, "status": "Skipped", "progress": 100,
                "worker": "Skipped by User", "datetime": skip_meta[fnum]["datetime"], "duration": "-",
            })
        elif fnum in pause_meta and fnum not in done_meta:
            frame_rows.append({
                "task_id": idx, "frame": fnum, "status": "Paused", "progress": 0,
                "worker": "Paused by User", "datetime": pause_meta[fnum]["datetime"], "duration": "-",
            })
        elif fnum in done_meta:
            finished_or_skipped_count += 1
            info = done_meta[fnum]
            frame_rows.append({
                "task_id": idx, "frame": fnum, "status": "Completed", "progress": 100,
                "worker": info["worker"], "datetime": info["completed_at"], "duration": info["duration"],
            })
        elif fnum in active_blade_frames or (fnum in claim_meta and claim_meta[fnum].get("state") == "rendering"):
            c_info = claim_meta.get(fnum, {})
            worker_name = c_info.get("worker") or active_blade_frames.get(fnum, "Blade")
            started_str = c_info.get("started_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            elapsed = format_duration_str(now - c_info["start_ts"]) if "start_ts" in c_info else "Rendering..."
            frame_rows.append({
                "task_id": idx, "frame": fnum, "status": "Rendering", "progress": 50,
                "worker": worker_name, "datetime": started_str, "duration": elapsed,
            })
        elif fnum in claim_meta and claim_meta[fnum].get("state") == "reserved":
            c_info = claim_meta[fnum]
            frame_rows.append({
                "task_id": idx, "frame": fnum, "status": "Queued", "progress": 0,
                "worker": f"{c_info.get('worker', 'Blade')} (Chunk)", "datetime": "-", "duration": "-",
            })
        else:
            frame_rows.append({
                "task_id": idx, "frame": fnum, "status": "Queued", "progress": 0,
                "worker": "-", "datetime": "-", "duration": "-",
            })

    return frame_rows, finished_or_skipped_count


def get_task_state_filepath(job_id, task_key):
    return os.path.join(get_jobs_dir(), f"state_{job_id}_{task_key}.json")


def load_merged_job(job_path):
    try:
        with open(job_path, "r", encoding="utf-8") as f:
            job = json.load(f)
    except Exception:
        return None

    job_id = job.get("id")
    if not job_id:
        return None

    dcc = (job.get("dcc") or "houdini").lower()
    job["dcc"] = dcc
    job["frames_per_blade"] = max(1, int(job.get("frames_per_blade", default_chunk_for_dcc(dcc))))
    job["shot_key"] = extract_shot_key(job.get("hip_rel_path", "")) or extract_shot_key(job.get("output_rel_dir", ""))
    job["can_manage_machines"] = can_manage_job_machines(job)
    job["dependencies"] = filter_redundant_parent_deps(job.get("dependencies", []))
    start_f = int(job.get("start_frame", 1001))
    end_f = int(job.get("end_frame", 1100))
    total_job_frames = max(1, end_f - start_f + 1)

    tasks = job.get("tasks", {})
    for t_key, task in tasks.items():
        s_file = get_task_state_filepath(job_id, t_key)
        if os.path.exists(s_file):
            try:
                with open(s_file, "r", encoding="utf-8") as sf:
                    s_data = json.load(sf)
                if s_data.get("updated_ts", 0) >= job.get("action_ts", 0):
                    s_data["start_frame"] = start_f
                    s_data["end_frame"] = end_f
                    s_data["device_id"] = task["device_id"]
                    s_data["device_name"] = task["device_name"]
                    task.update(s_data)
            except Exception:
                pass

    frame_rows, done_or_skipped_count = get_frame_details_list(job_id, job.get("output_rel_dir", ""), start_f, end_f, tasks)
    job["frame_list"] = frame_rows

    queued_frames_left = sum(1 for r in frame_rows if r["status"] in ("Queued", "Rendering"))
    paused_frames_count = sum(1 for r in frame_rows if r["status"] == "Paused")

    effective_done = min(total_job_frames, done_or_skipped_count)
    job["completed_frames_count"] = effective_done
    job["total_frames_count"] = total_job_frames
    job["progress"] = round((effective_done / float(total_job_frames)) * 100.0, 1)

    task_list = list(tasks.values())
    if task_list:
        for t in task_list:
            t["progress"] = round((t.get("completed_frames", 0) / float(total_job_frames)) * 100.0, 1)
            if effective_done >= total_job_frames and queued_frames_left == 0 and paused_frames_count == 0:
                t["status"] = "done"

        states = [t.get("status", "queued") for t in task_list]
        if job.get("status") == "paused":
            for t in task_list:
                if t.get("status") != "done":
                    t["status"] = "paused"
        elif effective_done >= total_job_frames and queued_frames_left == 0 and paused_frames_count == 0:
            job["status"] = "done"
            job["progress"] = 100.0
        elif any(s == "rendering" for s in states):
            job["status"] = "rendering"
        elif any(s == "waiting_sync" for s in states):
            job["status"] = "waiting_sync"
        elif paused_frames_count > 0 and queued_frames_left == 0:
            job["status"] = "paused"
        elif any(s == "failed" for s in states):
            job["status"] = "failed"
        else:
            job["status"] = "queued"

    return job


class RenderWorkerDaemon(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.my_id, self.my_name = get_local_machine_info()

    def is_job_submitted_by_this_machine(self, job):
        self.my_id, self.my_name = get_local_machine_info()
        os_hostname = (os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "").lower()
        local_user = get_local_configured_username().lower()

        sub_id = job.get("submitter_id", "")
        sub_name = job.get("submitter_name", "").lower()
        job_user = job.get("user", "").lower()

        if sub_id and self.my_id and sub_id == self.my_id:
            return True
        if sub_name and sub_name in (self.my_name.lower(), os_hostname):
            return True
        if local_user and job_user == local_user and sub_name in ("", self.my_name.lower(), os_hostname):
            return True
        return False

    def is_task_assigned_to_me(self, job, task):
        self.my_id, self.my_name = get_local_machine_info()
        local_user = get_local_configured_username()
        return does_task_match_local_node(job, task, local_user, self.my_id, self.my_name)

    def write_my_task_state(self, job_id, task_key, base_task, updates, log_line=None):
        s_file = get_task_state_filepath(job_id, task_key)
        current = dict(base_task)
        if os.path.exists(s_file):
            try:
                with open(s_file, "r", encoding="utf-8") as f:
                    current.update(json.load(f))
            except Exception:
                pass

        current.update(updates)
        current["updated_ts"] = time.time()
        if log_line:
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            logs = current.get("logs", [])
            logs.append(f"[{ts}] [{self.my_name}] {log_line}")
            current["logs"] = logs[-200:]

        try:
            with open(s_file, "w", encoding="utf-8") as f:
                json.dump(current, f, indent=4)
        except Exception as e:
            print(f"Error writing task state: {e}")

    def run(self):
        last_queue_sync = 0.0
        while True:
            try:
                mode = get_blade_mode()
                if mode != "disabled":
                    now = time.time()
                    if not is_local_user_admin() and (now - last_queue_sync >= 10.0):
                        last_queue_sync = now
                        sync_manager_request(
                            "/api/render_sync",
                            method="POST",
                            payload={
                                "mode": "two_way",
                                "selected_shots": [],
                                "blocking": False,
                                "render_bypass": True,
                            },
                            timeout=4.0,
                        )
                    self.poll_queue(mode)
            except Exception as e:
                print(f"Worker Poll Error: {e}")
            time.sleep(2.5)

    def poll_queue(self, blade_mode):
        jdir = get_jobs_dir()
        jobs = []
        for fname in os.listdir(jdir):
            if fname.startswith("job_") and fname.endswith(".json"):
                j = load_merged_job(os.path.join(jdir, fname))
                if j:
                    jobs.append(j)

        jobs.sort(key=lambda x: (-int(x.get("priority", 50)), x.get("created_ts", 0)))

        for job in jobs:
            job_id = job.get("id")
            is_submitter = self.is_job_submitted_by_this_machine(job)

            if is_submitter and any(not t.get("is_local") for t in job.get("tasks", {}).values()):
                if job.get("status") in ("rendering", "done"):
                    out_rel = job.get("output_rel_dir", "")
                    sk = extract_shot_key(out_rel) or job.get("shot_key", "")
                    sub = extract_subfolder(out_rel)
                    trigger_jarvis_sync("pull", shot_key=sk, subfolders=[sub] if sub else None, blocking=False, min_interval=20.0, render_bypass=True)

            if job.get("status") in ["paused", "done", "failed"]:
                continue

            if blade_mode == "local_only" and not is_submitter:
                continue

            has_queued_frames = any(f["status"] == "Queued" for f in job.get("frame_list", []))
            if not has_queued_frames:
                continue

            task_items = list(job.get("tasks", {}).items())
            for blade_idx, (task_key, task) in enumerate(task_items):
                if not self.is_task_assigned_to_me(job, task):
                    continue

                proc_key = f"{job_id}_{task_key}"
                t_status = task.get("status", "queued")

                if (t_status in ["queued", "waiting_sync"] or (t_status == "done" and has_queued_frames)) and proc_key not in ACTIVE_PROCESSES:
                    hip_rel = job.get("hip_rel_path", "")
                    hip_abs = os.path.join(PROJECT_DIR, hip_rel).replace("\\", "/")

                    if not is_submitter:
                        if not os.path.exists(hip_abs):
                            shot_key = extract_shot_key(hip_rel)
                            hip_sub = extract_subfolder(hip_rel)
                            trigger_jarvis_sync("pull", shot_key=shot_key, subfolders=[hip_sub] if hip_sub else None, blocking=False, min_interval=15.0, render_bypass=True)
                            self.write_my_task_state(
                                job_id, task_key, task,
                                {"status": "waiting_sync", "sync_pct": 0.0},
                                f"Pulling scene file via Jarvis Sync ({hip_rel})..."
                            )
                            continue

                        job_frame_count = int(job.get("end_frame", 1100)) - int(job.get("start_frame", 1001)) + 1
                        deps_ok, sync_pct, sync_msg = check_dependencies_on_disk_or_sync(
                            job.get("dependencies", []),
                            hip_rel_path=hip_rel,
                            expected_job_frames=job_frame_count
                        )
                        if not deps_ok:
                            self.write_my_task_state(
                                job_id, task_key, task,
                                {"status": "waiting_sync", "sync_pct": sync_pct},
                                sync_msg
                            )
                            continue

                    ACTIVE_PROCESSES[proc_key] = {"proc": None, "current_frame": None}
                    t = threading.Thread(
                        target=self.execute_dynamic_render_task,
                        args=(job, task_key, task, blade_idx, len(task_items)),
                        daemon=True
                    )
                    t.start()

    def execute_dynamic_render_task(self, job, task_key, task, blade_idx, total_blades):
        job_id = job["id"]
        proc_key = f"{job_id}_{task_key}"
        start_f = int(job["start_frame"])
        end_f = int(job["end_frame"])
        dcc = (job.get("dcc") or "houdini").lower()
        chunk_size = max(1, int(job.get("frames_per_blade", default_chunk_for_dcc(dcc))))

        hip_rel = job["hip_rel_path"]
        hip_abs = os.path.join(PROJECT_DIR, hip_rel).replace("\\", "/")
        out_rel_dir = job.get("output_rel_dir", "")
        out_abs_dir = os.path.join(PROJECT_DIR, out_rel_dir).replace("\\", "/")
        os.makedirs(out_abs_dir, exist_ok=True)
        frames_dir = get_job_frames_dir(job_id).replace("\\", "/")

        shot_key = extract_shot_key(out_rel_dir) or extract_shot_key(hip_rel)
        out_sub = extract_subfolder(out_rel_dir)

        rop_path = job["rop_path"]
        worker_display_name = task.get("device_name") or self.my_name

        self.write_my_task_state(
            job_id, task_key, task,
            {"status": "rendering", "sync_pct": 100.0, "started_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            f"[{dcc.upper()}] Assets verified! Joined frame pool ({start_f}-{end_f}) [Chunk: {chunk_size}f sequential, Priority {job.get('priority', 50)}]"
        )

        if dcc in ("nuke", "blender"):
            dcc_bin = (
                find_nuke_executable(job.get("nuke_path", ""))
                if dcc == "nuke"
                else find_blender_executable(job.get("blender_path", ""))
            )
            if not dcc_bin or not os.path.exists(dcc_bin):
                self.write_my_task_state(
                    job_id, task_key, task,
                    {"status": "failed", "current_frame": None},
                    f"[{dcc.upper()}] Executable not found on blade ({job.get('blender_path' if dcc == 'blender' else 'nuke_path') or dcc})."
                )
                return

            env = os.environ.copy()
            nuke_tools_dir = os.path.join(BASE_DIR, "nuke_tools")
            for var_name in ("NUKE_PATH", "PYTHONPATH"):
                existing = env.get(var_name, "")
                env[var_name] = f"{nuke_tools_dir}{os.pathsep}{existing}" if existing else nuke_tools_dir
            env["JARVIS_FARM_RENDER"] = "1"

            kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True, "bufsize": 1, "env": env}
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000

            all_frames = list(range(start_f, end_f + 1))
            chunks = [all_frames[i:i + chunk_size] for i in range(0, len(all_frames), chunk_size)]
            if blade_idx == 1:
                chunks.reverse()
            elif blade_idx >= 2 and len(chunks) > 1:
                mid = len(chunks) // 2
                chunks = chunks[mid:] + chunks[:mid]

            def _is_unavail(f_num):
                for ext in (".done", ".skip", ".pause"):
                    if os.path.exists(os.path.join(frames_dir, f"{f_num}{ext}")):
                        return True
                cf_path = os.path.join(frames_dir, f"{f_num}.claim")
                if os.path.exists(cf_path) and (time.time() - os.path.getmtime(cf_path) < 900):
                    return True
                return False

            s_file = get_task_state_filepath(job_id, task_key)
            completed = 0
            if os.path.exists(s_file):
                try:
                    with open(s_file, "r", encoding="utf-8") as sf:
                        completed = int(json.load(sf).get("completed_frames", 0))
                except Exception:
                    completed = 0

            try:
                while True:
                    mode_now = get_blade_mode()
                    if mode_now == "disabled" or (mode_now == "local_only" and not self.is_job_submitted_by_this_machine(job)):
                        self.write_my_task_state(job_id, task_key, task, {"status": "paused", "current_frame": None}, f"Blade mode switched to {mode_now} -> Paused.")
                        return

                    jfile_check = os.path.join(get_jobs_dir(), f"{job_id}.json")
                    if os.path.exists(jfile_check):
                        try:
                            with open(jfile_check, "r", encoding="utf-8") as jf:
                                live_job = json.load(jf)
                            if live_job.get("status") == "paused" or task_key not in live_job.get("tasks", {}):
                                return
                        except Exception:
                            pass

                    claimed_batch = []
                    batch_ts = time.time()
                    batch_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    for ch in chunks:
                        avail = [f_num for f_num in ch if not _is_unavail(f_num)]
                        if avail:
                            for f_num in avail:
                                with open(os.path.join(frames_dir, f"{f_num}.claim"), "w", encoding="utf-8") as cf:
                                    json.dump({"worker": worker_display_name, "started_at": batch_dt, "start_ts": batch_ts, "state": "reserved"}, cf)
                            claimed_batch = avail
                            break

                    if not claimed_batch:
                        break

                    for claimed_f in claimed_batch:
                        if os.path.exists(os.path.join(frames_dir, f"{claimed_f}.pause")) or os.path.exists(os.path.join(frames_dir, f"{claimed_f}.skip")):
                            try:
                                os.remove(os.path.join(frames_dir, f"{claimed_f}.claim"))
                            except Exception:
                                pass
                            continue

                        t0 = time.time()
                        f_start_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        with open(os.path.join(frames_dir, f"{claimed_f}.claim"), "w", encoding="utf-8") as cf:
                            json.dump({"worker": worker_display_name, "started_at": f_start_dt, "start_ts": t0, "state": "rendering"}, cf)

                        self.write_my_task_state(
                            job_id, task_key, task,
                            {"status": "rendering", "current_frame": claimed_f},
                            f"Rendering frame {claimed_f}..."
                        )

                        if dcc == "nuke":
                            r_cmd = [dcc_bin, "-x", "-X", rop_path, "-F", f"{claimed_f}-{claimed_f}", hip_abs]
                        else:
                            r_cmd = [dcc_bin, "-b", hip_abs, "-f", str(claimed_f)]

                        proc = subprocess.Popen(r_cmd, **kwargs)
                        ACTIVE_PROCESSES[proc_key] = {"proc": proc, "current_frame": claimed_f}

                        tail_lines = []
                        interrupted = False
                        for line in proc.stdout:
                            mode_now = get_blade_mode()
                            if mode_now == "disabled" or (mode_now == "local_only" and not self.is_job_submitted_by_this_machine(job)):
                                proc.kill()
                                for rem_f in claimed_batch:
                                    try: os.remove(os.path.join(frames_dir, f"{rem_f}.claim"))
                                    except Exception: pass
                                self.write_my_task_state(job_id, task_key, task, {"status": "paused", "current_frame": None}, f"Blade mode switched to {mode_now} -> Paused.")
                                return

                            if os.path.exists(jfile_check):
                                try:
                                    with open(jfile_check, "r", encoding="utf-8") as jf:
                                        live_job = json.load(jf)
                                    if live_job.get("status") == "paused" or task_key not in live_job.get("tasks", {}):
                                        proc.kill()
                                        for rem_f in claimed_batch:
                                            try: os.remove(os.path.join(frames_dir, f"{rem_f}.claim"))
                                            except Exception: pass
                                        return
                                except Exception:
                                    pass

                            if os.path.exists(os.path.join(frames_dir, f"{claimed_f}.pause")) or os.path.exists(os.path.join(frames_dir, f"{claimed_f}.skip")):
                                proc.kill()
                                interrupted = True
                                break

                            line_s = line.strip()
                            if not line_s:
                                continue
                            tail_lines.append(line_s)
                            if len(tail_lines) > 25:
                                tail_lines.pop(0)
                            if "Error" in line_s or "Traceback" in line_s or line_s.startswith("Saved:"):
                                self.write_my_task_state(job_id, task_key, task, {}, line_s)

                        proc.wait()
                        if interrupted:
                            try: os.remove(os.path.join(frames_dir, f"{claimed_f}.claim"))
                            except Exception: pass
                            continue

                        if proc.returncode != 0:
                            for rem_f in claimed_batch:
                                try: os.remove(os.path.join(frames_dir, f"{rem_f}.claim"))
                                except Exception: pass
                            # Check if killed externally by user pause/cancel
                            cur_job = load_merged_job(jfile_check) if os.path.exists(jfile_check) else {}
                            if cur_job and cur_job.get("status") == "paused":
                                return
                            err_tail = " | ".join(tail_lines[-6:]) if tail_lines else f"exit code {proc.returncode}"
                            self.write_my_task_state(
                                job_id, task_key, task,
                                {"status": "failed", "current_frame": None},
                                f"JARVIS_ERROR: Frame {claimed_f} failed ({proc.returncode}): {err_tail}"
                            )
                            return

                        dur = max(0.1, time.time() - t0)
                        dur_str = f"{dur:.1f}s" if dur < 60 else f"{int(dur // 60):02d}m {int(dur % 60):02d}s"
                        end_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        with open(os.path.join(frames_dir, f"{claimed_f}.done"), "w", encoding="utf-8") as df:
                            json.dump({"worker": worker_display_name, "started_at": f_start_dt, "completed_at": end_dt, "duration": dur_str}, df)
                        try:
                            os.remove(os.path.join(frames_dir, f"{claimed_f}.claim"))
                        except Exception:
                            pass
                        completed += 1
                        if not self.is_job_submitted_by_this_machine(job):
                            trigger_jarvis_sync("push", shot_key=shot_key, subfolders=[out_sub] if out_sub else None, blocking=False, min_interval=10.0, render_bypass=True)
                        self.write_my_task_state(
                            job_id, task_key, task,
                            {"status": "rendering", "completed_frames": completed, "current_frame": claimed_f},
                            f"Frame {claimed_f} complete in {dur_str} (Blade total: {completed}) -> Syncing back to submitter"
                        )

                if not self.is_job_submitted_by_this_machine(job):
                    trigger_jarvis_sync("push", shot_key=shot_key, subfolders=[out_sub] if out_sub else None, blocking=False, min_interval=0.0, render_bypass=True)
                self.write_my_task_state(
                    job_id, task_key, task,
                    {"status": "done", "completed_frames": completed, "current_frame": None, "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                    f"No remaining queued frames in pool. Blade finished ({completed} frames rendered)."
                )
            except Exception as e:
                self.write_my_task_state(job_id, task_key, task, {"status": "failed", "current_frame": None}, f"Execution exception: {e}")
            finally:
                ACTIVE_PROCESSES.pop(proc_key, None)
            return
        else:
            hython_bin = find_hython_executable(job.get("hython_path", ""))
            runner_code = f"""
import hou, sys, os, re, time, json, datetime

hip_path = {repr(hip_abs)}
rop_path = {repr(rop_path)}
start_f = {start_f}
end_f = {end_f}
chunk_size = {chunk_size}
frames_dir = {repr(frames_dir)}
out_dir = {repr(out_abs_dir)}
blade_idx = {blade_idx}
my_name = {repr(worker_display_name)}

hou.hipFile.load(hip_path, suppress_save_prompt=True, ignore_load_warnings=True)
rop = hou.node(rop_path)
if not rop:
    print("JARVIS_ERROR: Node not found: " + rop_path, flush=True)
    sys.exit(1)

target_rop = rop
if rop.type().category().name() == "Lop":
    inner = rop.node("rop_usdrender") or rop.node("usdrender_rop1")
    if inner:
        target_rop = inner

all_frames = list(range(start_f, end_f + 1))
chunks = [all_frames[i:i + chunk_size] for i in range(0, len(all_frames), chunk_size)]
if blade_idx == 1:
    chunks.reverse()
elif blade_idx >= 2 and len(chunks) > 1:
    mid = len(chunks) // 2
    chunks = chunks[mid:] + chunks[:mid]

def is_frame_unavailable(f):
    done_file = os.path.join(frames_dir, f"{{f}}.done")
    skip_file = os.path.join(frames_dir, f"{{f}}.skip")
    pause_file = os.path.join(frames_dir, f"{{f}}.pause")
    claim_file = os.path.join(frames_dir, f"{{f}}.claim")
    if os.path.exists(done_file) or os.path.exists(skip_file) or os.path.exists(pause_file):
        return True
    if os.path.exists(claim_file):
        if time.time() - os.path.getmtime(claim_file) < 900:
            return True
    if os.path.exists(out_dir):
        pat = re.compile(rf'(?<!\\d)0*{{f}}(?!\\d)')
        for fn in os.listdir(out_dir):
            if not fn.endswith(".tmp") and not fn.endswith(".part"):
                if pat.search(fn):
                    return True
    return False

while True:
    claimed_batch = []
    batch_t0 = time.time()
    start_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for ch in chunks:
        avail = [f for f in ch if not is_frame_unavailable(f)]
        if avail:
            for f in avail:
                try:
                    with open(os.path.join(frames_dir, f"{{f}}.claim"), "w") as cf:
                        json.dump({{"worker": my_name, "started_at": start_dt, "start_ts": batch_t0, "state": "reserved"}}, cf)
                except Exception:
                    pass
            claimed_batch = avail
            break

    if not claimed_batch:
        break

    for claimed_f in claimed_batch:
        frame_t0 = time.time()
        f_start_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(os.path.join(frames_dir, f"{{claimed_f}}.claim"), "w") as cf:
                json.dump({{"worker": my_name, "started_at": f_start_dt, "start_ts": frame_t0, "state": "rendering"}}, cf)
        except Exception:
            pass
        print(f"JARVIS_FRAME_START:{{claimed_f}}", flush=True)
        try:
            if hasattr(target_rop, "render"):
                target_rop.render(frame_range=(claimed_f, claimed_f, 1), verbose=False, output_progress=False)
            else:
                hou.setFrame(claimed_f)
                rop.parm("execute").pressButton()

            if os.path.exists(os.path.join(frames_dir, f"{{claimed_f}}.pause")) or os.path.exists(os.path.join(frames_dir, f"{{claimed_f}}.skip")):
                try: os.remove(os.path.join(frames_dir, f"{{claimed_f}}.claim"))
                except Exception: pass
                continue

            dur_sec = max(0.1, time.time() - frame_t0)
            dur_str = f"{{dur_sec:.1f}}s" if dur_sec < 60 else f"{{int(dur_sec // 60):02d}}m {{int(dur_sec % 60):02d}}s"
            end_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            with open(os.path.join(frames_dir, f"{{claimed_f}}.done"), "w") as df:
                json.dump({{
                    "worker": my_name,
                    "started_at": f_start_dt,
                    "completed_at": end_dt,
                    "duration": dur_str,
                    "duration_sec": round(dur_sec, 2)
                }}, df)
            try: os.remove(os.path.join(frames_dir, f"{{claimed_f}}.claim"))
            except Exception: pass
            print(f"JARVIS_FRAME_DONE:{{claimed_f}}:{{dur_str}}", flush=True)
        except Exception as e:
            for rem_f in claimed_batch:
                try: os.remove(os.path.join(frames_dir, f"{{rem_f}}.claim"))
                except Exception: pass
            print(f"JARVIS_ERROR: Frame {{claimed_f}} failed: {{e}}", flush=True)
            sys.exit(2)
"""
            cmd = [hython_bin, "-c", runner_code]

        env = os.environ.copy()
        nuke_tools_dir = os.path.join(BASE_DIR, "nuke_tools")
        for var_name in ("NUKE_PATH", "PYTHONPATH"):
            existing = env.get(var_name, "")
            env[var_name] = f"{nuke_tools_dir}{os.pathsep}{existing}" if existing else nuke_tools_dir
        env["JARVIS_FARM_RENDER"] = "1"

        kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True, "bufsize": 1, "env": env}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000

        try:
            proc = subprocess.Popen(cmd, **kwargs)
            ACTIVE_PROCESSES[proc_key] = {"proc": proc, "current_frame": None}
            s_file = get_task_state_filepath(job_id, task_key)
            completed = 0
            if os.path.exists(s_file):
                try:
                    with open(s_file, "r", encoding="utf-8") as sf:
                        completed = int(json.load(sf).get("completed_frames", 0))
                except Exception:
                    completed = 0

            for line in proc.stdout:
                mode_now = get_blade_mode()
                if mode_now == "disabled" or (mode_now == "local_only" and not self.is_job_submitted_by_this_machine(job)):
                    proc.kill()
                    self.write_my_task_state(job_id, task_key, task, {"status": "paused", "current_frame": None}, f"Blade mode switched to {mode_now} -> Paused.")
                    return

                jfile_check = os.path.join(get_jobs_dir(), f"{job_id}.json")
                if os.path.exists(jfile_check):
                    try:
                        with open(jfile_check, "r", encoding="utf-8") as jf:
                            live_job = json.load(jf)
                        if live_job.get("status") == "paused" or task_key not in live_job.get("tasks", {}):
                            proc.kill()
                            return
                    except Exception:
                        pass

                line_s = line.strip()
                if not line_s:
                    continue
                if line_s.startswith("JARVIS_FRAME_START:"):
                    curr_f = int(line_s.split(":")[1])
                    if proc_key in ACTIVE_PROCESSES:
                        ACTIVE_PROCESSES[proc_key]["current_frame"] = curr_f
                    self.write_my_task_state(
                        job_id, task_key, task,
                        {"status": "rendering", "current_frame": curr_f},
                        f"Rendering frame {curr_f}..."
                    )
                elif line_s.startswith("JARVIS_FRAME_DONE:"):
                    parts = line_s.split(":")
                    done_f = int(parts[1])
                    dur_info = parts[2] if len(parts) > 2 else ""
                    completed += 1
                    if not self.is_job_submitted_by_this_machine(job):
                        trigger_jarvis_sync("push", shot_key=shot_key, subfolders=[out_sub] if out_sub else None, blocking=False, min_interval=10.0, render_bypass=True)
                    self.write_my_task_state(
                        job_id, task_key, task,
                        {"status": "rendering", "completed_frames": completed, "current_frame": done_f},
                        f"Frame {done_f} complete in {dur_info} (Blade total: {completed}) -> Syncing back to submitter"
                    )
                elif "JARVIS_ERROR:" in line_s or "Error" in line_s:
                    self.write_my_task_state(job_id, task_key, task, {}, line_s)

            proc.wait()
            if proc.returncode == 0:
                if not self.is_job_submitted_by_this_machine(job):
                    trigger_jarvis_sync("push", shot_key=shot_key, subfolders=[out_sub] if out_sub else None, blocking=False, min_interval=0.0, render_bypass=True)
                self.write_my_task_state(
                    job_id, task_key, task,
                    {"status": "done", "completed_frames": completed, "current_frame": None, "finished_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                    f"No remaining queued frames in pool. Blade finished ({completed} frames rendered)."
                )
            elif proc.returncode == 2:
                self.write_my_task_state(
                    job_id, task_key, task,
                    {"status": "failed", "current_frame": None},
                    "Render failed with error (see logs above)."
                )
            else:
                jfile = os.path.join(get_jobs_dir(), f"{job_id}.json")
                cur_job = load_merged_job(jfile) if os.path.exists(jfile) else {}
                if cur_job and cur_job.get("status") != "paused":
                    self.write_my_task_state(job_id, task_key, task, {"status": "queued", "current_frame": None}, "Frame interrupted by user action -> Re-entering pool.")
        except Exception as e:
            self.write_my_task_state(job_id, task_key, task, {"status": "failed"}, f"Execution exception: {e}")
        finally:
            ACTIVE_PROCESSES.pop(proc_key, None)


HTML_UI = r"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Jarvis Tractor - Render Manager</title>
    <style>
        body { margin: 0; font-family: 'Segoe UI', Tahoma, sans-serif; background: #141416; color: #e5e7eb; display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
        header { background: #1c1d21; border-bottom: 1px solid #2e3036; padding: 10px 20px; display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
        .brand { display: flex; align-items: center; gap: 10px; font-size: 17px; font-weight: bold; color: #fff; }
        .brand-badge { background: #0ea5e9; color: #fff; padding: 3px 8px; border-radius: 4px; font-size: 11px; letter-spacing: 1px; }
        .mode-group { display: inline-flex; background: #141416; border: 1px solid #383a42; border-radius: 6px; overflow: hidden; }
        .mode-btn { background: transparent; border: none; color: #9ca3af; padding: 6px 10px; font-size: 11px; font-weight: bold; cursor: pointer; transition: 0.15s; border-right: 1px solid #2e3036; }
        .mode-btn:last-child { border-right: none; }
        .mode-btn:hover { background: #26272c; color: #fff; }
        .mode-btn.active-all { background: rgba(34, 197, 94, 0.2); color: #4ade80; }
        .mode-btn.active-local { background: rgba(14, 165, 233, 0.22); color: #38bdf8; }
        .mode-btn.active-disabled { background: rgba(239, 68, 68, 0.22); color: #f87171; }
        .toolbar-bar { background: #18191e; border-bottom: 1px solid #2e3036; padding: 8px 20px; display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
        .tabs { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
        .tab-btn { background: #26272c; border: 1px solid #383a42; color: #aaa; padding: 6px 12px; border-radius: 5px; cursor: pointer; font-size: 12px; font-weight: 600; }
        .tab-btn.active { background: #0ea5e9; color: #fff; border-color: #0ea5e9; }
        .dcc-btn.active { background: #8b5cf6; color: #fff; border-color: #8b5cf6; }
        .admin-btn { background: #2d2f36; border: 1px solid #434650; color: #f1f5f9; padding: 6px 12px; border-radius: 5px; cursor: pointer; font-size: 12px; font-weight: 700; }
        .admin-btn.groups { background: rgba(14, 165, 233, 0.18); border-color: #0ea5e9; color: #38bdf8; }
        .admin-btn.changes { background: rgba(245, 158, 11, 0.18); border-color: #f59e0b; color: #fbbf24; }
        .admin-btn.cancel-all { background: rgba(239, 68, 68, 0.18); border-color: #dc2626; color: #f87171; }
        .admin-btn.cancel-all:hover { background: #dc2626; color: #fff; }

        /* Resizable Split Layout */
        .main-split { display: flex; flex: 1; overflow: hidden; position: relative; }
        .jobs-pane { width: 52%; min-width: 280px; padding: 14px 18px; overflow-y: auto; flex-shrink: 0; }
        .jobs-pane.full-width { width: 100% !important; flex: 1; }
        .resizer { width: 6px; background: #262830; cursor: col-resize; flex-shrink: 0; transition: background 0.15s; position: relative; }
        .resizer:hover, .resizer.dragging { background: #0ea5e9; }
        .inspector-pane { flex: 1; min-width: 300px; background: #191a1d; padding: 14px 18px; display: flex; flex-direction: column; overflow-y: auto; }
        .inspector-pane.collapsed { display: none; }

        table { width: 100%; border-collapse: collapse; font-size: 13px; }
        th { text-align: left; padding: 9px 10px; background: #1f2024; color: #8b8d96; font-size: 11px; text-transform: uppercase; letter-spacing: 0.8px; border-bottom: 1px solid #2e3036; position: sticky; top: 0; z-index: 2; }
        td { padding: 9px 10px; border-bottom: 1px solid #232429; vertical-align: middle; }
        tr.job-row { cursor: pointer; transition: background 0.15s; }
        tr.job-row:hover { background: #202227; }
        tr.job-row.job-done { color: #4ade80; background: rgba(34, 197, 94, 0.05); }
        tr.job-row.selected { background: #1e293b !important; border-left: 3px solid #0ea5e9; }
        .badge { padding: 3px 9px; border-radius: 12px; font-size: 10px; font-weight: bold; text-transform: uppercase; display: inline-block; }
        .st-rendering { background: rgba(14, 165, 233, 0.2); color: #38bdf8; border: 1px solid #0ea5e9; }
        .st-waiting_sync { background: rgba(245, 158, 11, 0.2); color: #fbbf24; border: 1px solid #f59e0b; }
        .st-queued { background: rgba(156, 163, 175, 0.2); color: #d1d5db; border: 1px solid #6b7280; }
        .st-done { background: rgba(34, 197, 94, 0.25); color: #4ade80; border: 1px solid #22c55e; }
        .st-failed { background: rgba(239, 68, 68, 0.2); color: #f87171; border: 1px solid #ef4444; }
        .st-paused { background: rgba(234, 179, 8, 0.15); color: #facc15; border: 1px solid #eab308; }
        .dcc-tag { font-size: 10px; font-weight: 700; padding: 2px 6px; border-radius: 4px; text-transform: uppercase; margin-right: 6px; }
        .dcc-houdini { background: rgba(249, 115, 22, 0.2); color: #fb923c; border: 1px solid #ea580c; }
        .dcc-nuke { background: rgba(234, 179, 8, 0.2); color: #facc15; border: 1px solid #ca8a04; }
        .dcc-blender { background: rgba(59, 130, 246, 0.2); color: #60a5fa; border: 1px solid #2563eb; }
        .prio-badge { background: #26272c; border: 1px solid #434650; color: #38bdf8; padding: 3px 8px; border-radius: 4px; font-weight: bold; font-size: 11px; }
        .pbar-bg { width: 100%; height: 8px; background: #111; border-radius: 4px; overflow: hidden; border: 1px solid #333; }
        .pbar-fill { height: 100%; background: #0ea5e9; transition: width 0.4s; }
        .pbar-fill.done { background: #22c55e; }
        .pbar-fill.failed { background: #ef4444; }
        .action-btn { background: #2d2f36; border: 1px solid #434650; color: #ddd; padding: 5px 10px; border-radius: 4px; cursor: pointer; font-size: 11px; margin-right: 4px; }
        .action-btn:hover { background: #3f424c; }
        .action-btn.danger:hover { background: #dc2626; border-color: #dc2626; color: #fff; }
        .blade-card { background: #222328; border: 1px solid #32343c; border-radius: 6px; padding: 9px 12px; margin-bottom: 7px; }
        .props-card { background: #222328; border: 1px solid #38bdf844; border-radius: 6px; padding: 11px 12px; margin-bottom: 10px; }
        .machine-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-bottom: 8px; flex-wrap: wrap; }
        .machine-search { background: #141416; color: #fff; border: 1px solid #383a42; border-radius: 4px; padding: 6px 10px; font-size: 12px; flex: 1; min-width: 140px; }
        .machine-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px; max-height: 360px; overflow-y: auto; padding: 8px; background: #141416; border: 1px solid #2e3036; border-radius: 6px; }
        .machine-chip { display: flex; align-items: center; justify-content: space-between; padding: 7px 10px; background: #1e2026; border: 1px solid #32343c; border-radius: 5px; cursor: pointer; user-select: none; transition: 0.15s; font-size: 12px; }
        .machine-chip:hover { border-color: #0ea5e9; background: #242730; }
        .machine-chip.checked { background: rgba(14, 165, 233, 0.14); border-color: #0ea5e9; color: #fff; }
        .machine-chip.unassigned-shot { border-color: #f97316 !important; background: rgba(249, 115, 22, 0.14); }
        .machine-chip.unassigned-shot .m-name { color: #fb923c; }
        .machine-chip input { accent-color: #0ea5e9; width: 15px; height: 15px; cursor: pointer; margin-right: 8px; }
        .m-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
        .m-dot.online { background: #22c55e; box-shadow: 0 0 6px #22c55e; }
        .m-dot.local { background: #38bdf8; box-shadow: 0 0 6px #38bdf8; }
        .m-dot.offline { background: #6b7280; }
        .subtab-bar { display: flex; justify-content: space-between; align-items: center; gap: 6px; margin-top: 8px; border-bottom: 1px solid #2e3036; padding-bottom: 8px; flex-wrap: wrap; }
        .subtab-btn { background: #222328; border: 1px solid #383a42; color: #9ca3af; padding: 6px 14px; border-radius: 5px; cursor: pointer; font-size: 12px; font-weight: bold; }
        .subtab-btn.active { background: #0ea5e9; color: #fff; border-color: #0ea5e9; }
        .frame-batch-bar { display: flex; gap: 5px; align-items: center; }
        .f-btn { background: #26272c; border: 1px solid #434650; color: #e5e7eb; padding: 4px 8px; border-radius: 4px; cursor: pointer; font-size: 11px; font-weight: 600; }
        .f-btn:hover { background: #383a42; }
        .f-btn.pause:hover { border-color: #eab308; color: #facc15; }
        .f-btn.skip:hover { border-color: #a855f7; color: #c084fc; }
        .f-btn.retry:hover { border-color: #22c55e; color: #4ade80; }
        .log-box { background: #0d0e10; border: 1px solid #2a2c32; border-radius: 6px; padding: 12px; font-family: Consolas, monospace; font-size: 11px; color: #9ca3af; flex: 1; overflow-y: auto; white-space: pre-wrap; margin-top: 8px; min-height: 200px; }
        .frames-box { background: #0d0e10; border: 1px solid #2a2c32; border-radius: 6px; flex: 1; overflow-y: auto; margin-top: 8px; min-height: 200px; }
        .frame-table { width: 100%; border-collapse: collapse; font-size: 12px; font-family: 'Segoe UI', Consolas, sans-serif; }
        .frame-table th { background: #18191c; color: #9ca3af; padding: 7px 8px; font-size: 11px; border-bottom: 1px solid #2e3036; position: sticky; top: 0; }
        .frame-table td { padding: 5px 8px; border-bottom: 1px solid #1c1d21; }
        .frow-completed { color: #4ade80; background: rgba(34, 197, 94, 0.08); }
        .frow-rendering { color: #38bdf8; background: rgba(14, 165, 233, 0.12); font-weight: 600; }
        .frow-paused { color: #facc15; background: rgba(234, 179, 8, 0.10); }
        .frow-skipped { color: #c084fc; background: rgba(168, 85, 247, 0.08); }
        .frow-queued { color: #9ca3af; }
        .fbar-wrap { width: 85px; height: 15px; background: #1c1d21; border: 1px solid #333; border-radius: 3px; position: relative; overflow: hidden; }
        .fbar-fill { height: 100%; transition: width 0.3s; }
        .fbar-fill.completed { background: #22c55e; }
        .fbar-fill.rendering { background: #0ea5e9; }
        .fbar-fill.paused { background: #eab308; }
        .fbar-fill.skipped { background: #9333ea; }
        .fbar-fill.queued { background: transparent; }
        .fbar-text { position: absolute; top: 0; left: 0; right: 0; bottom: 0; text-align: center; font-size: 10px; line-height: 15px; color: #fff; font-weight: bold; text-shadow: 0 0 2px #000; }
        .input-dark { background: #141416; color: #fff; border: 1px solid #434650; border-radius: 4px; padding: 4px 8px; font-size: 12px; width: 65px; }

        /* Modals */
        .modal-overlay { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.72); z-index: 100; align-items: center; justify-content: center; }
        .modal-overlay.open { display: flex; }
        .modal-box { background: #1c1d21; border: 1px solid #383a42; border-radius: 10px; width: 780px; max-width: 94vw; max-height: 85vh; display: flex; flex-direction: column; padding: 20px; gap: 12px; }
        .group-cols { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; overflow-y: auto; }
        .group-card { background: #141416; border: 1px solid #2e3036; border-radius: 8px; padding: 12px; display: flex; flex-direction: column; gap: 8px; }
    </style>
</head>
<body>
    <header>
        <div class="brand">
            <span>🎬 JARVIS TRACTOR</span>
            <span class="brand-badge">MULTI-DCC RENDER MANAGER</span>
            <span id="node-badge" style="font-size:12px; color:#9ca3af; font-weight:normal;"></span>
        </div>
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <div class="mode-group" title="Control which jobs this machine is allowed to render">
                <button id="mode-all" class="mode-btn" onclick="setBladeMode('all')">🟢 Farm: All Jobs</button>
                <button id="mode-local" class="mode-btn" onclick="setBladeMode('local_only')">🔵 Local Only</button>
                <button id="mode-disabled" class="mode-btn" onclick="setBladeMode('disabled')">🔴 Disabled</button>
            </div>
            <button id="btn-toggle-insp" class="admin-btn" onclick="toggleInspectorPane()" title="Collapse or expand Inspector panel">◧ Inspector</button>
            <button id="btn-changes" class="admin-btn changes" style="display:none;" onclick="openChangesModal()">📋 Change Log</button>
            <button id="btn-groups" class="admin-btn groups" style="display:none;" onclick="openGroupsModal()">⚙ Render Groups</button>
            <button id="btn-cancel-all" class="admin-btn cancel-all" style="display:none;" onclick="cancelAllRenders()">🛑 Cancel All</button>
        </div>
    </header>

    <div class="toolbar-bar">
        <div class="tabs">
            <span style="font-size:11px; color:#9ca3af; font-weight:700; margin-right:4px;">STATUS:</span>
            <button class="tab-btn active" onclick="setFilter('all', this)">All Jobs</button>
            <button class="tab-btn" onclick="setFilter('active', this)">Active / Syncing</button>
            <button class="tab-btn" onclick="setFilter('done', this)">Completed</button>
            <button class="tab-btn" onclick="setFilter('failed', this)">Failed</button>
        </div>
        <div class="tabs">
            <span style="font-size:11px; color:#9ca3af; font-weight:700; margin-right:4px;">DCC:</span>
            <button class="tab-btn dcc-btn active" onclick="setDccFilter('all', this)">All DCCs</button>
            <button class="tab-btn dcc-btn" onclick="setDccFilter('houdini', this)">🟠 Houdini</button>
            <button class="tab-btn dcc-btn" onclick="setDccFilter('nuke', this)">🟡 Nuke</button>
            <button class="tab-btn dcc-btn" onclick="setDccFilter('blender', this)">🔵 Blender</button>
        </div>
        <div class="tabs" style="gap:6px;">
            <span style="font-size:11px; color:#9ca3af; font-weight:700;">USER:</span>
            <select id="user-filter-select" onchange="setUserFilter(this.value)" style="background:#0f172a; border:1px solid #374151; color:#e5e7eb; padding:4px 8px; border-radius:4px; font-size:12px;">
                <option value="all">All Users</option>
            </select>
            <input type="text" id="job-search-input" class="machine-search" style="min-width:210px; padding:4px 8px; font-size:12px;" placeholder="🔍 Filter by keyword..." oninput="setKeywordFilter(this.value)">
        </div>
    </div>

    <div class="main-split" id="main-split">
        <div class="jobs-pane" id="jobs-pane">
            <table>
                <thead>
                    <tr>
                        <th>Shot / Job Name</th>
                        <th>Priority</th>
                        <th>User</th>
                        <th>Frames</th>
                        <th>Machines (Blades)</th>
                        <th>Status</th>
                        <th width="130">Progress</th>
                        <th>Actions</th>
                    </tr>
                </thead>
                <tbody id="jobs-tbody"></tbody>
            </table>
        </div>
        <div class="resizer" id="pane-resizer" title="Drag to resize panels"></div>
        <div class="inspector-pane" id="inspector">
            <div style="color:#6b7280; text-align:center; margin-top:60px;">Select a render job on the left to inspect per-frame status, set Frames/Blade, or manage blades.</div>
        </div>
    </div>

    <!-- BLADE ALLOCATION POPUP MODAL (ADMIN & SUBMITTER ONLY) -->
    <div id="machines-modal" class="modal-overlay">
        <div class="modal-box">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <h3 style="margin:0; color:#fff;" id="machines-modal-title">💻 Select Render Machines (Blades)</h3>
                <button class="action-btn" onclick="closeMachinesModal()">✕ Close</button>
            </div>
            <div class="machine-toolbar" style="margin-bottom:0;">
                <input type="text" id="modal-machine-search" class="machine-search" placeholder="🔍 Filter machines (Orange = Unassigned Shot)..." oninput="filterModalMachines(this.value)">
                <button class="f-btn" onclick="assignGroupInModal('houdini')">🟠 Houdini Grp</button>
                <button class="f-btn" onclick="assignGroupInModal('nuke')">🟡 Nuke Grp</button>
                <button class="f-btn" onclick="assignGroupInModal('blender')">🔵 Blender Grp</button>
                <button class="f-btn" onclick="toggleAllModalMachines(true)">All</button>
                <button class="f-btn" onclick="toggleAllModalMachines(false)">None</button>
            </div>
            <div id="modal-machine-grid" class="machine-grid"></div>
            <div style="display:flex; justify-content:flex-end; gap:8px;">
                <button class="action-btn" onclick="closeMachinesModal()">Cancel</button>
                <button class="action-btn" style="background:#0ea5e9; color:#fff; border-color:#0ea5e9; font-weight:bold;" onclick="saveMachinesFromModal()">💾 Apply &amp; Save Blades</button>
            </div>
        </div>
    </div>

    <!-- ADMIN RENDER GROUPS MODAL -->
    <div id="groups-modal" class="modal-overlay">
        <div class="modal-box">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <h3 style="margin:0; color:#fff;">⚙ Admin Render Groups (Houdini / Nuke / Blender)</h3>
                <button class="action-btn" onclick="closeGroupsModal()">✕ Close</button>
            </div>
            <div style="font-size:12px; color:#9ca3af;">Add or remove machines for each DCC group. Assign an entire group to any job with one click.</div>
            <div style="display:flex; gap:8px;">
                <input id="manual-machine-input" class="machine-search" placeholder="Add machine hostname manually (e.g. RENDER-NODE-02)...">
                <select id="manual-group-select" class="input-dark" style="width:120px;">
                    <option value="houdini">Houdini</option>
                    <option value="nuke">Nuke</option>
                    <option value="blender">Blender</option>
                </select>
                <button class="action-btn" style="background:#0ea5e9; color:#fff; border-color:#0ea5e9;" onclick="addManualMachineToGroup()">+ Add System</button>
            </div>
            <div id="groups-grid" class="group-cols"></div>
            <div style="display:flex; justify-content:flex-end; gap:8px;">
                <button class="action-btn" onclick="closeGroupsModal()">Cancel</button>
                <button class="action-btn" style="background:#16a34a; color:#fff; border-color:#16a34a; font-weight:bold;" onclick="saveGroupsModal()">💾 Save Render Groups</button>
            </div>
        </div>
    </div>

    <!-- ADMIN CHANGE LOG MODAL -->
    <div id="changes-modal" class="modal-overlay">
        <div class="modal-box">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <h3 style="margin:0; color:#fff;">📋 Farm Change Log &amp; Admin Audit</h3>
                <button class="action-btn" onclick="closeChangesModal()">✕ Close</button>
            </div>
            <div style="overflow-y:auto; flex:1; background:#141416; border:1px solid #2e3036; border-radius:6px;">
                <table>
                    <thead><tr><th width="20%">Time</th><th width="22%">User / Machine</th><th width="18%">Action</th><th width="40%">Details</th></tr></thead>
                    <tbody id="changes-tbody"></tbody>
                </table>
            </div>
        </div>
    </div>

    <script>
        let allJobs = [];
        let availableMachines = [];
        let renderGroups = { houdini: [], nuke: [], blender: [] };
        let isAdmin = false;
        let currentFilter = 'all';
        let currentDccFilter = 'all';
        let currentUserFilter = 'all';
        let currentKeywordFilter = '';
        let selectedJobId = null;
        let bladeMode = 'all';
        let isEditingProps = false;
        let inspectorSubTab = 'frames';
        let selectedFrames = new Set();
        let lastClickedFrame = null;
        let inspectorCollapsed = false;
        let bladesSectionCollapsed = false;

        // Resizable vertical splitter
        (function initResizer() {
            const resizer = document.getElementById('pane-resizer');
            const jobsPane = document.getElementById('jobs-pane');
            const split = document.getElementById('main-split');
            let dragging = false;

            resizer.addEventListener('mousedown', (e) => {
                dragging = true;
                resizer.classList.add('dragging');
                document.body.style.cursor = 'col-resize';
                e.preventDefault();
            });
            window.addEventListener('mousemove', (e) => {
                if (!dragging) return;
                const rect = split.getBoundingClientRect();
                const pct = ((e.clientX - rect.left) / rect.width) * 100;
                if (pct >= 22 && pct <= 78) jobsPane.style.width = pct.toFixed(1) + '%';
            });
            window.addEventListener('mouseup', () => {
                if (!dragging) return;
                dragging = false;
                resizer.classList.remove('dragging');
                document.body.style.cursor = '';
            });
        })();

        function toggleInspectorPane() {
            inspectorCollapsed = !inspectorCollapsed;
            document.getElementById('inspector').classList.toggle('collapsed', inspectorCollapsed);
            document.getElementById('pane-resizer').style.display = inspectorCollapsed ? 'none' : 'block';
            document.getElementById('jobs-pane').classList.toggle('full-width', inspectorCollapsed);
            document.getElementById('btn-toggle-insp').textContent = inspectorCollapsed ? '◨ Show Inspector' : '◧ Hide Inspector';
        }

        function toggleBladesCollapse() {
            bladesSectionCollapsed = !bladesSectionCollapsed;
            if (selectedJobId) renderInspector(selectedJobId);
        }

        function setFilter(f, btn) {
            currentFilter = f;
            document.querySelectorAll('.tab-btn:not(.dcc-btn)').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            renderTable();
        }

        function setDccFilter(dcc, btn) {
            currentDccFilter = dcc;
            document.querySelectorAll('.dcc-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            renderTable();
        }

        function setInspectorTab(tabName) {
            inspectorSubTab = tabName;
            if (selectedJobId) renderInspector(selectedJobId);
        }

        function setBladeMode(mode) {
            fetch('/api/toggle_blade', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({mode: mode})
            }).then(r => r.json()).then(data => {
                bladeMode = data.mode;
                updateBladeModeUI();
                fetchJobs();
            });
        }

        function updateBladeModeUI() {
            document.getElementById('mode-all').className = 'mode-btn' + (bladeMode === 'all' ? ' active-all' : '');
            document.getElementById('mode-local').className = 'mode-btn' + (bladeMode === 'local_only' ? ' active-local' : '');
            document.getElementById('mode-disabled').className = 'mode-btn' + (bladeMode === 'disabled' ? ' active-disabled' : '');
        }

        function cancelAllRenders() {
            if (!confirm("Cancel and pause ALL active/queued renders across the farm?")) return;
            fetch('/api/cancel_all', { method: 'POST' })
                .then(r => r.json())
                .then(d => {
                    if (d.error) alert(d.error);
                    fetchJobs();
                });
        }

        // ---- Blade Allocation Popup Modal ----
        function openMachinesModal(jobId) {
            const job = allJobs.find(x => x.id === jobId);
            if (!job || !job.can_manage_machines) return;
            document.getElementById('modal-machine-search').value = '';
            document.getElementById('machines-modal-title').textContent = `💻 Select Blades — ${job.title}`;

            const tasks = Object.values(job.tasks || {});
            const assignedIds = tasks.map(t => t.device_id);
            const assignedNames = tasks.map(t => t.device_name.toLowerCase());
            const jobShotLow = (job.shot_key || '').toLowerCase();

            const mergedMap = new Map();
            availableMachines.forEach(m => mergedMap.set(m.raw_name.toLowerCase(), m));
            tasks.forEach(t => {
                const k = (t.device_name || '').toLowerCase();
                if (k && !mergedMap.has(k)) {
                    mergedMap.set(k, { id: t.device_id || k, name: t.device_name, raw_name: t.device_name, is_local: !!t.is_local, connected: true, assigned_shots: [] });
                }
            });

            const grid = document.getElementById('modal-machine-grid');
            grid.innerHTML = Array.from(mergedMap.values()).map(m => {
                const isAssigned = (m.id && assignedIds.includes(m.id)) || assignedNames.includes(m.raw_name.toLowerCase());
                const encoded = encodeURIComponent(JSON.stringify(m));
                const dotClass = m.is_local ? 'local' : (m.connected ? 'online' : 'offline');
                const userShots = (m.assigned_shots || []).map(s => String(s).toLowerCase());
                const isUnassigned = Boolean(jobShotLow && !m.is_admin && !m.is_local && !userShots.includes(jobShotLow));
                const roleTag = isUnassigned ? 'Unassigned' : (m.is_local ? 'Local' : (m.connected ? 'Online' : 'Offline'));
                return `
                    <label class="machine-chip ${isAssigned ? 'checked' : ''} ${isUnassigned ? 'unassigned-shot' : ''}" data-name="${m.raw_name}">
                        <div style="display:flex; align-items:center; overflow:hidden;">
                            <input type="checkbox" class="modal-blade-chk" data-machine="${encoded}" ${isAssigned ? 'checked' : ''} onchange="this.closest('.machine-chip').classList.toggle('checked', this.checked)">
                            <span class="m-name" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-weight:600;">💻 ${m.raw_name}</span>
                        </div>
                        <div style="display:flex; align-items:center; gap:5px; font-size:10px; color:${isUnassigned ? '#fb923c' : '#9ca3af'}; margin-left:6px;">
                            <span class="m-dot ${dotClass}"></span>
                            <span>${roleTag}</span>
                        </div>
                    </label>`;
            }).join('');

            document.getElementById('machines-modal').classList.add('open');
        }

        function closeMachinesModal() {
            document.getElementById('machines-modal').classList.remove('open');
        }

        function filterModalMachines(val) {
            const q = (val || '').toLowerCase();
            document.querySelectorAll('#modal-machine-grid .machine-chip').forEach(card => {
                const name = (card.getAttribute('data-name') || '').toLowerCase();
                card.style.display = name.includes(q) ? 'flex' : 'none';
            });
        }

        function toggleAllModalMachines(state) {
            document.querySelectorAll('.modal-blade-chk').forEach(chk => {
                const card = chk.closest('.machine-chip');
                if (card && card.style.display !== 'none') {
                    chk.checked = state;
                    card.classList.toggle('checked', state);
                }
            });
        }

        function assignGroupInModal(groupKey) {
            const members = new Set((renderGroups[groupKey] || []).map(x => x.toLowerCase()));
            if (members.size === 0) {
                alert(`No systems in ${groupKey.toUpperCase()} group yet.`);
                return;
            }
            document.querySelectorAll('.modal-blade-chk').forEach(chk => {
                const m = JSON.parse(decodeURIComponent(chk.getAttribute('data-machine')));
                const inGrp = members.has((m.raw_name || '').toLowerCase());
                chk.checked = inGrp;
                chk.closest('.machine-chip').classList.toggle('checked', inGrp);
            });
        }

        function saveMachinesFromModal() {
            const job = allJobs.find(x => x.id === selectedJobId);
            if (!job) return;
            const checkedBlades = [];
            document.querySelectorAll('.modal-blade-chk:checked').forEach(chk => {
                checkedBlades.push(JSON.parse(decodeURIComponent(chk.getAttribute('data-machine'))));
            });
            if (checkedBlades.length === 0) {
                alert("Please keep at least one machine assigned to the job.");
                return;
            }
            const prioVal = parseInt(document.getElementById('prop-priority')?.value) || job.priority || 50;
            const chunkVal = Math.max(1, parseInt(document.getElementById('prop-chunk')?.value) || job.frames_per_blade || 1);
            fetch('/api/update_job_settings', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({job_id: job.id, priority: prioVal, frames_per_blade: chunkVal, machines: checkedBlades})
            }).then(() => {
                closeMachinesModal();
                fetchJobs();
            });
        }

        function openChangesModal() {
            fetch('/api/changes').then(r => r.json()).then(d => {
                const rows = d.changes || [];
                const tb = document.getElementById('changes-tbody');
                tb.innerHTML = rows.length
                    ? rows.map(c => `<tr><td style="color:#9ca3af;">${c.time}</td><td style="color:#38bdf8; font-weight:600;">${c.user}</td><td><strong>${c.action}</strong></td><td style="color:#cbd5e1;">${c.details}</td></tr>`).join('')
                    : '<tr><td colspan="4" style="text-align:center; color:#6b7280; padding:20px;">No changes recorded yet.</td></tr>';
                document.getElementById('changes-modal').classList.add('open');
            });
        }

        function closeChangesModal() {
            document.getElementById('changes-modal').classList.remove('open');
        }

        function openGroupsModal() {
            fetchMachines();
            fetch('/api/groups').then(r => r.json()).then(d => {
                renderGroups = d.groups || { houdini: [], nuke: [], blender: [] };
                drawGroupsModal();
                document.getElementById('groups-modal').classList.add('open');
            });
        }

        function closeGroupsModal() {
            document.getElementById('groups-modal').classList.remove('open');
        }

        function drawGroupsModal() {
            const container = document.getElementById('groups-grid');
            const dccs = [
                { key: 'houdini', label: '🟠 Houdini Group' },
                { key: 'nuke',    label: '🟡 Nuke Group' },
                { key: 'blender', label: '🔵 Blender Group' },
            ];
            const hostToUser = {};
            availableMachines.forEach(m => {
                if (m.raw_name && m.username) hostToUser[m.raw_name.toLowerCase()] = m.username;
            });
            const allHosts = new Set(availableMachines.map(m => m.raw_name));
            Object.values(renderGroups).forEach(arr => (arr || []).forEach(h => allHosts.add(h)));
            const sortedHosts = Array.from(allHosts).sort((a, b) => {
                const la = (hostToUser[a.toLowerCase()] || a).toLowerCase();
                const lb = (hostToUser[b.toLowerCase()] || b).toLowerCase();
                return la.localeCompare(lb);
            });

            container.innerHTML = dccs.map(d => {
                const members = new Set((renderGroups[d.key] || []).map(x => x.toLowerCase()));
                const rows = sortedHosts.map(h => {
                    const checked = members.has(h.toLowerCase());
                    const dispName = hostToUser[h.toLowerCase()] || h;
                    return `<label class="machine-chip ${checked ? 'checked' : ''}" style="margin-bottom:4px;" title="${dispName} (${h})">
                        <div style="display:flex; align-items:center; overflow:hidden;">
                            <input type="checkbox" class="grp-chk" data-group="${d.key}" data-host="${h}" ${checked ? 'checked' : ''} onchange="this.closest('.machine-chip').classList.toggle('checked', this.checked)">
                            <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">👤 ${dispName}</span>
                        </div>
                    </label>`;
                }).join('') || '<div style="color:#6b7280; font-size:11px;">No users connected.</div>';

                return `<div class="group-card">
                    <div style="font-weight:bold; color:#fff; border-bottom:1px solid #2e3036; padding-bottom:6px;">${d.label}</div>
                    <div>${rows}</div>
                </div>`;
            }).join('');
        }

        function addManualMachineToGroup() {
            const host = document.getElementById('manual-machine-input').value.trim();
            const grp = document.getElementById('manual-group-select').value;
            if (!host) return;
            if (!renderGroups[grp]) renderGroups[grp] = [];
            if (!renderGroups[grp].includes(host)) renderGroups[grp].push(host);
            document.getElementById('manual-machine-input').value = '';
            drawGroupsModal();
        }

        function saveGroupsModal() {
            const updated = { houdini: [], nuke: [], blender: [] };
            document.querySelectorAll('.grp-chk:checked').forEach(chk => {
                const g = chk.getAttribute('data-group');
                const h = chk.getAttribute('data-host');
                if (updated[g] && !updated[g].includes(h)) updated[g].push(h);
            });
            fetch('/api/groups/update', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ groups: updated })
            }).then(r => r.json()).then(d => {
                if (d.error) return alert(d.error);
                renderGroups = d.groups || updated;
                closeGroupsModal();
            });
        }

        function setChunkPreset(val) {
            isEditingProps = true;
            const el = document.getElementById('prop-chunk');
            if (el) el.value = val;
        }

        function jobAction(jobId, action, ev) {
            if (ev) ev.stopPropagation();
            fetch('/api/job_action', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({job_id: jobId, action: action})
            }).then(() => fetchJobs());
        }

        function frameAction(jobId, framesArray, action, ev) {
            if (ev) ev.stopPropagation();
            if (!framesArray || framesArray.length === 0) {
                alert("Select at least one frame first.");
                return;
            }
            fetch('/api/frame_action', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({job_id: jobId, frames: framesArray, action: action})
            }).then(() => {
                selectedFrames.clear();
                fetchJobs();
            });
        }

        function onFrameCheckboxClick(frameNum, ev) {
            ev.stopPropagation();
            const job = allJobs.find(x => x.id === selectedJobId);
            if (ev.shiftKey && lastClickedFrame !== null && job) {
                const low = Math.min(lastClickedFrame, frameNum);
                const high = Math.max(lastClickedFrame, frameNum);
                for (let f = low; f <= high; f++) selectedFrames.add(f);
            } else {
                if (selectedFrames.has(frameNum)) selectedFrames.delete(frameNum);
                else selectedFrames.add(frameNum);
                lastClickedFrame = frameNum;
            }
            renderInspector(selectedJobId);
        }

        function toggleSelectAllFrames(checked) {
            const job = allJobs.find(x => x.id === selectedJobId);
            if (!job) return;
            if (checked) (job.frame_list || []).forEach(f => selectedFrames.add(f.frame));
            else selectedFrames.clear();
            renderInspector(selectedJobId);
        }

        function saveJobProperties(jobId) {
            const job = allJobs.find(x => x.id === jobId);
            if (!job) return;
            const prioVal = parseInt(document.getElementById('prop-priority').value) || 50;
            const chunkVal = Math.max(1, parseInt(document.getElementById('prop-chunk').value) || 1);
            const existingBlades = Object.values(job.tasks || {}).map(t => ({
                id: t.device_id,
                raw_name: t.device_name,
                is_local: !!t.is_local
            }));
            isEditingProps = false;
            fetch('/api/update_job_settings', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({job_id: jobId, priority: prioVal, frames_per_blade: chunkVal, machines: existingBlades})
            }).then(() => fetchJobs());
        }

        function fetchMachines() {
            fetch('/api/machines').then(r => r.json()).then(data => {
                availableMachines = data.machines || [];
            });
            fetch('/api/groups').then(r => r.json()).then(data => {
                renderGroups = data.groups || { houdini: [], nuke: [], blender: [] };
            });
        }

        function setUserFilter(u) {
            currentUserFilter = (u || 'all').toLowerCase();
            renderTable();
        }

        function setKeywordFilter(kw) {
            currentKeywordFilter = (kw || '').trim().toLowerCase();
            renderTable();
        }

        function populateUserFilterOptions(jobs) {
            const sel = document.getElementById('user-filter-select');
            if (!sel) return;
            const prev = currentUserFilter;
            const users = Array.from(new Set(
                (jobs || []).map(j => (j.user || '').trim()).filter(Boolean)
            )).sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));

            sel.innerHTML = '<option value="all">All Users</option>' +
                users.map(u => `<option value="${u.toLowerCase()}">${u}</option>`).join('');

            if (prev !== 'all' && users.some(u => u.toLowerCase() === prev)) {
                sel.value = prev;
            } else {
                sel.value = 'all';
                currentUserFilter = 'all';
            }
        }

        function fetchJobs() {
            fetch('/api/jobs').then(r => r.json()).then(data => {
                document.getElementById('node-badge').innerText = `User: ${data.local_user || data.local_machine}`;
                bladeMode = data.blade_mode || 'all';
                isAdmin = !!data.is_admin;
                document.getElementById('btn-groups').style.display = isAdmin ? 'inline-block' : 'none';
                document.getElementById('btn-changes').style.display = isAdmin ? 'inline-block' : 'none';
                document.getElementById('btn-cancel-all').style.display = isAdmin ? 'inline-block' : 'none';
                updateBladeModeUI();
                allJobs = data.jobs || [];
                populateUserFilterOptions(allJobs);
                renderTable();
                if (selectedJobId && !isEditingProps) renderInspector(selectedJobId);
            });
        }

        function renderTable() {
            const tbody = document.getElementById('jobs-tbody');
            const filtered = allJobs.filter(j => {
                const dcc = (j.dcc || 'houdini').toLowerCase();
                if (currentDccFilter !== 'all' && dcc !== currentDccFilter) return false;
                if (currentUserFilter !== 'all' && (j.user || '').trim().toLowerCase() !== currentUserFilter) return false;
                if (currentKeywordFilter) {
                    const bladeText = Object.values(j.tasks || {}).map(t => t.device_name || '').join(' ');
                    const hay = `${j.title || ''} ${j.rop_path || ''} ${j.shot_key || ''} ${j.user || ''} ${j.status || ''} ${dcc} ${j.id || ''} ${j.hip_rel_path || ''} ${bladeText}`.toLowerCase();
                    if (!hay.includes(currentKeywordFilter)) return false;
                }
                if (currentFilter === 'active') return ['rendering', 'waiting_sync', 'queued', 'paused'].includes(j.status);
                if (currentFilter === 'done') return j.status === 'done';
                if (currentFilter === 'failed') return j.status === 'failed';
                return true;
            });

            if (filtered.length === 0) {
                tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; color:#6b7280; padding:30px;">No render jobs match this filter.</td></tr>';
                return;
            }

            tbody.innerHTML = filtered.map(j => {
                const dcc = (j.dcc || 'houdini').toLowerCase();
                const tasks = Object.values(j.tasks || {});
                const bladeNames = tasks.map(t => t.device_name).join(', ');
                const fillClass = j.status === 'done' ? 'done' : (j.status === 'failed' ? 'failed' : '');
                const rowDoneClass = j.status === 'done' ? 'job-done' : '';
                const pauseLabel = j.status === 'paused' ? '▶ Resume' : '⏸ Pause';
                const pauseAct = j.status === 'paused' ? 'resume' : 'pause';
                const prio = j.priority !== undefined ? j.priority : 50;
                const doneCount = j.completed_frames_count || 0;
                const totalCount = j.total_frames_count || (j.end_frame - j.start_frame + 1);

                return `
                <tr class="job-row ${rowDoneClass} ${selectedJobId === j.id ? 'selected' : ''}" onclick="selectJob('${j.id}')">
                    <td>
                        <span class="dcc-tag dcc-${dcc}">${dcc}</span><strong>${j.title}</strong>
                        <div style="font-size:11px; color:#888;">${j.rop_path} | Chunk: ${j.frames_per_blade || 1}f | ${j.submitted_at}</div>
                    </td>
                    <td><span class="prio-badge">★ ${prio}</span></td>
                    <td style="color:#38bdf8; font-weight:600;">${j.user}</td>
                    <td>${j.start_frame} - ${j.end_frame} <div style="color:#888; font-size:11px;">(${doneCount}/${totalCount})</div></td>
                    <td>${bladeNames}</td>
                    <td><span class="badge st-${j.status}">${j.status.replace('_', ' ')}</span></td>
                    <td>
                        <div style="display:flex; justify-content:space-between; font-size:11px; margin-bottom:4px;">
                            <span style="${j.status === 'done' ? 'color:#4ade80; font-weight:bold;' : ''}">${j.progress || 0}%</span>
                        </div>
                        <div class="pbar-bg"><div class="pbar-fill ${fillClass}" style="width:${j.progress || 0}%;"></div></div>
                    </td>
                    <td>
                        <button class="action-btn" onclick="jobAction('${j.id}', '${pauseAct}', event)">${pauseLabel}</button>
                        <button class="action-btn" onclick="jobAction('${j.id}', 'retry', event)">↻ Retry</button>
                        <button class="action-btn danger" onclick="jobAction('${j.id}', 'delete', event)">✕</button>
                    </td>
                </tr>`;
            }).join('');
        }

        function selectJob(id) {
            if (selectedJobId !== id) { selectedFrames.clear(); lastClickedFrame = null; }
            selectedJobId = id;
            isEditingProps = false;
            if (inspectorCollapsed) toggleInspectorPane();
            renderTable();
            renderInspector(id);
        }

        function renderInspector(id) {
            const job = allJobs.find(x => x.id === id);
            const pane = document.getElementById('inspector');
            if (!job) {
                pane.innerHTML = '<div style="color:#6b7280; text-align:center; margin-top:60px;">Job no longer exists.</div>';
                return;
            }

            const prevFramesBox = document.getElementById('frames-scroll-box');
            const prevLogsBox = document.getElementById('logs-scroll-box');
            const savedScrollTop = prevFramesBox ? prevFramesBox.scrollTop : (prevLogsBox ? prevLogsBox.scrollTop : 0);

            const tasks = Object.values(job.tasks || {});
            const totalFrames = job.total_frames_count || (job.end_frame - job.start_frame + 1);
            const doneFramesCount = job.completed_frames_count || 0;
            const prio = job.priority !== undefined ? job.priority : 50;
            const chunkSz = job.frames_per_blade || 1;
            const canManage = !!job.can_manage_machines;

            let bladesHtml = tasks.map(t => {
                const isBladeDone = t.status === 'done';
                return `
                <div class="blade-card" style="${isBladeDone ? 'border-color:#22c55e66;' : ''}">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
                        <strong>💻 ${t.device_name} (Chunk: ${chunkSz}f • Pool ${job.start_frame}-${job.end_frame})</strong>
                        <span class="badge st-${t.status}">${t.status.replace('_', ' ')}</span>
                    </div>
                    <div style="font-size:11px; color:#9ca3af; margin-bottom:4px;">
                        Asset Sync: <strong>${t.sync_pct !== undefined ? t.sync_pct : 100}%</strong> |
                        Frames Rendered: <strong style="color:#4ade80;">${t.completed_frames || 0} / ${totalFrames}</strong>
                        ${t.current_frame ? ` | Active Frame: <strong style="color:#38bdf8;">${t.current_frame}</strong>` : ''}
                        ${t.finished_at ? ` | Finished: <strong>${t.finished_at}</strong>` : ''}
                    </div>
                    <div class="pbar-bg"><div class="pbar-fill ${isBladeDone ? 'done' : ''}" style="width:${t.progress || 0}%;"></div></div>
                </div>`;
            }).join('');

            let combinedLogs = [];
            tasks.forEach(t => (t.logs || []).forEach(l => combinedLogs.push(l)));

            const frameList = job.frame_list || [];
            const renderingNowCount = frameList.filter(f => f.status === 'Rendering').length;
            const queuedCount = frameList.filter(f => f.status === 'Queued').length;
            const pausedCount = frameList.filter(f => f.status === 'Paused').length;
            const skippedCount = frameList.filter(f => f.status === 'Skipped').length;
            const allFramesChecked = frameList.length > 0 && frameList.every(f => selectedFrames.has(f.frame));

            let framesTableRows = frameList.map(f => {
                const stLower = f.status.toLowerCase();
                const isSelected = selectedFrames.has(f.frame);
                return `
                <tr class="frow-${stLower}" onclick="onFrameCheckboxClick(${f.frame}, event)" style="cursor:pointer;">
                    <td><input type="checkbox" ${isSelected ? 'checked' : ''} onclick="onFrameCheckboxClick(${f.frame}, event)"></td>
                    <td>${f.task_id}</td>
                    <td><strong>${f.frame}</strong></td>
                    <td>${f.status}</td>
                    <td>
                        <div class="fbar-wrap">
                            <div class="fbar-fill ${stLower}" style="width:${f.progress}%;"></div>
                            <div class="fbar-text">${f.progress} %</div>
                        </div>
                    </td>
                    <td>${f.worker}</td>
                    <td style="font-family:Consolas, monospace; font-size:11px;">${f.datetime}</td>
                    <td style="font-family:Consolas, monospace; font-size:11px;">${f.duration}</td>
                    <td onclick="event.stopPropagation();" style="white-space:nowrap;">
                        <button class="f-btn pause" title="Pause this frame" onclick="frameAction('${job.id}', [${f.frame}], 'pause', event)">⏸</button>
                        <button class="f-btn skip" title="Skip this frame" onclick="frameAction('${job.id}', [${f.frame}], 'skip', event)">⏭</button>
                        <button class="f-btn retry" title="Retry / Re-render this frame" onclick="frameAction('${job.id}', [${f.frame}], 'retry', event)">↻</button>
                    </td>
                </tr>`;
            }).join('');

            const depsList = (job.dependencies || []).map(d => typeof d === 'object' ? `${d.rel} (${d.file_count} files)` : d);
            const deps = depsList.length ? depsList.join(', ') : 'None (Self-contained)';
            const selectedFramesArr = JSON.stringify(Array.from(selectedFrames));

            const bottomViewHtml = inspectorSubTab === 'frames' ? `
                <div class="frames-box" id="frames-scroll-box">
                    <table class="frame-table">
                        <thead>
                            <tr>
                                <th width="28"><input type="checkbox" ${allFramesChecked ? 'checked' : ''} onchange="toggleSelectAllFrames(this.checked)" title="Select All Frames"></th>
                                <th width="50">Task</th>
                                <th width="60">Frame</th>
                                <th width="82">Status</th>
                                <th width="95">Progress</th>
                                <th>Worker</th>
                                <th>Date & Time</th>
                                <th width="70">Time</th>
                                <th width="95">Frame Actions</th>
                            </tr>
                        </thead>
                        <tbody>${framesTableRows}</tbody>
                    </table>
                </div>
            ` : `<div class="log-box" id="logs-scroll-box">${combinedLogs.join('\n') || 'Waiting for blade output...'}</div>`;

            pane.innerHTML = `
                <h3 style="margin-top:0; margin-bottom:4px; color:#fff;"><span class="dcc-tag dcc-${job.dcc || 'houdini'}">${job.dcc || 'houdini'}</span>${job.title}</h3>
                <div style="font-size:11px; color:#9ca3af; margin-bottom:10px; font-family:monospace;">
                    Shot: <strong style="color:#38bdf8;">${job.shot_key || '-'}</strong> | Submitted: <strong>${job.submitted_at}</strong> | Output: ${job.output_rel_dir}<br>
                    Synced Asset Dependencies: <span style="color:#fbbf24;">${deps}</span>
                </div>

                <div class="props-card">
                    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap; font-size:12px;">
                            <div>
                                <span>Priority:</span>
                                <input type="number" id="prop-priority" class="input-dark" min="1" max="100" value="${prio}" oninput="isEditingProps=true">
                            </div>
                            <div style="display:flex; align-items:center; gap:4px;">
                                <span>Chunk (Frames/Blade):</span>
                                <input type="number" id="prop-chunk" class="input-dark" min="1" max="500" value="${chunkSz}" oninput="isEditingProps=true">
                                <button class="f-btn" onclick="setChunkPreset(1)">1</button>
                                <button class="f-btn" onclick="setChunkPreset(5)">5</button>
                                <button class="f-btn" onclick="setChunkPreset(10)">10</button>
                                <button class="f-btn" onclick="setChunkPreset(15)">15</button>
                                <button class="f-btn" onclick="setChunkPreset(20)">20</button>
                            </div>
                        </div>
                        <div style="display:flex; gap:6px; align-items:center;">
                            ${canManage ? `<button class="action-btn" style="background:#26272c; border-color:#0ea5e9; color:#38bdf8; font-weight:bold;" onclick="openMachinesModal('${job.id}')">💻 Select Blades (${tasks.length})</button>` : ''}
                            <button class="action-btn" style="background:#0ea5e9; color:#fff; border-color:#0ea5e9; font-weight:bold;" onclick="saveJobProperties('${job.id}')">💾 Save</button>
                        </div>
                    </div>
                </div>

                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; cursor:pointer; user-select:none;" onclick="toggleBladesCollapse()">
                    <span style="font-size:12px; font-weight:bold; color:#ccc; text-transform:uppercase;">
                        ${bladesSectionCollapsed ? '▶' : '▼'} Active Render Blades (<span style="color:#4ade80;">${doneFramesCount} Done</span>, <span style="color:#38bdf8;">${renderingNowCount} Rendering</span>, ${queuedCount} Queued${pausedCount ? `, <span style="color:#facc15;">${pausedCount} Paused</span>` : ''}${skippedCount ? `, <span style="color:#c084fc;">${skippedCount} Skipped</span>` : ''})
                    </span>
                </div>
                <div style="display:${bladesSectionCollapsed ? 'none' : 'block'};">${bladesHtml}</div>

                <div class="subtab-bar">
                    <div style="display:flex; gap:6px;">
                        <button class="subtab-btn ${inspectorSubTab === 'frames' ? 'active' : ''}" onclick="setInspectorTab('frames')">
                            📋 Render Frames / Tasks (${doneFramesCount}/${totalFrames})
                        </button>
                        <button class="subtab-btn ${inspectorSubTab === 'logs' ? 'active' : ''}" onclick="setInspectorTab('logs')">
                            🖹 Live Render & Sync Logs (${combinedLogs.length})
                        </button>
                    </div>
                    ${inspectorSubTab === 'frames' ? `
                    <div class="frame-batch-bar">
                        <span style="font-size:11px; color:#9ca3af;">Selected (${selectedFrames.size}):</span>
                        <button class="f-btn pause" onclick="frameAction('${job.id}', ${selectedFramesArr}, 'pause', event)">⏸ Pause</button>
                        <button class="f-btn skip" onclick="frameAction('${job.id}', ${selectedFramesArr}, 'skip', event)">⏭ Skip</button>
                        <button class="f-btn retry" onclick="frameAction('${job.id}', ${selectedFramesArr}, 'retry', event)">↻ Retry / Resume</button>
                    </div>` : ''}
                </div>
                ${bottomViewHtml}
            `;

            const newScrollBox = document.getElementById('frames-scroll-box') || document.getElementById('logs-scroll-box');
            if (newScrollBox) newScrollBox.scrollTop = savedScrollTop;
        }

        fetchMachines();
        setInterval(fetchMachines, 8000);
        setInterval(fetchJobs, 2500);
        fetchJobs();
    </script>
</body>
</html>
"""


class RenderHTTPHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-type", "application/json")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(HTML_UI.encode("utf-8"))
            return

        if self.path == "/api/jobs":
            my_id, my_name = get_local_machine_info()
            local_user = get_local_configured_username()
            local_is_admin = is_local_user_admin()
            jdir = get_jobs_dir()
            jobs = []
            for f in os.listdir(jdir):
                if f.startswith("job_") and f.endswith(".json"):
                    merged = load_merged_job(os.path.join(jdir, f))
                    if merged and is_job_visible_to_local_user(merged, local_is_admin, local_user, my_id, my_name):
                        jobs.append(merged)
            jobs.sort(key=lambda x: (-int(x.get("priority", 50)), -x.get("created_ts", 0)))
            mode = get_blade_mode()
            self._send_json({
                "local_machine": my_name,
                "local_user": local_user,
                "local_id": my_id,
                "is_admin": local_is_admin,
                "blade_mode": mode,
                "blade_enabled": (mode != "disabled"),
                "jobs": jobs,
            })
            return

        if self.path == "/api/groups":
            self._send_json({
                "ok": True,
                "is_admin": is_local_user_admin(),
                "groups": load_render_groups(),
            })
            return

        if self.path == "/api/changes":
            self._send_json({
                "ok": True,
                "changes": load_json_safe(get_changes_file(), []),
            })
            return

        if self.path == "/api/machines":
            from concurrent.futures import ThreadPoolExecutor
            my_id, my_name = get_local_machine_info()
            my_user = get_local_configured_username()
            seen = {my_name.lower()}
            seen_users = {my_user.lower()}

            def _fetch_sm():
                return sync_manager_request("/api/state", timeout=1.5) or {}

            def _fetch_relay():
                try:
                    relay_base = RELAY_URL
                    try:
                        import studio_config
                        relay_base = studio_config.get_relay_url(base_dir=BASE_DIR) or RELAY_URL
                    except Exception:
                        pass
                    qs = urllib.parse.urlencode({"studio_id": STUDIO_ID, "project": PROJECT_NAME, "role": "all"})
                    with urllib.request.urlopen(f"{relay_base.rstrip('/')}/relay/admins?{qs}", timeout=2.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except Exception:
                    return {}

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_sm = pool.submit(_fetch_sm)
                fut_rl = pool.submit(_fetch_relay)
                sm_state = fut_sm.result()
                rdata = fut_rl.result()

            tracker_users = sm_state.get("tracker_users", [])
            if not tracker_users:
                manifest = load_local_manifest() or {}
                for uname, uinfo in (manifest.get("users") or {}).items():
                    if isinstance(uinfo, dict):
                        tracker_users.append({
                            "username": uname,
                            "is_admin": bool(uinfo.get("is_admin", False)),
                            "assigned_shots": uinfo.get("assigned_shots", []),
                        })
            user_shots_map = {
                u["username"].lower(): {
                    "assigned_shots": u.get("assigned_shots", []),
                    "is_admin": bool(u.get("is_admin", False)),
                }
                for u in tracker_users if isinstance(u, dict) and u.get("username")
            }

            my_meta = user_shots_map.get(my_user.lower(), {})
            devices = [{
                "id": my_id or "LOCAL",
                "name": f"{my_name} (Local Workstation)",
                "raw_name": my_name,
                "username": my_user,
                "is_local": True,
                "is_admin": bool(my_meta.get("is_admin", is_local_user_admin())),
                "assigned_shots": my_meta.get("assigned_shots", []),
                "connected": True,
            }]

            for c in sm_state.get("clients", []):
                host = (c.get("hostname") or "").strip()
                uname = (c.get("username") or "artist").strip()
                if host and host.lower() not in seen:
                    seen.add(host.lower())
                    seen_users.add(uname.lower())
                    umeta = user_shots_map.get(uname.lower(), {})
                    devices.append({
                        "id": f"{uname.lower()}@{host}",
                        "name": f"{host} (@{uname})",
                        "raw_name": host,
                        "username": uname,
                        "is_local": False,
                        "is_admin": bool(c.get("is_admin", umeta.get("is_admin", False))),
                        "assigned_shots": c.get("assigned_shots") or umeta.get("assigned_shots", []),
                        "connected": True,
                    })

            for a in sm_state.get("admins", []):
                host = (a.get("hostname") or "").strip()
                uname = (a.get("admin_user") or "admin").strip()
                if host and host.lower() not in seen:
                    seen.add(host.lower())
                    seen_users.add(uname.lower())
                    devices.append({
                        "id": f"{uname.lower()}@{host}",
                        "name": f"{host} (@{uname})",
                        "raw_name": host,
                        "username": uname,
                        "is_local": False,
                        "is_admin": True,
                        "assigned_shots": [],
                        "connected": bool(a.get("online", True)),
                    })

            for a in (rdata.get("admins", []) if isinstance(rdata, dict) else []):
                host = (a.get("hostname") or "").strip()
                uname = (a.get("admin_user") or "node").strip()
                if host and host.lower() not in seen:
                    seen.add(host.lower())
                    seen_users.add(uname.lower())
                    devices.append({
                        "id": a.get("admin_key") or host,
                        "name": f"{host} (@{uname})",
                        "raw_name": host,
                        "username": uname,
                        "is_local": False,
                        "is_admin": True,
                        "assigned_shots": [],
                        "connected": True,
                    })

            for u in tracker_users:
                uname = (u.get("username") or "").strip()
                if uname and uname.lower() not in seen_users:
                    seen_users.add(uname.lower())
                    devices.append({
                        "id": f"{uname.lower()}@pending",
                        "name": f"@{uname} (Shot Tracking - Offline)",
                        "raw_name": f"@{uname}",
                        "username": uname,
                        "is_local": False,
                        "is_admin": bool(u.get("is_admin", False)),
                        "assigned_shots": u.get("assigned_shots", []),
                        "connected": False,
                    })

            groups = load_render_groups()
            for grp_hosts in groups.values():
                for host in grp_hosts:
                    if host and host.lower() not in seen:
                        seen.add(host.lower())
                        devices.append({
                            "id": host,
                            "name": f"{host} (Group Member)",
                            "raw_name": host,
                            "username": "",
                            "is_local": False,
                            "is_admin": False,
                            "assigned_shots": [],
                            "connected": False,
                        })

            self._send_json({"machines": devices})
            return

        self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(length)) if length > 0 else {}

        if self.path == "/api/toggle_blade":
            mode = data.get("mode")
            if not mode:
                mode = "all" if data.get("enabled", True) else "disabled"
            set_blade_mode(mode)
            log_farm_change("Blade Mode", f"Set local blade mode to '{mode}'")
            if mode == "disabled":
                for p_info in list(ACTIVE_PROCESSES.values()):
                    proc = p_info.get("proc") if isinstance(p_info, dict) else p_info
                    if proc and hasattr(proc, "kill"):
                        try:
                            proc.kill()
                        except Exception:
                            pass
            self._send_json({"mode": mode, "enabled": (mode != "disabled")})
            return

        if self.path == "/api/groups/update":
            if not is_local_user_admin():
                self._send_json({"error": "Admin privileges required to edit Render Groups."}, 403)
                return
            saved = save_render_groups(data.get("groups") or {})
            log_farm_change("Render Groups Updated", f"Houdini: {len(saved['houdini'])}, Nuke: {len(saved['nuke'])}, Blender: {len(saved['blender'])}")
            self._send_json({"ok": True, "groups": saved})
            return

        if self.path == "/api/cancel_all":
            if not is_local_user_admin():
                self._send_json({"error": "Admin privileges required to cancel all renders."}, 403)
                return
            for p_info in list(ACTIVE_PROCESSES.values()):
                proc = p_info.get("proc") if isinstance(p_info, dict) else p_info
                if proc and hasattr(proc, "kill"):
                    try:
                        proc.kill()
                    except Exception:
                        pass
            jdir = get_jobs_dir()
            canceled = 0
            now_ts = time.time()
            for fname in os.listdir(jdir):
                if fname.startswith("job_") and fname.endswith(".json"):
                    jfile = os.path.join(jdir, fname)
                    job = load_json_safe(jfile, None)
                    if isinstance(job, dict) and job.get("status") not in ("done", "paused"):
                        job["status"] = "paused"
                        job["action_ts"] = now_ts
                        save_json_atomic(jfile, job)
                        canceled += 1
            log_farm_change("Cancel All Renders", f"Paused/stopped {canceled} active job(s) across the farm.")
            self._send_json({"ok": True, "canceled_jobs": canceled})
            return

        if self.path == "/api/frame_action":
            job_id = data.get("job_id")
            frames = [int(x) for x in data.get("frames", [])]
            action = data.get("action")

            jdir = get_jobs_dir()
            jfile = os.path.join(jdir, f"{job_id}.json")
            fdir = get_job_frames_dir(job_id)
            retried_marker_dir = os.path.join(fdir, "_retried")
            os.makedirs(retried_marker_dir, exist_ok=True)

            out_rel_dir = ""
            job_data = load_json_safe(jfile, None)
            if isinstance(job_data, dict):
                out_rel_dir = job_data.get("output_rel_dir", "")

            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            for fnum in frames:
                done_f = os.path.join(fdir, f"{fnum}.done")
                claim_f = os.path.join(fdir, f"{fnum}.claim")
                pause_f = os.path.join(fdir, f"{fnum}.pause")
                skip_f = os.path.join(fdir, f"{fnum}.skip")

                for k, p_info in list(ACTIVE_PROCESSES.items()):
                    if k.startswith(job_id) and isinstance(p_info, dict) and p_info.get("current_frame") == fnum:
                        proc = p_info.get("proc")
                        if proc and hasattr(proc, "kill"):
                            try:
                                proc.kill()
                            except Exception:
                                pass

                if action == "pause":
                    for p in (claim_f, skip_f):
                        if os.path.exists(p):
                            try: os.remove(p)
                            except Exception: pass
                    with open(pause_f, "w", encoding="utf-8") as pf:
                        json.dump({"datetime": now_str}, pf)

                elif action == "skip":
                    for p in (claim_f, pause_f):
                        if os.path.exists(p):
                            try: os.remove(p)
                            except Exception: pass
                    with open(skip_f, "w", encoding="utf-8") as sf:
                        json.dump({"datetime": now_str}, sf)

                elif action == "retry":
                    for p in (done_f, claim_f, pause_f, skip_f):
                        if os.path.exists(p):
                            try: os.remove(p)
                            except Exception: pass
                    with open(os.path.join(retried_marker_dir, str(fnum)), "w", encoding="utf-8") as rf:
                        rf.write(now_str)
                    remove_rendered_frame_files_on_disk(out_rel_dir, fnum)

            if action == "retry" and isinstance(job_data, dict):
                if job_data.get("status") in ("done", "paused", "failed"):
                    job_data["status"] = "queued"
                    save_json_atomic(jfile, job_data)
                for t_key, t in job_data.get("tasks", {}).items():
                    s_file = get_task_state_filepath(job_id, t_key)
                    if os.path.exists(s_file):
                        try:
                            with open(s_file, "r", encoding="utf-8") as sf:
                                s_data = json.load(sf)
                            s_data["status"] = "queued" if t.get("is_local") else "waiting_sync"
                            s_data["updated_ts"] = time.time()
                            save_json_atomic(s_file, s_data)
                        except Exception:
                            pass

            log_farm_change(f"Frame {action}", f"{job_id}: {len(frames)} frame(s)")
            self._send_json({"status": "ok", "count": len(frames)})
            return

        if self.path == "/api/submit_job":
            my_id, my_name = get_local_machine_info()
            job_id = "job_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
            dcc = (data.get("dcc") or "houdini").lower()

            start_f = int(data["start_frame"])
            end_f = int(data["end_frame"])
            priority = int(data.get("priority", 50))
            frames_per_blade = max(1, int(data.get("frames_per_blade", default_chunk_for_dcc(dcc))))
            machines = data.get("machines", [])
            if not machines:
                machines = [{"id": my_id or "LOCAL", "raw_name": my_name, "is_local": True}]

            tasks = {}
            has_remote = False
            for m in machines:
                is_local = m.get("is_local", False) or (m.get("raw_name", "").lower() == my_name.lower())
                if not is_local:
                    has_remote = True

                safe_name = re.sub(r"[^a-zA-Z0-9]", "_", m["raw_name"]).lower()
                task_key = f"blade_{safe_name}"

                tasks[task_key] = {
                    "device_id": m["id"],
                    "device_name": m["raw_name"],
                    "is_local": is_local,
                    "start_frame": start_f,
                    "end_frame": end_f,
                    "completed_frames": 0,
                    "current_frame": None,
                    "progress": 0.0,
                    "sync_pct": 100.0 if is_local else 0.0,
                    "status": "queued" if is_local else "waiting_sync",
                    "logs": [f"Assigned to dynamic frame pool ({start_f}-{end_f}, chunk {frames_per_blade}f)"],
                }

            deps = filter_redundant_parent_deps(data.get("dependencies", []))
            out_rel_dir = data.get("output_rel_dir", "")
            hip_rel_path = data["hip_rel_path"]

            get_job_frames_dir(job_id)

            job_doc = {
                "id": job_id,
                "dcc": dcc,
                "title": data.get("title", f"{dcc.capitalize()} Render"),
                "priority": priority,
                "frames_per_blade": frames_per_blade,
                "user": data.get("user", get_local_configured_username()),
                "submitter_id": my_id,
                "submitter_name": my_name,
                "hip_rel_path": hip_rel_path,
                "rop_path": data["rop_path"],
                "output_rel_dir": out_rel_dir,
                "dependencies": deps,
                "start_frame": start_f,
                "end_frame": end_f,
                "hython_path": data.get("hython_path", ""),
                "nuke_path": data.get("nuke_path", ""),
                "blender_path": data.get("blender_path", ""),
                "status": "queued",
                "progress": 0.0,
                "submitted_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "created_ts": time.time(),
                "action_ts": 0,
                "tasks": tasks,
            }

            jfile = os.path.join(get_jobs_dir(), f"{job_id}.json")
            save_json_atomic(jfile, job_doc)
            log_farm_change("Job Submitted", f"[{dcc.upper()}] {job_doc['title']} ({start_f}-{end_f}, {frames_per_blade}f/blade)")

            if has_remote:
                push_groups = {}
                hip_sk = extract_shot_key(hip_rel_path)
                push_groups.setdefault(hip_sk, set())
                for d in deps:
                    rp = d["rel"] if isinstance(d, dict) else str(d)
                    sk = extract_shot_key(rp) or hip_sk
                    sf = extract_subfolder(rp)
                    push_groups.setdefault(sk, set())
                    if sf:
                        push_groups[sk].add(sf)
                for sk, sfs in push_groups.items():
                    trigger_jarvis_sync("push", shot_key=sk, subfolders=sorted(sfs) or None, blocking=False, min_interval=0.0, render_bypass=True)

            self._send_json({"status": "submitted", "job_id": job_id})
            return

        if self.path == "/api/update_job_settings":
            job_id = data.get("job_id")
            new_priority = int(data.get("priority", 50))
            new_chunk = max(1, int(data.get("frames_per_blade", 1)))
            new_machines = data.get("machines", [])

            jfile = os.path.join(get_jobs_dir(), f"{job_id}.json")
            if os.path.exists(jfile):
                job = load_json_safe(jfile, {})
                job["priority"] = new_priority
                job["frames_per_blade"] = new_chunk
                start_f = int(job["start_frame"])
                end_f = int(job["end_frame"])
                old_tasks = job.get("tasks", {})

                if can_manage_job_machines(job) and new_machines:
                    updated_tasks = {}
                    for m in new_machines:
                        safe_name = re.sub(r"[^a-zA-Z0-9]", "_", m["raw_name"]).lower()
                        task_key = f"blade_{safe_name}"
                        is_local = (m["raw_name"].lower() == job.get("submitter_name", "").lower())

                        matched_old = old_tasks.get(task_key)
                        if not matched_old and m.get("id"):
                            matched_old = next((ot for ot in old_tasks.values() if ot.get("device_id") == m["id"]), None)

                        if matched_old:
                            updated_tasks[task_key] = matched_old
                        else:
                            updated_tasks[task_key] = {
                                "device_id": m["id"],
                                "device_name": m["raw_name"],
                                "is_local": is_local,
                                "start_frame": start_f,
                                "end_frame": end_f,
                                "completed_frames": 0,
                                "current_frame": None,
                                "progress": 0.0,
                                "sync_pct": 100.0 if is_local else 0.0,
                                "status": "queued" if is_local else "waiting_sync",
                                "logs": [f"Added to dynamic frame pool ({start_f}-{end_f}, chunk {new_chunk}f)"],
                            }

                    for old_key in old_tasks:
                        if old_key not in updated_tasks:
                            proc_key = f"{job_id}_{old_key}"
                            p_info = ACTIVE_PROCESSES.get(proc_key)
                            proc = p_info.get("proc") if isinstance(p_info, dict) else p_info
                            if proc and hasattr(proc, "kill"):
                                try:
                                    proc.kill()
                                except Exception:
                                    pass

                    job["tasks"] = updated_tasks

                save_json_atomic(jfile, job)
                log_farm_change("Job Updated", f"{job_id}: Priority={new_priority}, Chunk={new_chunk}f/blade, Blades={len(job.get('tasks', {}))}")

            self._send_json({"status": "updated"})
            return

        if self.path == "/api/job_action":
            job_id = data.get("job_id")
            action = data.get("action")
            jdir = get_jobs_dir()
            jfile = os.path.join(jdir, f"{job_id}.json")

            if action == "delete":
                for k, p_info in list(ACTIVE_PROCESSES.items()):
                    if k.startswith(job_id):
                        proc = p_info.get("proc") if isinstance(p_info, dict) else p_info
                        if proc and hasattr(proc, "kill"):
                            try:
                                proc.kill()
                            except Exception:
                                pass
                shutil.rmtree(get_job_frames_dir(job_id), ignore_errors=True)
                for fname in os.listdir(jdir):
                    if job_id in fname:
                        try:
                            os.remove(os.path.join(jdir, fname))
                        except Exception:
                            pass
                log_farm_change("Job Deleted", f"Deleted {job_id}")
                self._send_json({"status": "deleted"})
                return

            if os.path.exists(jfile):
                job = load_json_safe(jfile, {})
                job["action_ts"] = time.time()

                if action == "pause":
                    job["status"] = "paused"
                    for k, p_info in list(ACTIVE_PROCESSES.items()):
                        if k.startswith(job_id):
                            proc = p_info.get("proc") if isinstance(p_info, dict) else p_info
                            if proc and hasattr(proc, "kill"):
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                elif action in ["resume", "retry"]:
                    job["status"] = "queued"
                    if action == "retry":
                        shutil.rmtree(get_job_frames_dir(job_id), ignore_errors=True)
                        get_job_frames_dir(job_id)
                    for t_key, t in job.get("tasks", {}).items():
                        s_file = get_task_state_filepath(job_id, t_key)
                        if action == "retry" and os.path.exists(s_file):
                            try:
                                os.remove(s_file)
                            except Exception:
                                pass
                        elif action == "resume" and os.path.exists(s_file):
                            try:
                                s_data = load_json_safe(s_file, {})
                                if s_data.get("status") != "done":
                                    s_data["status"] = "queued" if t.get("is_local") else "waiting_sync"
                                    s_data["updated_ts"] = time.time()
                                    save_json_atomic(s_file, s_data)
                            except Exception:
                                pass

                save_json_atomic(jfile, job)
                log_farm_change(f"Job {action.capitalize()}", f"{job_id}")

            self._send_json({"status": "ok"})
            return

        self._send_json({"error": "Not found"}, 404)


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    threading.Thread(target=farm_heartbeat_loop, daemon=True).start()
    worker = RenderWorkerDaemon()
    worker.start()
    with ThreadedTCPServer(("", PORT), RenderHTTPHandler) as httpd:
        print(f"Serving Jarvis Tractor Render Manager (Multi-DCC + Cloud Relay) [Studio: {STUDIO_ID}] at http://localhost:{PORT}")
        httpd.serve_forever()