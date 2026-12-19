import os
import sys
import glob
import shutil
import zipfile
import subprocess

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BUILD_DIR = os.path.join(BASE_DIR, "_installer_build")
DIST_DIR = os.path.join(BASE_DIR, "dist")
PAYLOAD_ZIP = os.path.join(BUILD_DIR, "pipe_payload.zip")
LAUNCHER_EXE_NAME = "JarvisPipe"
UNINSTALL_EXE_NAME = "Uninstall"
SETUP_EXE_NAME = "JarvisPipe_Setup"

EXCLUDE_DIRS = {
    "__pycache__", ".git", ".vscode", "dist", "build", "_installer_build", "_internal"
}
EXCLUDE_FILES = {
    "build_installer.py",
    "build_installer.bat",
    "key_generator.py",
    ".keygen_config.json",
    ".license_state.json",
    "projects_data.json",
    "launcher_settings.json",
    "studio_config.json",
    "blade_config.json",
    "pipe.zip",
    "pipe_payload.zip",
    "license_manager.py",
    "license_manager.c",
    "main.py",
}
EXCLUDE_EXTS = {".pyc", ".pyo", ".spec", ".c", ".pyd"}

# Standard library modules used by shot_tracker.py, sync_manager.py, etc.
# so JarvisPipe.exe can execute them via --run-tool without system Python.
TOOL_HIDDEN_IMPORTS = [
    "PySide6.QtMultimedia",
    "studio_config",
    "runpy",
    "http.server",
    "socketserver",
    "xml.etree.ElementTree",
    "urllib.request",
    "urllib.parse",
    "urllib.error",
    "concurrent.futures",
    "mimetypes",
    "fnmatch",
    "hashlib",
    "secrets",
    "base64",
    "hmac",
    "uuid",
    "queue",
]


def ensure_pyinstaller():
    try:
        import PyInstaller  # noqa: F401
        print("[1/5] PyInstaller found.")
    except ImportError:
        print("[1/5] Installing PyInstaller...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])


def ensure_cloudflared():
    target_dir = os.path.join(BASE_DIR, "cloudflared")
    target_exe = os.path.join(target_dir, "cloudflared.exe")
    if os.path.isfile(target_exe):
        print(f"[1b/5] Bundled cloudflared.exe found: {target_exe}")
        return target_exe

    os.makedirs(target_dir, exist_ok=True)
    candidates = [
        os.path.join(BASE_DIR, "cloudflared.exe"),
        shutil.which("cloudflared") or "",
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
    ]
    for src in candidates:
        if src and os.path.isfile(src):
            shutil.copy2(src, target_exe)
            print(f"[1b/5] Copied cloudflared.exe into bundle from: {src}")
            return target_exe

    print("[1b/5] Downloading cloudflared-windows-amd64.exe for installer bundle...")
    import urllib.request
    url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    urllib.request.urlretrieve(url, target_exe)
    if not os.path.isfile(target_exe):
        raise RuntimeError("Failed to download cloudflared.exe for installer bundle.")
    print(f"[1b/5] Downloaded cloudflared.exe ({os.path.getsize(target_exe) / (1024 * 1024):.1f} MB).")
    return target_exe


def compile_launcher_exe():
    print(f"[2/5] Compiling {LAUNCHER_EXE_NAME}.exe (--onedir + _internal, zero _MEI temp extraction)...")
    os.makedirs(BUILD_DIR, exist_ok=True)

    main_script = os.path.join(BASE_DIR, "main.py")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--contents-directory", "_internal",
        "--windowed",
        "--name", LAUNCHER_EXE_NAME,
        "--distpath", BUILD_DIR,
        "--workpath", os.path.join(BUILD_DIR, "work_launcher"),
        "--specpath", BUILD_DIR,
        "--paths", BASE_DIR,
        "--exclude-module", "PyQt6",
        "--exclude-module", "PyQt5",
        "--exclude-module", "PySide2",
    ]

    for mod in TOOL_HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", mod])

    ico_files = glob.glob(os.path.join(BASE_DIR, "icon", "*.ico"))
    if ico_files:
        cmd.extend(["--icon", ico_files[0]])

    cmd.append(main_script)
    subprocess.check_call(cmd)

    built_dir = os.path.join(BUILD_DIR, LAUNCHER_EXE_NAME)
    built_exe = os.path.join(built_dir, f"{LAUNCHER_EXE_NAME}.exe")
    if not os.path.isfile(built_exe):
        raise RuntimeError(f"Failed to build {LAUNCHER_EXE_NAME}.exe")
    size_mb = sum(
        os.path.getsize(os.path.join(r, fn))
        for r, _, fs in os.walk(built_dir)
        for fn in fs
    ) / (1024 * 1024)
    print(f"      Built {LAUNCHER_EXE_NAME}.exe + _internal ({size_mb:.1f} MB).")
    return built_dir


def compile_uninstaller_exe():
    print(f"[2b/6] Compiling {UNINSTALL_EXE_NAME}.exe (Standalone Windows Uninstaller)...")
    os.makedirs(BUILD_DIR, exist_ok=True)
    uninst_script = os.path.join(BASE_DIR, "uninstall_wizard.py")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--uac-admin",
        "--name", UNINSTALL_EXE_NAME,
        "--distpath", BUILD_DIR,
        "--workpath", os.path.join(BUILD_DIR, "work_uninstall"),
        "--specpath", BUILD_DIR,
        "--paths", BASE_DIR,
        "--exclude-module", "PyQt6",
        "--exclude-module", "PyQt5",
        "--exclude-module", "PySide6",
        "--exclude-module", "PySide2",
    ]
    ico_files = glob.glob(os.path.join(BASE_DIR, "icon", "*.ico"))
    if ico_files:
        cmd.extend(["--icon", ico_files[0]])
    cmd.append(uninst_script)
    subprocess.check_call(cmd)
    built = os.path.join(BUILD_DIR, f"{UNINSTALL_EXE_NAME}.exe")
    if not os.path.isfile(built):
        raise RuntimeError(f"Failed to build {UNINSTALL_EXE_NAME}.exe")
    print(f"      Built {UNINSTALL_EXE_NAME}.exe ({os.path.getsize(built) / (1024 * 1024):.1f} MB).")
    return built


def pack_pipe_payload(launcher_dir_path, uninstall_exe_path=None):
    print("[3/6] Packing 'pipe/' folder + JarvisPipe.exe + Uninstall.exe into payload archive...")
    if os.path.exists(PAYLOAD_ZIP):
        os.remove(PAYLOAD_ZIP)

    file_count = 0
    with zipfile.ZipFile(PAYLOAD_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        if uninstall_exe_path and os.path.isfile(uninstall_exe_path):
            zf.write(uninstall_exe_path, f"{UNINSTALL_EXE_NAME}.exe")
            file_count += 1
        # Add compiled launcher exe + _internal runtime folder
        for root, _, files in os.walk(launcher_dir_path):
            for fn in files:
                full_path = os.path.join(root, fn)
                rel_path = os.path.relpath(full_path, launcher_dir_path).replace("\\", "/")
                zf.write(full_path, rel_path)
                file_count += 1

        for root, dirs, files in os.walk(BASE_DIR):
            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
            for fn in files:
                low = fn.lower()
                if low in EXCLUDE_FILES or os.path.splitext(low)[1] in EXCLUDE_EXTS:
                    continue
                if low in (f"{SETUP_EXE_NAME.lower()}.exe", f"{LAUNCHER_EXE_NAME.lower()}.exe"):
                    continue
                full_path = os.path.join(root, fn)
                rel_path = os.path.relpath(full_path, BASE_DIR).replace("\\", "/")
                zf.write(full_path, rel_path)
                file_count += 1

    size_mb = os.path.getsize(PAYLOAD_ZIP) / (1024 * 1024)
    print(f"      Packed {file_count} files ({size_mb:.1f} MB) — main.py & license_manager.py excluded.")


def compile_setup_exe():
    print(f"[4/5] Compiling standalone {SETUP_EXE_NAME}.exe ...")
    os.makedirs(DIST_DIR, exist_ok=True)

    setup_script = os.path.join(BASE_DIR, "setup_wizard.py")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--uac-admin",
        "--name", SETUP_EXE_NAME,
        "--distpath", DIST_DIR,
        "--workpath", os.path.join(BUILD_DIR, "work_setup"),
        "--specpath", BUILD_DIR,
        "--paths", BASE_DIR,
        "--exclude-module", "PyQt6",
        "--exclude-module", "PyQt5",
        "--exclude-module", "PySide6",
        "--exclude-module", "PySide2",
        "--add-data", f"{PAYLOAD_ZIP};.",
    ]

    ico_files = glob.glob(os.path.join(BASE_DIR, "icon", "*.ico"))
    if ico_files:
        cmd.extend(["--icon", ico_files[0]])
        cmd.extend(["--add-data", f"{ico_files[0]};icon"])

    banner_png = os.path.join(BASE_DIR, "icon", "installer_banner.png")
    if os.path.isfile(banner_png):
        cmd.extend(["--add-data", f"{banner_png};icon"])

    cmd.append(setup_script)
    subprocess.check_call(cmd)


def cleanup():
    print("[5/5] Cleaning temporary build files...")
    if os.path.isdir(BUILD_DIR):
        shutil.rmtree(BUILD_DIR, ignore_errors=True)

    out_exe = os.path.join(DIST_DIR, f"{SETUP_EXE_NAME}.exe")
    if os.path.isfile(out_exe):
        size_mb = os.path.getsize(out_exe) / (1024 * 1024)
        print("\n===================================================")
        print(f" BUILD SUCCESSFUL ({size_mb:.1f} MB)")
        print(f" Output: {out_exe}")
        print("===================================================")
    else:
        print("\n[ERROR] Build finished but .exe was not found.")


if __name__ == "__main__":
    ensure_pyinstaller()
    ensure_cloudflared()
    launcher_exe = compile_launcher_exe()
    uninst_exe = compile_uninstaller_exe()
    pack_pipe_payload(launcher_exe, uninst_exe)
    compile_setup_exe()
    cleanup()