<div align="center">

# DSH Toolbox

**Modern desktop & CLI maintenance utility for DeepSeek Harness (Windows)**

English | [简体中文](README.zh-CN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg)](#quick-start)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](#option-2-run-or-build-from-source)

</div>

---

## ✨ Features

- **📦 One-Click Plugin Management**
  - Automatically discovers installed plugins across all DSH profiles (`npm`, local link junctions, and GitHub Releases via auto-parsed `package.json`).
  - Update plugins individually or in batch, visually manage the `ignore` list, and jump directly to each plugin's local folder or GitHub repository.
- **🚀 Official Client Update Check & Silent Upgrade**
  - Checks DeepSeek Harness's official update feed, downloads installers with SHA512 checksum verification, runs silent NSIS upgrades (with interactive fallback), and cleans up completed installers.
  - Unified **Update All** pipeline closes DSH only once, updates both the client and plugins, verifies compatibility, and relaunches DSH automatically.
- **🩺 7-Point Health Audit & Rescue Center**
  - Instant lightweight audit on launch, one-click deep health check, and configurable periodic reminders (default: every 7 days).
  - **Fix HTTP 431 Startup Failures**: clears accumulated local `127.0.0.1` one-time auth cookies without affecting your account login.
  - **Version Compatibility Exemptions**: scans `engines.dsh`, cleans expired exemptions, and grants exemptions for mismatched plugins after host upgrades.
  - **Profile, Runtime & Session Repair**: enforces `pnpm` hoisted layout, rebuilds local junctions, verifies built-in runtime integrity, and repairs corrupted multi-frame zstd sessions (with automatic backups).
- **🔔 Zero-Daemon Logon Auto-Check**
  - Optional logon check with a modern, theme-matched countdown confirmation prompt — no background daemon or resident service.
- **🎨 Crafted Desktop Experience**
  - **Bilingual UI (`English` / `简体中文`)** with instant switching and automatic OS locale detection.
  - **Dark / Light themes** synced with the native Windows 11 title bar, Per-Monitor V2 DPI scaling, single-instance window focus, and instant startup.
  - Built-in desktop companion corner featuring **36 achievements** (with Steam-style popup cards), daily check-in fortunes, seasonal holiday greetings, and a 5-tier affection system (compact ~2 KB local `state.json`).

---

## 🚀 Quick Start

### Option 1: Download Prebuilt Binary (Recommended)
1. Download `dsh-toolbox.exe` from the **Releases** page on GitHub.
2. Place it in a writable folder (avoid read-only locations like `C:\Program Files`) and double-click to launch (`config.json` and `state.json` are stored alongside the executable).
3. DSH installation paths are detected automatically. To specify a custom path, open **Tools & Logs → Edit `config.json`** and set `dshDir`.

> **System Requirements**: Windows 11 (Microsoft Edge WebView2 Runtime built-in) or Windows 10 (may require installing [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)). Optional **Corrupted Session Repair** requires **Node.js** (18+) installed on `PATH`.

### Option 2: Run or Build from Source
Requirements: Windows 10/11, Python 3.11+, and optionally Node.js 18+ (for session repair).

```powershell
# 1. Install runtime dependencies
pip install -r requirements.txt

# 2. Launch Desktop GUI
python src/dsh_plugins_updater.py

# 3. Launch Classic Terminal Menu (CLI mode — best run from source)
python src/dsh_plugins_updater.py --cli

# 4. Build single-file executable (outputs to dist/dsh-toolbox.exe)
pip install -r requirements-build.txt
python src/build.py
```

---

## ⚙️ CLI Arguments

*(Note: The prebuilt `dsh-toolbox.exe` is compiled with `--windowed` for a flash-free desktop experience; interactive `--cli` terminal usage is recommended via `python src/dsh_plugins_updater.py --cli`.)*

| Argument | Description |
|---|---|
| *(none)* | Launch the desktop GUI (single-instance; refocuses existing window) |
| `--cli` | Launch interactive terminal menu (from source) |
| `--status` | Print plugin, cookie, and environment status summary |
| `--check` | Check all plugins for updates |
| `--check-all` | Check both DSH client and all plugins |
| `--update-everything` | Run full client + plugin update pipeline |
| `--cookie-clean` | Clean accumulated local startup auth cookies |
| `--compat` | Scan plugin `engines.dsh` compatibility |
| `--preview-update-prompt` | Safely preview the logon update confirmation dialog |

---

## 🔒 Privacy, Assets & License

- **100% Local**: No telemetry, no analytics, and no user data, cookies, or chat sessions ever leave your machine.
- Network requests occur only when you trigger update checks (npm registry, GitHub Releases, or the official DSH update feed).
- `.gitignore` excludes `config.json`, `state.json`, log files, and build artifacts by default.
- **Code License**: Source code is licensed under the [MIT License](LICENSE).
- **Disclaimer**: This is an unofficial, independent community utility and is not affiliated with, endorsed by, or officially connected to DeepSeek.
- **Optional Assets**:
  - `src/sfx/*.wav` are original procedurally synthesized audio cues dedicated under CC0 / MIT.
  - `src/jiminai_avatar.png` is an optional fan-art-inspired mascot graphic (inspired by ZipZipPipe's art style) included for personal enjoyment and is **not** covered by the MIT code license; if you fork or redistribute commercially, please replace `src/jiminai_avatar.png` and rebuild from source (`python src/build.py`).
