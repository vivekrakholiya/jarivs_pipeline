import hashlib
import json
import math
import os
import re
import sys

_BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)

COLOR_CONFIG_FILE = os.path.join(_BASE_DIR, "pipe_review_color_config.json")
BUILTIN_LUTS_DIR = os.path.join(_BASE_DIR, "_color_luts")

try:
    import PyOpenColorIO as OCIO  # type: ignore
    HAS_PYOCIO = True
except Exception:
    OCIO = None
    HAS_PYOCIO = False


BUILTIN_PRESETS = [
    ("aces_srgb", "ACEScg → sRGB (ACES Filmic)"),
    ("aces_rec709", "ACEScg → Rec.709 (ACES Filmic)"),
    ("linear_srgb", "Linear → sRGB"),
    ("srgb_rec709", "sRGB → Rec.709"),
]


def get_env_ocio_path():
    p = (os.environ.get("OCIO") or "").strip().strip('"')
    return p if (p and os.path.isfile(p)) else ""


def default_color_config():
    env_ocio = get_env_ocio_path()
    if env_ocio:
        parsed = parse_ocio_config(env_ocio)
        displays = parsed.get("displays") or {}
        first_disp = next(iter(displays.keys()), "")
        first_view = (displays.get(first_disp) or [{}])[0].get("name", "") if first_disp else ""
        return {
            "enabled": True,
            "mode": "ocio",
            "preset": "aces_srgb",
            "lut_path": "",
            "ocio_source": "env",
            "ocio_path": env_ocio,
            "ocio_input": parsed.get("default_input") or "ACEScg",
            "ocio_display": first_disp,
            "ocio_view": first_view,
            "hdr_only": True,
        }
    return {
        "enabled": False,
        "mode": "preset",
        "preset": "aces_srgb",
        "lut_path": "",
        "ocio_source": "env",
        "ocio_path": "",
        "ocio_input": "ACEScg",
        "ocio_display": "",
        "ocio_view": "",
        "hdr_only": True,
    }


def load_color_config():
    """Loads global PipeReview color/LUT/OCIO config (shared across ALL projects)."""
    if os.path.isfile(COLOR_CONFIG_FILE):
        try:
            with open(COLOR_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                base = default_color_config()
                base.update(data)
                if base.get("ocio_source") == "env":
                    env_p = get_env_ocio_path()
                    if env_p:
                        base["ocio_path"] = env_p
                return base
        except Exception:
            pass
    return default_color_config()


def save_color_config(cfg):
    """Persists global PipeReview color/LUT/OCIO config across all projects."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(COLOR_CONFIG_FILE)), exist_ok=True)
        with open(COLOR_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass
    return cfg


def parse_ocio_config(ocio_path):
    """
    Parses an .ocio config file (using PyOpenColorIO if installed, or pure-Python YAML parser).
    Returns:
      {
        "ok": bool, "path": str, "displays": {disp: [{"name": view, "colorspace": cs}, ...]},
        "colorspaces": [name, ...], "lut_files": [abs_path, ...], "default_input": str,
        "cs_luts": {cs_name_low: abs_lut_path}
      }
    """
    out = {
        "ok": False,
        "path": ocio_path or "",
        "displays": {},
        "colorspaces": [],
        "lut_files": [],
        "default_input": "ACEScg",
        "cs_luts": {},
    }
    if not ocio_path or not os.path.isfile(ocio_path):
        return out

    cfg_dir = os.path.dirname(os.path.abspath(ocio_path))
    search_dirs = [cfg_dir, os.path.join(cfg_dir, "luts")]

    if HAS_PYOCIO:
        try:
            cfg = OCIO.Config.CreateFromFile(ocio_path)
            for disp in cfg.getDisplays():
                vlist = []
                for view in cfg.getViews(disp):
                    cs = ""
                    try:
                        cs = cfg.getDisplayViewColorSpaceName(disp, view)
                    except Exception:
                        try:
                            cs = cfg.getDisplayColorSpaceName(disp, view)
                        except Exception:
                            cs = ""
                    vlist.append({"name": str(view), "colorspace": str(cs)})
                out["displays"][str(disp)] = vlist
            out["colorspaces"] = [str(c.getName()) for c in cfg.getColorSpaces()]
            out["ok"] = True
        except Exception:
            pass

    # Pure-Python .ocio parser (also collects search_path & LUT files for FFmpeg/3D LUT fallback)
    try:
        with open(ocio_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        lines = []

    section = ""
    cur_display = ""
    cur_cs = ""
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0 and stripped.endswith(":"):
            section = stripped[:-1].strip().lower()
            cur_display = ""
            cur_cs = ""
            continue
        if indent == 0 and stripped.lower().startswith("search_path:"):
            sp = stripped.split(":", 1)[1].strip().strip("\"'")
            for part in re.split(r"[:;]", sp):
                part = part.strip()
                if part:
                    cand = part if os.path.isabs(part) else os.path.join(cfg_dir, part)
                    if os.path.isdir(cand) and cand not in search_dirs:
                        search_dirs.append(cand)
            continue

        if section == "displays":
            if indent <= 2 and stripped.endswith(":") and not stripped.startswith("-"):
                cur_display = stripped[:-1].strip().strip("\"'")
                out["displays"].setdefault(cur_display, [])
            elif cur_display and stripped.startswith("- !<View>"):
                m_n = re.search(r"name:\s*([^,}]+)", stripped)
                m_c = re.search(r"colorspace:\s*([^,}]+)", stripped)
                if m_n:
                    vname = m_n.group(1).strip().strip("\"'")
                    vcs = m_c.group(1).strip().strip("\"'") if m_c else ""
                    if not any(v["name"] == vname for v in out["displays"][cur_display]):
                        out["displays"][cur_display].append({"name": vname, "colorspace": vcs})
        elif section == "colorspaces":
            if stripped.startswith("- !<ColorSpace>"):
                cur_cs = ""
            elif stripped.lower().startswith("name:"):
                cs_name = stripped.split(":", 1)[1].strip().strip("\"'")
                cur_cs = cs_name
                if cs_name and cs_name not in out["colorspaces"]:
                    out["colorspaces"].append(cs_name)
            elif cur_cs and "src:" in stripped:
                m_src = re.search(r"src:\s*([^,}]+)", stripped)
                if m_src:
                    lut_rel = m_src.group(1).strip().strip("\"'")
                    if lut_rel.lower().endswith((".cube", ".3dl", ".csp", ".m3d")):
                        for sd in search_dirs:
                            cand = os.path.join(sd, lut_rel)
                            if os.path.isfile(cand):
                                out["cs_luts"][cur_cs.lower()] = cand
                                break

    # Scan search_dirs for .cube / .3dl / .csp LUTs bundled with the OCIO config
    seen_luts = set()
    for sd in search_dirs:
        if not os.path.isdir(sd):
            continue
        try:
            for fn in sorted(os.listdir(sd)):
                if fn.lower().endswith((".cube", ".3dl", ".csp", ".m3d")):
                    full = os.path.join(sd, fn)
                    if full not in seen_luts:
                        seen_luts.add(full)
                        out["lut_files"].append(full)
        except Exception:
            pass

    if out["displays"] or out["colorspaces"] or out["lut_files"]:
        out["ok"] = True
    for pref in ("ACEScg", "ACES - ACEScg", "Linear", "scene_linear", "sRGB"):
        match = next((c for c in out["colorspaces"] if c.lower() == pref.lower()), None)
        if match:
            out["default_input"] = match
            break
    return out


# =============================================================================
# BUILT-IN ACES FILMIC / LINEAR 3D .CUBE LUT GENERATOR (ZERO EXTERNAL DEPS)
# =============================================================================
def _aces_filmic_channel(x):
    # Narkowicz / Academy ACES RRT+ODT analytical fit
    a, b, c, d, e = 2.51, 0.03, 2.43, 0.59, 0.14
    v = (x * (a * x + b)) / max(1e-6, (x * (c * x + d) + e))
    return max(0.0, min(1.0, v))


def _lin_to_srgb(v):
    v = max(0.0, min(1.0, v))
    return 12.92 * v if v <= 0.0031308 else (1.055 * (v ** (1.0 / 2.4)) - 0.055)


def _lin_to_rec709(v):
    v = max(0.0, min(1.0, v))
    return 4.5 * v if v < 0.018 else (1.099 * (v ** 0.45) - 0.099)


def _srgb_to_lin(v):
    v = max(0.0, min(1.0, v))
    return v / 12.92 if v <= 0.04045 else (((v + 0.055) / 1.055) ** 2.4)


def _acescg_to_srgb_rgb(r, g, b, target="srgb"):
    # ACEScg (AP1) -> Linear sRGB (Rec.709) matrix
    lr = max(0.0, 1.70505099 * r - 0.62179212 * g - 0.08325887 * b)
    lg = max(0.0, -0.13025642 * r + 1.14080474 * g - 0.01054832 * b)
    lb = max(0.0, -0.02400336 * r - 0.12896898 * g + 1.15297233 * b)
    tr, tg, tb = _aces_filmic_channel(lr), _aces_filmic_channel(lg), _aces_filmic_channel(lb)
    if target == "rec709":
        return _lin_to_rec709(tr), _lin_to_rec709(tg), _lin_to_rec709(tb)
    return _lin_to_srgb(tr), _lin_to_srgb(tg), _lin_to_srgb(tb)


def ensure_builtin_lut(preset_id):
    """Generates and caches a 17x17x17 .cube 3D LUT for built-in ACES / Linear presets."""
    os.makedirs(BUILTIN_LUTS_DIR, exist_ok=True)
    out_path = os.path.join(BUILTIN_LUTS_DIR, f"jarvis_{preset_id}_17.cube")
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 1000:
        return out_path
    size = 17
    lines = [
        f'TITLE "Jarvis {preset_id}"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    inv = 1.0 / (size - 1)
    for bi in range(size):
        b = bi * inv
        for gi in range(size):
            g = gi * inv
            for ri in range(size):
                r = ri * inv
                if preset_id == "aces_srgb":
                    or_, og, ob = _acescg_to_srgb_rgb(r, g, b, "srgb")
                elif preset_id == "aces_rec709":
                    or_, og, ob = _acescg_to_srgb_rgb(r, g, b, "rec709")
                elif preset_id == "linear_srgb":
                    or_, og, ob = _lin_to_srgb(r), _lin_to_srgb(g), _lin_to_srgb(b)
                elif preset_id == "srgb_rec709":
                    or_, og, ob = _lin_to_rec709(_srgb_to_lin(r)), _lin_to_rec709(_srgb_to_lin(g)), _lin_to_rec709(_srgb_to_lin(b))
                else:
                    or_, og, ob = r, g, b
                lines.append(f"{or_:.6f} {og:.6f} {ob:.6f}")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return out_path


def resolve_active_lut(cfg):
    """
    Resolves the active 3D LUT file path and display badge for the current ColorConfig.
    Returns (lut_path: str, badge_label: str, cache_key: str).
    """
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return "", "", "off"

    mode = (cfg.get("mode") or "preset").strip().lower()
    if mode == "lut":
        lp = (cfg.get("lut_path") or "").strip()
        if lp and os.path.isfile(lp):
            st = os.stat(lp)
            ck = hashlib.sha1(f"lut|{lp}|{st.st_mtime_ns}".encode("utf-8")).hexdigest()[:12]
            return lp, f"LUT: {os.path.basename(lp)}", ck
        return "", "", "off"

    if mode == "ocio":
        op = (cfg.get("ocio_path") or "").strip()
        if cfg.get("ocio_source") == "env":
            op = get_env_ocio_path() or op
        disp = (cfg.get("ocio_display") or "").strip()
        view = (cfg.get("ocio_view") or "").strip()
        inp = (cfg.get("ocio_input") or "ACEScg").strip()
        badge = f"OCIO: {view or disp or os.path.basename(op)}"
        if "raw" in (view or "").lower():
            return "", f"OCIO: {view} (Raw)", "off"

        # Check if the selected OCIO View/Colorspace maps to a .cube/.3dl LUT inside the OCIO config
        parsed = parse_ocio_config(op) if (op and os.path.isfile(op)) else {}
        view_cs = ""
        for v in (parsed.get("displays") or {}).get(disp, []):
            if v.get("name") == view:
                view_cs = (v.get("colorspace") or "").strip()
                break
        lut_match = (parsed.get("cs_luts") or {}).get(view_cs.lower())
        if lut_match and os.path.isfile(lut_match):
            ck = hashlib.sha1(f"ocio|{op}|{disp}|{view}|{lut_match}".encode("utf-8")).hexdigest()[:12]
            return lut_match, badge, ck

        # Otherwise use matching built-in ACES Filmic transform for the selected Display/View
        vlow = f"{disp} {view} {inp}".lower()
        preset = "aces_rec709" if "709" in vlow else ("linear_srgb" if "un-tone" in vlow or "linear" in view.lower() else "aces_srgb")
        lp = ensure_builtin_lut(preset)
        ck = hashlib.sha1(f"ocio_b|{op}|{disp}|{view}|{preset}".encode("utf-8")).hexdigest()[:12]
        return lp, badge, ck

    # Built-in preset mode
    preset = (cfg.get("preset") or "aces_srgb").strip()
    lp = ensure_builtin_lut(preset)
    lbl = next((label for pid, label in BUILTIN_PRESETS if pid == preset), preset)
    return lp, f"Color: {lbl}", f"preset_{preset}"


class CubeLUT3D:
    """Fast pure-Python .cube 3D LUT loader & 8-bit RGB image transformer."""

    def __init__(self, lut_path):
        self.lut_path = lut_path
        self.size = 0
        self.table = bytearray()
        self.valid = False
        self._load(lut_path)

    def _load(self, path):
        if not path or not os.path.isfile(path) or not path.lower().endswith(".cube"):
            return
        size = 0
        triples = []
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    up = s.upper()
                    if up.startswith("LUT_3D_SIZE"):
                        parts = s.split()
                        if len(parts) >= 2:
                            size = int(parts[1])
                        continue
                    if up[0].isalpha():
                        continue
                    parts = s.split()
                    if len(parts) >= 3:
                        r = max(0, min(255, int(round(float(parts[0]) * 255.0))))
                        g = max(0, min(255, int(round(float(parts[1]) * 255.0))))
                        b = max(0, min(255, int(round(float(parts[2]) * 255.0))))
                        triples.append((b, g, r))  # BGRA order for Qt Format_RGB32/ARGB32
            if size >= 2 and len(triples) == size * size * size:
                self.size = size
                tbl = bytearray(len(triples) * 3)
                idx = 0
                for b, g, r in triples:
                    tbl[idx] = b
                    tbl[idx + 1] = g
                    tbl[idx + 2] = r
                    idx += 3
                self.table = tbl
                self.valid = True
        except Exception:
            self.valid = False

    def apply_to_bgra_bytes(self, buf: bytearray):
        """Applies 3D LUT in-place on BGRA bytearray (Qt Format_RGB32/Format_ARGB32)."""
        if not self.valid or self.size < 2:
            return
        sz = self.size
        sz2 = sz * sz
        tbl = self.table
        # Precompute 0..255 -> 0..(sz-1) lookup table for O(1) index per pixel
        scale = [int((v * (sz - 1) + 127) // 255) for v in range(256)]
        scale_g = [scale[v] * sz for v in range(256)]
        scale_b = [scale[v] * sz2 for v in range(256)]
        n = len(buf)
        for i in range(0, n, 4):
            off = (scale[buf[i + 2]] + scale_g[buf[i + 1]] + scale_b[buf[i]]) * 3
            buf[i] = tbl[off]
            buf[i + 1] = tbl[off + 1]
            buf[i + 2] = tbl[off + 2]

    def build_gpu_atlas_rgba(self):
        """
        Packs the 3D LUT (size x size x size) into a 2D RGBA8888 texture atlas of width=(size*size), height=size
        for universal hardware-accelerated GLSL trilinear interpolation (works on all OpenGL / ANGLE GPUs).
        Layout: slice b is at x = b * size + r, y = g.
        Returns (width, height, bytes) or (0, 0, b"").
        """
        if not self.valid or self.size < 2:
            return 0, 0, b""
        sz = self.size
        w = sz * sz
        h = sz
        tbl = self.table  # stored as BGR in r-fastest, g-middle, b-slowest order
        out = bytearray(w * h * 4)
        for bi in range(sz):
            b_off = bi * sz * sz
            x_base = bi * sz
            for gi in range(sz):
                g_off = b_off + gi * sz
                row_off = gi * w
                for ri in range(sz):
                    src = (g_off + ri) * 3
                    dst = (row_off + x_base + ri) * 4
                    out[dst] = tbl[src + 2]      # R
                    out[dst + 1] = tbl[src + 1]  # G
                    out[dst + 2] = tbl[src]      # B
                    out[dst + 3] = 255           # A
        return w, h, bytes(out)
