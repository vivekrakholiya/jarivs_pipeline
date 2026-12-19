import os
import sys
import json
import time
import uuid
import hmac
import base64
import socket
import hashlib
import secrets
import datetime
import urllib.request
import urllib.error

# Paste the encoded values generated in Step 2 (no plain-text URLs or secrets)
_K = b"JvPipe#9xK2mQ"
_U = "IgIkGQNfDBYLKEAEIT5YNwYfAk9cVihdAH4nFzMbHxYMSlcKeQsoKRQnDEJdUl45O1EnPj4OPlAeSBMOEzxEJCk9JCI/BB9bdDk8aCgrZ0AhWgoAUBQOIXdUIiE9aQ1BERsJSAltCgMVMR42F0pGQR0o"
_S = "ARkkDRFBAAFMcwFYZA=="

CHECK_INTERVAL_SECONDS = 24 * 60 * 60  # Daily online check

BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
STATE_FILE = os.path.join(BASE_DIR, ".license_state.json")


def _dec(blob):
    raw = base64.b64decode(blob.encode("ascii"))
    return bytes(b ^ _K[i % len(_K)] for i, b in enumerate(raw)).decode("utf-8")


def _get_endpoint():
    return _dec(_U).strip()


def _get_signing_secret():
    return _dec(_S).strip()


def _hmac_hex(message):
    return hmac.new(
        _get_signing_secret().encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def get_machine_id():
    """Returns a stable hardware fingerprint for seat/user-limit enforcement."""
    raw = ""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as k:
                raw, _ = winreg.QueryValueEx(k, "MachineGuid")
        except Exception:
            pass
    if not raw:
        raw = f"{uuid.getnode()}-{socket.gethostname()}"
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:24]


def get_current_username():
    return (os.environ.get("VFX_USER") or os.environ.get("USERNAME") or os.environ.get("USER") or "artist").strip()


def _sign_state(state):
    msg = "|".join([
        str(state.get("key", "")),
        str(state.get("machine_id", "")),
        str(state.get("expires_at", "")),
        "1" if state.get("is_trial") else "0",
        str(int(state.get("last_checked", 0))),
    ])
    return _hmac_hex(msg)


def _verify_state(state):
    if not isinstance(state, dict):
        return False
    if state.get("machine_id") != get_machine_id():
        return False
    stored_sig = str(state.get("state_sig", ""))
    if not stored_sig:
        return False
    return hmac.compare_digest(stored_sig, _sign_state(state))


def load_license_state(state_path=None):
    p = state_path or STATE_FILE
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def save_license_state(state, state_path=None):
    p = state_path or STATE_FILE
    os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
    clean = dict(state)
    clean["machine_id"] = get_machine_id()
    clean["last_checked"] = int(clean.get("last_checked", time.time()))
    clean["state_sig"] = _sign_state(clean)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=4)


def validate_key_online(key, state_path=None):
    """Validates key against the license server and verifies its HMAC-SHA256 signature."""
    clean_key = (key or "").strip().upper()
    if not clean_key:
        return False, "Please enter a license key.", None

    try:
        url = _get_endpoint()
    except Exception:
        return False, "License configuration is corrupted.", None

    machine_id = get_machine_id()
    nonce = secrets.token_hex(12)
    payload = {
        "action": "validate",
        "key": clean_key,
        "machine_id": machine_id,
        "username": get_current_username(),
        "hostname": socket.gethostname(),
        "nonce": nonce,
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "text/plain; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as e:
        return False, f"Cannot reach license server (check internet connection): {e.reason}", None
    except Exception as e:
        return False, f"License verification error: {e}", None

    if not parsed.get("ok"):
        return False, parsed.get("error") or "License key is invalid or expired.", parsed

    lic = parsed.get("license", {})
    expires_at = str(lic.get("expires_at", ""))
    is_trial = bool(lic.get("is_trial", False))
    max_users = int(lic.get("max_users", 1))
    server_sig = str(parsed.get("signature", ""))

    # Reject spoofed / pirated server responses
    expected_payload = f"{clean_key}|{machine_id}|{expires_at}|{1 if is_trial else 0}|{max_users}|{nonce}"
    if not server_sig or not hmac.compare_digest(server_sig, _hmac_hex(expected_payload)):
        return False, "Server signature verification failed.", None

    state = {
        "key": clean_key,
        "machine_id": machine_id,
        "last_checked": int(time.time()),
        "server_time": parsed.get("server_time", ""),
        "expires_at": expires_at,
        "is_trial": is_trial,
        "label": lic.get("label", ""),
        "max_users": max_users,
        "used_users": int(lic.get("used_users", 1)),
    }
    state["state_sig"] = _sign_state(state)

    if state_path is not False:
        save_license_state(state, state_path=state_path)
    return True, "License active.", state


def check_license(force_online=False, state_path=None):
    """
    Validates local signed license state (tamper-evident) and re-checks online
    every 24 hours or whenever force_online=True.
    """
    state = load_license_state(state_path)
    key = (state.get("key") or "").strip()
    if not key:
        return False, "No license key activated on this machine.", None

    # If user edited .license_state.json or copied it from another PC, signature fails
    if not _verify_state(state):
        return validate_key_online(key, state_path=state_path)

    now = time.time()
    last_checked = float(state.get("last_checked", 0))
    exp_str = state.get("expires_at", "")

    if last_checked > now + 300:
        force_online = True

    if exp_str:
        try:
            exp_dt = datetime.datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            if datetime.datetime.now(datetime.timezone.utc) > exp_dt:
                return False, f"License expired on {exp_str[:10]}. Please enter a renewed key.", state
        except Exception:
            force_online = True

    if force_online or (now - last_checked) >= CHECK_INTERVAL_SECONDS:
        return validate_key_online(key, state_path=state_path)

    return True, "License valid.", state


def prompt_license_dialog(error_msg="", parent=None, state_path=None):
    import tkinter as tk

    owns_root = parent is None
    win = tk.Tk() if owns_root else tk.Toplevel(parent)
    win.title("Jarvis Pipe — License Activation")
    win.geometry("460x260")
    win.resizable(False, False)
    win.configure(bg="#14161c")
    if not owns_root:
        win.transient(parent)
        win.grab_set()

    result = {"ok": False}

    tk.Label(win, text="🔐 Jarvis Pipe License Required", bg="#14161c", fg="#38bdf8", font=("Segoe UI", 12, "bold")).pack(pady=(16, 4))
    err_lbl = tk.Label(win, text=error_msg or "Enter your License or Trial Key to continue.", bg="#14161c", fg="#fca5a5" if error_msg else "#94a3b8", font=("Segoe UI", 9), wraplength=410, justify="center")
    err_lbl.pack(pady=(0, 12), padx=16)

    key_var = tk.StringVar(value=load_license_state(state_path).get("key", ""))
    entry = tk.Entry(win, textvariable=key_var, bg="#0c0e14", fg="#ffffff", insertbackground="#38bdf8", relief="flat", font=("Consolas", 11, "bold"), justify="center", highlightbackground="#334155", highlightcolor="#0ea5e9", highlightthickness=1)
    entry.pack(fill="x", padx=32, ipady=7)
    entry.focus_set()

    btn_row = tk.Frame(win, bg="#14161c")
    btn_row.pack(pady=18)

    def on_activate(event=None):
        btn_ok.config(state="disabled", text="Verifying...")
        win.update_idletasks()
        ok, msg, _ = validate_key_online(key_var.get().strip(), state_path=state_path)
        if ok:
            result["ok"] = True
            win.destroy()
        else:
            err_lbl.config(text=msg, fg="#f87171")
            btn_ok.config(state="normal", text="Activate Key")

    btn_ok = tk.Button(btn_row, text="Activate Key", command=on_activate, bg="#0284c7", fg="#fff", relief="flat", font=("Segoe UI", 10, "bold"), padx=18, pady=6, cursor="hand2")
    btn_ok.pack(side="left", padx=6)
    tk.Button(btn_row, text="Exit", command=win.destroy, bg="#2d3548", fg="#e2e8f0", relief="flat", font=("Segoe UI", 10), padx=16, pady=6, cursor="hand2").pack(side="left", padx=6)
    entry.bind("<Return>", on_activate)

    if owns_root:
        win.mainloop()
    else:
        parent.wait_window(win)
    return result["ok"]


def require_license(force_online=False, show_ui=True, exit_on_fail=True):
    ok, msg, state = check_license(force_online=force_online)
    if ok:
        return True, state
    if show_ui:
        if prompt_license_dialog(error_msg=msg):
            return True, load_license_state()
    if exit_on_fail:
        sys.exit(1)
    return False, None