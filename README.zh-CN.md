<div align="center">

# DSH 工具箱 (DSH Toolbox)

**专为 DeepSeek Harness (DSH) Windows 桌面端打造的现代图形化与命令行运维工具箱**

[English](README.md) | 简体中文

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg)](#快速开始)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](#方式二从源码运行或自行打包)

</div>

---

## ✨ 核心功能

- **📦 一站式插件管理与更新**
  - 自动发现全部 Profile 中的已装插件（支持 npm、本地链接、GitHub Releases 自动从 `package.json` 识别仓库）。
  - 支持单个/批量更新、可视化勾选「忽略更新列表 (`ignore`)」、一键打开插件本地目录与 GitHub 仓库主页。
- **🚀 客户端官方更新检测 + 全静默联合升级**
  - 联网检测 DeepSeek Harness 官方更新源，支持 SHA512 校验下载、NSIS 全静默覆盖升级（异常自动回退可视安装）及自动清理已装安装包。
  - **一键全量更新**自动编排“下载 → 关闭一次 DSH → 升级本体 → 批量更新插件 → 兼容检查 → 自动拉起新版 DSH”。
- **🩺 7 项健康体检与故障急救中心**
  - 启动自动轻量审查 + 一键全面深度体检 + 可调周期定期提醒（默认每 7 天）。
  - **修复 HTTP 431 无法启动**：清理本地 `127.0.0.1` 堆积的一次性启动认证 Cookie，完全不影响账号登录。
  - **插件版本兼容豁免**：扫描 `engines.dsh`，自动清理失效旧豁免并为新宿主授予所需豁免。
  - **Profile / Runtime / 会话修复**：修复 `pnpm` hoisted 布局与本地 junction 链接、检查内置 Runtime、先备份再修复含缺 `id` 损坏消息的多帧 zstd 历史会话。
- **🔔 零常驻开机自动检查**
  - 可选开启登录单次静默检查（无常驻后台进程），检测到新版时弹出跟随主题与语言的现代倒计时确认窗。
- **🎨 精致桌面体验与趣味收集**
  - **中英双语（`简体中文` / `English`）** 一键切换，首次打开自动跟随系统语言。
  - **深/浅双主题**（Win11 原生标题栏联动）、Per-Monitor V2 高 DPI 清晰渲染、单实例防双开唤醒与首帧瞬显。
  - 内置 **36 项 Steam 风格弹出成就**、每日签到运势、全年节日限定彩蛋与 5 档好感度互动印记（仅占本地 `state.json` 约 2 KB）。

---

## 🚀 快速开始

### 方式一：直接下载预编译 `.exe`（推荐）
1. 前往 GitHub 仓库右侧 **Releases** 页面下载最新的 `dsh-toolbox.exe`；
2. 放在任意**可写目录**（请勿放在只读的 `C:\Program Files`）双击启动（`config.json` 与 `state.json` 自动保存在同级目录）；
3. 程序会自动探测 DSH 安装路径；如需自定义，打开「工具与日志 → 编辑 `config.json`」填写 `dshDir`。

> **运行环境说明**：Windows 11 默认自带 Microsoft Edge WebView2 Runtime；部分纯净版 Windows 10 可能需要单独安装 [Edge WebView2 Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)。可选功能「历史会话坏消息体检与修复」需要本机已安装 **Node.js 18+**（在 `PATH` 中可见）。

### 方式二：从源码运行或自行打包
环境要求：Windows 10/11、Python 3.11+（可选 Node.js 18+ 用于会话修复）。

```powershell
# 1. 安装运行依赖
pip install -r requirements.txt

# 2. 启动现代桌面 GUI
python src/dsh_plugins_updater.py

# 3. 启动经典命令行交互菜单（推荐在源码模式下使用）
python src/dsh_plugins_updater.py --cli

# 4. 打包为单文件 exe（输出至 dist/dsh-toolbox.exe）
pip install -r requirements-build.txt
python src/build.py
```

---

## ⚙️ 常用命令行参数

*（注：预编译 `dsh-toolbox.exe` 为无黑框 `--windowed` 桌面程序；若需使用交互式 `--cli` 终端菜单，请通过 `python src/dsh_plugins_updater.py --cli` 运行。）*

| 参数 | 说明 |
|---|---|
| *(无参数)* | 启动现代桌面 GUI 窗口（单实例，再次运行自动唤回已有窗口） |
| `--cli` | 启动经典终端交互菜单（源码运行） |
| `--status` | 打印插件、Cookie 与运行环境摘要 |
| `--check` | 检查全部插件可用更新 |
| `--check-all` | 同时检查 DSH 客户端新版与全部插件 |
| `--update-everything` | 执行本体 + 插件全自动联合更新 |
| `--cookie-clean` | 清理本地堆积的启动认证 Cookie |
| `--compat` | 扫描插件 `engines.dsh` 版本兼容性 |
| `--preview-update-prompt` | 安全预览开机更新确认小窗 |

---

## 🔒 隐私、素材与开源协议

- **100% 纯本地运行**：不埋点、不收集、不上传任何用户配置、Cookie 或会话内容；
- 仅在主动检查更新时访问 npm 镜像、GitHub Releases 或 DSH 官方更新源；
- `.gitignore` 已默认排除 `config.json`、`state.json`、日志文件与构建产物。
- **代码协议**：全部源码基于 [MIT License](LICENSE) 开源。
- **免责声明**：本项目为独立的第三方社区开源工具，与 DeepSeek 官方无任何隶属、背书或官方关联关系。
- **可选素材说明**：
  - `src/sfx/*.wav` 为脚本程序化原创合成音效，按 CC0 / MIT 开放使用；
  - `src/jiminai_avatar.png` 为受画师 ZipZipPipe 风格启发的可选看板娘彩蛋配图，**不包含**在 MIT 代码授权范围内；如需二次分发或商用，请自行替换 `src/jiminai_avatar.png` 并从源码重新打包（`python src/build.py`）。
