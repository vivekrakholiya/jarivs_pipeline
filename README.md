# Jarvis VFX Pipeline

**Jarvis VFX Pipeline** is an end-to-end, studio-ready VFX production pipeline and launcher for **Houdini**, **Nuke**, and **Blender**. It unifies project management, shot tracking, GPU dailies review, multi-DCC render farm management, cache cleanup, and team sync in a single desktop application.

---

## Features

- **Unified DCC Launcher (`main.py`)**
  - Manage Projects, Sequences, Shots, and Artist sessions with automatic environment injection (`$HIP`, `$VFX_USER`, `$HOUDINI_PACKAGE_DIR`, `NUKE_PATH`, Blender startup scripts).
  - Supports **Standalone Mode**, **Local Studio Mode (LAN / Shared Folder — no internet or Google Drive required)**, and **Cloud Studio Mode (Google Drive + optional Cloudflare Relay)**.
- **Houdini Integration (`houdini_tools/`)**
  - **`jarviskarma`** LOP tool (Houdini 20.5 / 21 / 22+): Pre-configured Karma Render Settings + `usdrender_rop` with locked pipeline output paths, Deep Camera Map (`DCM`) path, dynamic multi-user artist switching on scene open, and **Auto-Versioning (No Overwrite)** for both local and farm renders.
  - Shot Browser, Version Up, Save As, Sync Frame Range, Camera Export, Asset Import, Flipbook (BT.709 color-tagged MP4), and Render Farm Submitter.
- **Nuke Integration (`nuke_tools/`)**
  - **Jarvis Pipe Loader**: Unified browser for Houdini Renders (with Deep Blue highlight for Deep EXRs), Blender Renders, Nuke Renders, Plates, Flipbooks, HDRIs, References, and Textures — automatically colored Jarvis Orange on import with relative project paths.
  - Version Up, Save As, Sync Frame Range, and Render Farm Submitter.
- **Blender Integration (`blender_tools/`)**
  - **Jarvis Render Farm Submitter**: Auto-versioned output folders (`<shot>/blender/render/<user>/<element>/v###/`), preserves active Blender render settings & formats, and saves a backup `.blend` inside each render version folder.
  - Shot Browser, Version Up, Save As, Sync Frame Range, and Asset Import/Export (Alembic, USD, FBX, Camera).
- **Jarvis PipeReview (`pipe_review_qt.py`)**
  - Hardware-accelerated OpenGL GPU playback with real-time **OCIO / 3D LUT**, Exposure, Contrast, Alpha (`A`) preview, pro frame-ruler playbar, frame annotations, and review notes.
- **Jarvis Tractor — Multi-DCC Render Manager (`render_manager.py`)**
  - Distributed frame-pool rendering across LAN/remote blades for **Houdini (Karma / Mantra / Redshift)**, **Nuke**, and **Blender**, with live logs, priority, chunking, pause/skip/retry, and blade controls.
- **Shot Tracker (`shot_tracker.py`)**
  - Track sequences, shots, frame ranges, artist assignments, statuses, and due dates (synced across LAN or Google Drive).
- **Cache Manager (`cache_manager.py`)**
  - Visual doughnut storage breakdown by Department, Sequence, and Shot with User/Department/Keyword filters and safe batch cleanup across Houdini, Nuke, Maya, Blender, and custom folders.
- **Sync Manager (`sync_manager.py`)**
  - Peer-to-peer project and render asset synchronization over LAN or Cloudflare Tunnel.

---

## Requirements

- **OS:** Windows 10 / 11 (64-bit)
- **Supported DCCs** *(optional — use whichever apps you have installed)*:
  - SideFX Houdini 20.5 / 21 / 22+
  - Foundry Nuke 14 / 15+
  - Blender 4.x / 5.x+
- **For running from source:** Python 3.10+ and `PySide6`

---

## Installation

### Option 1: Windows Installer (Recommended)

1. Go to the [**Releases**](../../releases) page and download **`JarvisPipe_Setup.exe`**.
2. Double-click **`JarvisPipe_Setup.exe`** to run the setup wizard.
   > **Windows SmartScreen notice:** If Windows displays *"Windows protected your PC"*, click **More info** -> **Run anyway**.
3. Follow the installer prompts. By default, Jarvis VFX Pipeline installs to:
   ```text
   C:\Program Files\Jarvis VFX Pipeline\
   ```
4. Launch **Jarvis VFX Pipeline** from the Desktop shortcut or Start Menu (`JarvisPipe.exe`).

---

### Option 2: Run from Source (Developers)

1. **Clone the repository:**
   ```bash
   git clone https://github.com/vivekrakholiya/jarvisrelay.git
   cd jarvis_pipeline
   ```
2. **Install Python dependencies:**
   ```bash
   pip install PySide6
   ```
   *(Optional, for EXR / OCIO color management in PipeReview:)*
   ```bash
   pip install numpy PyOpenColorIO
   ```
3. **Run the launcher:**
   ```bash
   python main.py
   ```

### Building the Windows Installer Yourself

If you want to package `JarvisPipe_Setup.exe` from source:

```bash
pip install pyinstaller
python build_installer.py
```

Or double-click `build_installer.bat`. The compiled installer will be generated in `dist/JarvisPipe_Setup.exe`.

---

## Quick Start

### 1. Choose Your Mode

- **Standalone Mode (Default):** Start creating local projects immediately — no login or server setup required.
- **Local Studio Mode (LAN / Shared Network Folder):** Best for studios where all PCs share a local network drive (e.g. `Z:\JarvisStudio` or `\\SERVER\JarvisStudio`) with **no Google Drive or internet required**:
  1. **Admin:** Click **Connect / Configure Studio** -> **Configure Studio Directly (Admin)** -> select **`Local Studio (LAN / Shared Folder)`** -> browse to your shared LAN folder -> set Studio Name, Admin Username, and Password -> click **Configure & Connect Studio**. Add artists & passwords in the **Studio Admin** tab.
  2. **Artists:** Click **Connect / Configure Studio** -> **Login to Studio User** -> select **`Local Studio (LAN / Shared Folder)`** -> pick the same shared folder -> enter **Username** and **Password / PIN** -> click **Sign In to Studio**.
- **Cloud Studio Mode (Google Drive):** For remote teams. Configure a shared Google Drive folder + Google Apps Script Web App URL (built-in setup guide available in the **Docs** tab) and share the generated `JSTUDIO-...` login key with artists.

### 2. Add Your DCC Applications

1. In the Launcher, click **`+ Add App`** and select your installed executables (`houdini.exe`, `Nuke15.0.exe`, `blender.exe`).
2. Create or select a **Project -> Sequence -> Shot**.
3. Launch any DCC from the Launcher — all Jarvis menus, shelves, and tools load automatically:
   - **Houdini:** `Jarvis Pipe` top menu + `jarviskarma` in `/stage` (Solaris) Tab menu.
   - **Nuke:** `Jarvis Pipe` menu + `Jarvis Pipe Loader` panel.
   - **Blender:** `Jarvis Pipe` top menu + **N-Panel -> Jarvis Pipe**.

---

## Repository Structure

```text
├── main.py                  # Jarvis VFX Pipeline Launcher & Studio Admin UI
├── studio_config.py         # Local Studio (LAN) & Cloud Studio (Google Drive) backend
├── pipe_review_qt.py        # GPU-accelerated dailies player (OCIO / 3D LUT / Notes)
├── color_management.py      # OCIO & .cube 3D LUT loader
├── render_manager.py        # Jarvis Tractor multi-DCC render farm manager
├── shot_tracker.py          # Shot & task tracking database and UI
├── cache_manager.py         # Project storage analyzer & cache cleanup tool
├── sync_manager.py          # Peer-to-peer / Cloudflare asset sync manager
├── build_installer.py       # PyInstaller packaging script -> JarvisPipe_Setup.exe
├── setup_wizard.py          # Windows installer wizard
├── uninstall_wizard.py      # Windows uninstaller wizard
├── houdini_tools/           # Houdini menu, Karma LOP tool (jarviskarma), farm & scene tools
├── nuke_tools/              # Nuke Jarvis Pipe Loader, farm submitter & scene tools
└── blender_tools/           # Blender Jarvis Pipe menu, farm submitter & asset tools
```

---

## Uninstalling

Run **Uninstall Jarvis VFX Pipeline** from Windows **Apps & Features** or execute `Uninstall.exe` inside the installation folder.
