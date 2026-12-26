# -*- coding: utf-8 -*-
"""DSH Toolbox — Desktop & CLI maintenance utility for DeepSeek Harness (Windows).

Core capabilities:
  - Discover all installed DSH plugins across profiles (npm, local link, GitHub Releases)
  - Check & update plugins individually or in batch, with ignore-list support
  - Check official DSH desktop client updates with SHA512 verification & silent NSIS upgrade
  - Clean accumulated 127.0.0.1 auth cookies (fixes HTTP 431 startup failure)
  - Scan & grant plugin engines.dsh version compatibility exemptions
  - Repair pnpm hoisted layout, local link junctions, built-in runtime, and corrupted sessions
  - Optional logon auto-check with modern countdown confirmation prompt (no background daemon)
"""
import base64
import ctypes
import encodings.idna  # noqa: F401 - preload for frozen subprocesses
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile


APP_NAME = "dsh-toolbox"
APP_TITLE = "DSH Toolbox"
TOOL_VERSION = "2.11.4"
REGISTRIES = [
    "https://registry.npmmirror.com",
    "https://registry.npmjs.org",
]

# 插件名 → GitHub 仓库。除 npm 外还会看这里的 release：
# 仓库若附带了官方 .tgz 产物（例如 dsh-our-free-model-2.5.2.tgz），
# npm 没发新版时也能直接从 GitHub 装到最新版。
GITHUB_REPOS = {
    "dsh-orb": "mini-yifan/dsh-orb-cordis",
    "dsh-our-free-model": "Ebony-Vinyl/dsh-our-free-model",
    "dsh-sd-bridge-guard": "savinglighting/dsh-sd-bridge-guard",
}

# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
def _setup_console(want_console=False):
    # --windowed (GUI) 打包下，若从命令行带参数运行且未重定向输出，
    # 尝试附着到父控制台，保证 --status / --check 等命令行模式依然可见输出。
    if want_console and (sys.stdout is None or sys.stderr is None):
        try:
            if ctypes.windll.kernel32.AttachConsole(-1):
                if sys.stdout is None:
                    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
                if sys.stderr is None:
                    sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
                if sys.stdin is None:
                    sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
        except Exception:
            pass
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    try:  # 窗口标题（任务栏也显示这个）
        ctypes.windll.kernel32.SetConsoleTitleW(APP_TITLE)
    except Exception:
        pass


def _resource_root():
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS",
                       os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.abspath(__file__))


def _portable_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


RES = _resource_root()
PORTABLE = _portable_dir()

CONFIG_PATH = os.path.join(PORTABLE, "config.json")
STATE_PATH = os.path.join(PORTABLE, "state.json")
AUTO_LOG = os.path.join(PORTABLE, "auto-log.txt")
MANUAL_LOG = os.path.join(PORTABLE, "update-log.txt")

USER_HOME = os.environ.get("USERPROFILE") or os.path.expanduser("~")
APPDATA = os.environ.get("APPDATA") or os.path.join(USER_HOME, "AppData", "Roaming")
STARTUP_DIR = os.path.join(APPDATA, "Microsoft", "Windows", "Start Menu",
                           "Programs", "Startup")
AUTOSTART_NAME = "dsh-plugins-autoupdate.bat"
AUTOSTART_BAT = os.path.join(STARTUP_DIR, AUTOSTART_NAME)

# dsh 桌面端（Electron）的 userData 目录：启动认证 Cookie 存在这里
DSH_DESKTOP_DATA = os.path.join(APPDATA, "@deepseek-ai", "dsh-desktop")
# 攒到 72 条左右 Cookie 头就超 16KB 了，留点余量，到 60 就清
COOKIE_WARN_COUNT = 60

CREATE_DETACHED = 0x00000008
CREATE_NO_WINDOW = 0x08000000


# --------------------------------------------------------------------------
# 配置 / 状态 / 日志
# --------------------------------------------------------------------------
def default_config():
    return {
        "enabled": False,
        "minGapMinutes": 20,
        "profile": "desktop",
        # 留空时自动从运行中的 DSH 进程与常见安装目录探测，也可手动指定路径
        "dshDir": "",
        "dshHome": "",
        # 可选：本地 link 类插件的源码落地根目录（留空表示不启用本地链接映射）
        "localRoot": "",
        # 可选：Runtime 缺失时的本地备份恢复目录
        "runtimeBackupDir": "",
        # 自动更新成功后是否补全白名单插件图标（公开版默认关闭，不擅自改动插件资源）
        "runIconFix": False,
        "iconFixDir": "",
        "iconPlugins": [],
        # 开机检查时顺手清掉堆积的 dsh 启动认证 Cookie（超过阈值才动手）
        "autoCookieClean": True,
        # 不参与检查的插件名
        "ignore": [],
        # 额外关注 GitHub 仓库 tag（插件名 → owner/repo；同时支持自动从 package.json 探测）
        "githubRepos": {},
        # 更新完成后是否执行更新后体检（按需开启）
        "postUpdateHealth": False,
        # 更新完成后自动拉起 DSH
        "autoStartDsh": True,
    }


def _read_json(path, fallback):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return fallback


def _write_json(path, obj):
    """写 JSON，返回是否成功。
    ⚠️ 必须返回 bool —— 调用方有 `if not _write_json(...)`，无返回值会被判成失败。
    用 tmp + os.replace 原子替换，避免写一半把配置文件搞坏。"""
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(path + ".tmp")
        except Exception:
            pass
        return False


def load_config():
    cfg = _read_json(CONFIG_PATH, None)
    base = default_config()
    if isinstance(cfg, dict):
        base.update(cfg)
    return base


def save_config(cfg):
    _write_json(CONFIG_PATH, cfg)


def load_state():
    st = _read_json(STATE_PATH, {})
    return st if isinstance(st, dict) else {}


def save_state(patch):
    st = load_state()
    st.update(patch)
    _write_json(STATE_PATH, st)


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _append(path, msg):
    try:
        with open(path, "a", encoding="utf-8", newline="") as f:
            f.write("[%s] %s\r\n" % (now_str(), msg))
    except Exception:
        pass


def log_auto(msg):
    _append(AUTO_LOG, msg)


def log_manual(msg):
    _append(MANUAL_LOG, msg)


def tail(path, lines):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            rows = [ln for ln in f.read().splitlines() if ln.strip()]
        return rows[-lines:]
    except Exception:
        return []


# --------------------------------------------------------------------------
# DSH 相关
# --------------------------------------------------------------------------
def find_dsh(cfg):
    """旧版 DSH（<=0.2.x）的外部 CLI 启动器。

    0.3.0 起 CLI 封进 app.asar，磁盘上没有这个 dsh.cmd；新版走
    find_dsh_spec() 的 ELECTRON_RUN_AS_NODE 路径。这里保留只给旧版和
    状态显示用，别再拿它当「CLI 是否可用」的唯一判据。
    """
    p = os.path.join(cfg.get("dshDir") or "", "resources", "runtime",
                     "cli", "bin", "dsh.cmd")
    return p if os.path.isfile(p) else None


def find_dsh_spec(cfg):
    """解析当前 DSH 的 CLI 调用方式 → (kind, argv_prefix, cwd, env_extra)

    两种布局自动探测，谁存在用谁，插件升级/宿主升级都不用再改工具箱：
      · asar 型（0.3.0+）：exe 是 Electron，用 ELECTRON_RUN_AS_NODE=1 当 node 跑，
        入口是 app.asar 内的 dsh-desktop-host/lib/cli.js。注意 cli.js 要用
        「相对 exe 目录」的路径，Electron 的 node 解析不了 Git Bash 的 /d/ 绝对路径。
      · cmd 型（<=0.2.x）：resources/runtime/cli/bin/dsh.cmd，cmd /c 调用。

    argv_prefix 是不含用户参数的前半段命令；cwd 是执行目录；env_extra 是要叠加的环境变量。
    找不到返回 None。
    """
    root = cfg.get("dshDir") or ""
    exe = dsh_exe(cfg)
    if not exe or not os.path.isfile(exe):
        return None
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    # 新版 CLI 入口在 dsh-desktop-host/lib/cli.js，两种宿主布局都可能有它：
    #   · 封版：resources/app.asar/dsh/...（asar 虚拟 FS，isfile 看不见内部文件）
    #   · 破甲解包版：resources/app/dsh/...（dsh-purge 把 asar 挪走后用解包目录跑）
    # Try both entrypoints; use relative path for cli.js to avoid drive-letter path translation issues.
    candidates = [
        ("asar", os.path.join("resources", "app.asar", "dsh", "node_modules",
                              "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js")),
        ("unpacked", os.path.join("resources", "app", "dsh", "node_modules",
                                  "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js")),
    ]
    for kind, cli_rel in candidates:
        real = os.path.join(root, cli_rel)
        # asar 型只能用「app.asar 在位」判据；解包型可以真查文件
        ok = (os.path.isfile(os.path.join(root, "resources", "app.asar"))
              if kind == "asar" else os.path.isfile(real))
        if ok:
            return (kind, [exe, cli_rel], root, env)
    # 旧版：外部 dsh.cmd
    cmd = find_dsh(cfg)
    if cmd:
        return ("cmd", ["cmd", "/c", cmd], root, None)
    return None


def dsh_home(cfg):
    return cfg.get("dshHome") or os.path.join(USER_HOME, ".dsh")


def profiles_dir(cfg):
    return os.path.join(dsh_home(cfg), "profiles")


def profile_dir(cfg):
    return os.path.join(profiles_dir(cfg), cfg.get("profile", "desktop"))


# --------------------------------------------------------------------------
# Windows junction（本机唯一可用的目录链接方式）
# --------------------------------------------------------------------------
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
FSCTL_SET_REPARSE_POINT = 0x000900A4
FSCTL_GET_REPARSE_POINT = 0x000900A8
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_INVALID_HANDLE = ctypes.c_void_p(-1).value

if os.name == "nt":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.restype = ctypes.c_void_p
    _k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_void_p]
    _k32.DeviceIoControl.restype = ctypes.c_int
    _k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                     ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                     ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    _k32.CloseHandle.restype = ctypes.c_int
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
else:
    _k32 = None


def _is_reparse_dir(path):
    """路径是否存在且是重解析点（junction / symlink）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def _open_reparse_handle(path, access):
    return _k32.CreateFileW(str(path), access, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
                            None)


def _read_junction_target(path):
    """读出 junction 指向的真实目录；不是 junction 返回 None。"""
    if _k32 is None or not _is_reparse_dir(path):
        return None
    h = _open_reparse_handle(path, _GENERIC_READ)
    if not h or h == _INVALID_HANDLE:
        return None
    try:
        buf = ctypes.create_string_buffer(16384)
        ret = ctypes.c_uint32(0)
        ok = _k32.DeviceIoControl(h, FSCTL_GET_REPARSE_POINT, None, 0,
                                  buf, len(buf), ctypes.byref(ret), None)
        if not ok:
            return None
        raw = buf.raw[:ret.value]
        if len(raw) < 16:
            return None
        tag = int.from_bytes(raw[0:4], "little")
        if tag != IO_REPARSE_TAG_MOUNT_POINT:
            return None
        sub_off = int.from_bytes(raw[8:10], "little")
        sub_len = int.from_bytes(raw[10:12], "little")
        sub = raw[16 + sub_off:16 + sub_off + sub_len].decode("utf-16-le", "replace")
        if sub.startswith("\\??\\"):
            sub = sub[4:]
        return sub
    finally:
        _k32.CloseHandle(h)


def create_junction(link, target):
    """建 junction（目录链接）。→ (ok, 说明)

    绝不能用 os.symlink：本机上它“成功返回但磁盘上什么都不生成”，
    而 junction 走 FSCTL_SET_REPARSE_POINT，不受这条拦截影响。
    """
    if _k32 is None:
        return False, "只有 Windows 支持 junction"
    target = os.path.abspath(target)
    if not os.path.isdir(target):
        return False, "目标目录不存在：%s" % target

    if os.path.exists(link) or _is_reparse_dir(link):
        cur = _read_junction_target(link)
        if cur and os.path.normcase(os.path.abspath(cur)) == os.path.normcase(target):
            return True, "已是正确链接"
        if cur:
            try:
                os.rmdir(link)          # junction 用 rmdir 删，不会动到目标
            except OSError:
                return False, "旧链接删不掉：%s" % link
        else:
            return False, "已存在实体目录（不是链接），未改动：%s" % link

    os.makedirs(link, exist_ok=True)

    sub = ("\\??\\" + target).encode("utf-16-le")
    prn = target.encode("utf-16-le")
    path_buffer = sub + b"\x00\x00" + prn + b"\x00\x00"
    data_len = 8 + len(path_buffer)          # 4 个 USHORT 长度字段 = 8 字节

    body = bytearray()
    body += IO_REPARSE_TAG_MOUNT_POINT.to_bytes(4, "little")
    body += data_len.to_bytes(2, "little")   # ReparseDataLength（不含 tag 和自身 4 字节）
    body += (0).to_bytes(2, "little")        # Reserved
    body += (0).to_bytes(2, "little")        # SubstituteNameOffset
    body += len(sub).to_bytes(2, "little")   # SubstituteNameLength
    body += (len(sub) + 2).to_bytes(2, "little")   # PrintNameOffset
    body += len(prn).to_bytes(2, "little")   # PrintNameLength
    body += path_buffer

    h = _open_reparse_handle(link, _GENERIC_WRITE)
    if not h or h == _INVALID_HANDLE:
        return False, "打不开目录句柄（错误码 %s）" % ctypes.get_last_error()
    try:
        buf = ctypes.create_string_buffer(bytes(body), len(body))
        ret = ctypes.c_uint32(0)
        ok = _k32.DeviceIoControl(h, FSCTL_SET_REPARSE_POINT, buf, len(body),
                                  None, 0, ctypes.byref(ret), None)
        if not ok:
            return False, "DeviceIoControl 失败（错误码 %s）" % ctypes.get_last_error()
    finally:
        _k32.CloseHandle(h)

    if os.path.isfile(os.path.join(link, "package.json")):
        return True, "已建链接"
    return False, "建好后仍读不到 package.json"


# --------------------------------------------------------------------------
# pnpm 布局：本机必须是 hoisted
# --------------------------------------------------------------------------
PNPM_WORKSPACE_BODY = (
    "packages:\n"
    "  - .\n"
    "\n"
    "# 本机软链接被安全策略静默拦截，只有 hoisted 布局能正常落地\n"
    "nodeLinker: hoisted\n"
    "autoInstallPeers: false\n"
    "minimumReleaseAgeExclude:\n"
    "  - dsh-orb\n"
)


def workspace_path(cfg):
    return os.path.join(profile_dir(cfg), "pnpm-workspace.yaml")


def ensure_pnpm_layout(cfg):
    """保证 pnpm-workspace.yaml 存在且 nodeLinker=hoisted。→ (改动过?, 说明)"""
    p = workspace_path(cfg)
    try:
        cur = open(p, "r", encoding="utf-8").read() if os.path.isfile(p) else ""
    except Exception:
        cur = ""
    if "nodeLinker: hoisted" in cur:
        return False, "布局正常（hoisted）"
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(PNPM_WORKSPACE_BODY)
    return True, "已修正 pnpm 布局为 hoisted"


def ensure_link_junctions(cfg):
    """给所有 link: 依赖补 junction。→ (rows, 新建数, 失败数)"""
    prof = _read_json(profile_pkg_path(cfg), {})
    deps = (prof or {}).get("dependencies") or {}
    nm = os.path.join(profile_dir(cfg), "node_modules")
    rows, made, bad = [], 0, 0
    for name, spec in sorted(deps.items()):
        spec = str(spec)
        if not spec.startswith("link:"):
            continue
        target = spec[5:].replace("/", os.sep)
        link = os.path.join(nm, name)
        ok, why = create_junction(link, target)
        if ok:
            if why == "已建链接":
                made += 1
            rows.append("%s → %s（%s）" % (name, target, why))
        else:
            bad += 1
            rows.append("%s：失败（%s）" % (name, why))
    return rows, made, bad



def run_dsh(cfg, args, timeout=1800):
    """调用 DSH CLI（内部是 pnpm 透传）→ (returncode, output)

    0.3.0 起 CLI 封进 app.asar，没有外部 dsh.cmd；用 find_dsh_spec() 自动
    选 asar / cmd 两种调用方式。列表传参（shell=False），避免路径里的空格
    和引号被拼字符串时拆坏。
    """
    spec = find_dsh_spec(cfg)
    if not spec:
        return 3, "找不到 DSH CLI（检查 config.json 的 dshDir；0.3.0+ 需 app.asar 在位）"
    _kind, prefix, cwd, env_extra = spec
    if not os.path.isdir(cwd):
        cwd = PORTABLE
    cmd = list(prefix) + list(args)
    try:
        p = subprocess.run(cmd, shell=False, cwd=cwd, env=env_extra,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, "超时（超过 %d 秒）" % timeout
    except Exception as e:
        return 1, "%s: %s" % (type(e).__name__, e)


# --------------------------------------------------------------------------
# 插件发现
# --------------------------------------------------------------------------
def profile_pkg_path(cfg):
    return os.path.join(profile_dir(cfg), "package.json")


def _extract_github_repo(pkg):
    """从插件 package.json 的 repository / homepage 字段自动提取 GitHub owner/repo。"""
    if not isinstance(pkg, dict):
        return None
    repo_field = pkg.get("repository")
    candidates = []
    if isinstance(repo_field, str):
        candidates.append(repo_field)
    elif isinstance(repo_field, dict) and repo_field.get("url"):
        candidates.append(str(repo_field.get("url")))
    if pkg.get("homepage"):
        candidates.append(str(pkg.get("homepage")))
    for raw in candidates:
        s = raw.strip()
        if s.startswith("github:"):
            s = s[7:]
        m = re.search(r"(?:github\.com[:/]|^)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:#.*|/issues.*|/releases.*|/)?$", s)
        if m:
            slug = m.group(1)
            if not slug.startswith("http"):
                return slug
    return None


def _all_profile_names(cfg):
    """动态枚举 profiles 目录下全部 profile（保底包含当前配置 profile 与 desktop）。"""
    out = []
    cur = (cfg.get("profile") or "desktop").strip()
    for base_name in (cur, "desktop", "web"):
        if base_name and base_name not in out:
            out.append(base_name)
    try:
        pdir = profiles_dir(cfg)
        if os.path.isdir(pdir):
            for entry in sorted(os.listdir(pdir)):
                full = os.path.join(pdir, entry)
                if os.path.isdir(full) and entry not in out and not entry.startswith("."):
                    out.append(entry)
    except Exception:
        pass
    return out


def discover_plugins(cfg):
    """扫描 profile 依赖，返回 DSH 插件列表。

    link: 依赖从 本地目录目标目录读 package.json（这样即使 junction 掉了也认得出来），
    并额外给出 linked 字段表示 node_modules 里的链接是否正常。
    """
    prof = _read_json(profile_pkg_path(cfg), {})
    deps = prof.get("dependencies") or {}
    base = os.path.join(profile_dir(cfg), "node_modules")
    ignore = set(cfg.get("ignore") or [])
    out = []
    for name, spec in sorted(deps.items()):
        if name in ignore:
            continue
        spec = str(spec)
        kind = "link" if spec.startswith("link:") else "npm"
        link_path = spec[5:].replace("/", os.sep) if kind == "link" else None
        nm_dir = os.path.join(base, name)

        p = None
        if kind == "link":
            if link_path and os.path.isfile(os.path.join(link_path, "package.json")):
                p = _read_json(os.path.join(link_path, "package.json"), None)
            if p is None:
                p = _read_json(os.path.join(nm_dir, "package.json"), None)
        else:
            p = _read_json(os.path.join(nm_dir, "package.json"), None)

        if not isinstance(p, dict) or "dsh" not in p:
            continue

        linked = True
        if kind == "link":
            cur = _read_junction_target(nm_dir)
            linked = bool(cur) and os.path.normcase(os.path.abspath(cur)) == \
                os.path.normcase(os.path.abspath(link_path or ""))

        out.append({
            "name": name,
            "version": p.get("version") or "?",
            "spec": spec,
            "kind": kind,
            "private": bool(p.get("private")),
            "dir": nm_dir,
            "linkPath": link_path,
            "linked": linked,
            "githubRepoAuto": _extract_github_repo(p),
        })
    return out


# --------------------------------------------------------------------------
# 版本检查
# --------------------------------------------------------------------------
def _ver_tuple(v):
    parts = str(v).split("-")[0].split(".")
    out = []
    for i in range(3):
        try:
            out.append(int(parts[i]))
        except Exception:
            out.append(0)
    return tuple(out)


def _ver_key(v):
    """可比较的版本键：2.5.2 > 2.5.2-rc.1；2.10.0 > 2.9.9。"""
    s = str(v or "").strip().lstrip("vV")
    core, _, pre = s.partition("-")
    nums = []
    for part in core.split("."):
        m = re.match(r"^(\d+)", part)
        nums.append(int(m.group(1)) if m else 0)
    while len(nums) < 3:
        nums.append(0)
    return (tuple(nums), 0 if pre else 1, pre or "")


def ver_gt(a, b):
    return _ver_key(a) > _ver_key(b)


def _http_json(url, headers=None, timeout=25, retries=2):
    """GET + 解析 JSON，带退避重试（网络抖一下就整轮检查失败的问题）。→ (data, err)"""
    hdr = {"user-agent": APP_NAME}
    if headers:
        hdr.update(headers)
    last = "unknown"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8")), None
        except urllib.error.HTTPError as e:
            return None, "HTTP-%s" % e.code
        except Exception as e:
            msg = str(e).strip()
            last = "%s: %s" % (type(e).__name__, msg[:80]) if msg else type(e).__name__
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return None, last


def fetch_registry(name):
    """→ (meta, err)"""
    all404 = True
    last = "unknown"
    for reg in REGISTRIES:
        meta, err = _http_json("%s/%s" % (reg, name), timeout=25)
        if meta is not None:
            return meta, None
        if err == "HTTP-404":
            last = "HTTP-404"
            continue
        all404 = False
        last = err
    return None, ("not-published" if all404 else last)


def latest_version(name, is_private=False):
    """→ (latest, err)"""
    if is_private:
        return None, "private"
    meta, err = fetch_registry(name)
    if not meta:
        return None, err
    latest = (meta.get("dist-tags") or {}).get("latest")
    if not latest:
        return None, "no-dist-tags"
    return latest, None


GITHUB_TAG_SKIP = ("unofficial", "macos", "prebuilt")


def fetch_github_release(repo, name=""):
    """取 GitHub 上「能装的那条」最新 release（含资产清单）→ (info, err)

    info = {version, tag, assets: [{name,url,size}], checksumUrl}

    为什么不直接用 /releases/latest：有的作者会把别的平台产物（例如
    `v2.7.4-macos-unofficial`，只有 .dmg）也发成正式 release 并占住 latest，
    结果真正的插件包（`v2.7.4`，带 .tgz）被盖掉，更新器以为"没有安装包"就不更新了
    —— 的 dsh-our-free-model 就卡在这。
    所以这里拉列表自己挑：跳过 unofficial / macos 之类的 tag，优先选带 .tgz 的，再取最高版本。
    """
    data, err = _http_json("https://api.github.com/repos/%s/releases?per_page=30" % repo,
                           {"Accept": "application/vnd.github+json"}, timeout=25)
    if data is None:
        return None, err
    rels = data if isinstance(data, list) else [data]

    cands = []
    for rel in rels:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = rel.get("tag_name") or ""
        low = tag.lower()
        if any(k in low for k in GITHUB_TAG_SKIP):
            continue
        m = re.search(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-]+)?)", tag)
        if not m:
            continue
        assets = []
        for a in rel.get("assets") or []:
            assets.append({
                "name": a.get("name") or "",
                "url": a.get("browser_download_url") or "",
                "size": int(a.get("size") or 0),
            })
        cands.append({
            "version": m.group(1),
            "tag": tag,
            "assets": assets,
            "prerelease": bool(rel.get("prerelease")),
            "checksumUrl": next((a["url"] for a in assets
                                 if a["name"].lower().startswith("sha256sums")), ""),
        })
    if not cands:
        return None, "没有可用的 release"

    def has_pkg(c):
        if name:
            return pick_tarball_asset(c["assets"], name, c["version"]) is not None
        return any(a["name"].lower().endswith((".tgz", ".tar.gz")) for a in c["assets"])

    pool = [c for c in cands if has_pkg(c)] or cands
    pool.sort(key=lambda c: (_ver_key(c["version"]), not c["prerelease"]), reverse=True)
    return pool[0], None


def pick_tarball_asset(assets, name, version):
    """在 release 资产里挑可安装的 npm 包（.tgz）→ asset 或 None"""
    cands = [a for a in assets if a["name"].lower().endswith((".tgz", ".tar.gz"))]
    pref = [a for a in cands if a["name"].lower().startswith(name.lower() + "-")]
    exact = [a for a in pref if version and version in a["name"]]
    for group in (exact, pref, cands):
        if group:
            return group[0]
    return None


def _tarball_version(spec):
    """从 "file:.../名字-版本.tgz" 里抠出版本号；不是 tarball 依赖返回空串。"""
    s = str(spec or "")
    if not s.startswith("file:"):
        return ""
    base = s[5:].replace("\\", "/").rsplit("/", 1)[-1]
    if not base.lower().endswith((".tgz", ".tar.gz")):
        return ""
    m = re.search(r"-(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-]+)?)\.(?:tgz|tar\.gz)$",
                  base, re.I)
    return m.group(1) if m else ""


def check_plugin(cfg, plugin):
    """→ 补充 latest / best / source / github / status / needsRepair / outdated

    best 取「npm 最新」与「GitHub release」里更高的那个；source 说明该从哪装：
      npm    —— 走 registry
      github —— npm 还没发，走 GitHub Release 里的 .tgz 产物
    """
    repo = (cfg.get("githubRepos") or {}).get(plugin["name"]) \
        or GITHUB_REPOS.get(plugin["name"]) \
        or plugin.get("githubRepoAuto")
    # 有 GitHub 仓库的私有包也要查 npm（私有只是发布标记，npm 可能只是落后）；
    # 纯本地包（没仓库）才跳过联网检查。
    latest, err = latest_version(plugin["name"],
                                 bool(plugin.get("private")) and not repo)
    p = dict(plugin)
    p["latest"] = latest
    p["best"] = latest or plugin["version"]
    p["source"] = "npm"
    p["needsRepair"] = False
    p["github"] = None
    p["githubRepo"] = None
    p["githubAsset"] = None
    p["githubChecksumUrl"] = ""

    if plugin["kind"] == "link" and not plugin.get("linked", True):
        p["status"] = "链接失效（需修复）"
        p["needsRepair"] = True
        p["outdated"] = False
        return p

    gh_note = ""
    if repo:
        p["githubRepo"] = repo
        rel, _gherr = fetch_github_release(repo, p["name"])
        if rel:
            p["github"] = rel["version"]
            if plugin["kind"] == "link":
                # 链接类插件没有 npm 包，直接拿发布包（.tgz 或 .zip）替换目录
                asset = pick_link_asset(rel["assets"], p["name"], rel["version"])
            else:
                asset = pick_tarball_asset(rel["assets"], p["name"], rel["version"])
            p["githubAsset"] = asset
            p["githubChecksumUrl"] = rel.get("checksumUrl") or ""
            if ver_gt(rel["version"], p["best"]):
                if asset:
                    p["best"] = rel["version"]
                    p["source"] = "github"
                else:
                    gh_note = "（GitHub %s 无可用安装包）" % rel["version"]

    p["outdated"] = ver_gt(p["best"], plugin["version"])
    p["specVersion"] = _tarball_version(p.get("spec"))
    p["drifted"] = bool(p["specVersion"] and p["specVersion"] != plugin["version"])

    if p["outdated"]:
        if p["source"] == "github":
            p["status"] = "有新版本 %s（GitHub 发布）" % p["best"]
        else:
            p["status"] = "有新版本"
    elif err == "private":
        p["status"] = "本地包" + gh_note
    elif err == "not-published":
        if plugin["kind"] == "link" and p.get("github") == plugin["version"]:
            p["status"] = "最新（GitHub 发布 · 链接目录）" + gh_note
        else:
            p["status"] = "未发布到 npm" + gh_note
    elif err:
        p["status"] = "检查失败（%s）%s" % (err, gh_note)
    else:
        p["status"] = "最新" + gh_note
    if p["drifted"] and not p["outdated"]:
        p["status"] += "（profile 记录 %s，待同步）" % p["specVersion"]
    return p


def check_all(cfg):
    return [check_plugin(cfg, p) for p in discover_plugins(cfg)]


def remember(cfg, results):
    save_state({
        "lastCheckAt": time.time(),
        "lastCheckIso": now_str(),
        "profile": cfg.get("profile"),
        "plugins": {r["name"]: {"installed": r["version"], "latest": r.get("latest"),
                                "best": r.get("best"), "source": r.get("source"),
                                "outdated": r.get("outdated"),
                                "github": r.get("github"), "status": r["status"],
                                "kind": r["kind"]}
                    for r in results},
    })


# --------------------------------------------------------------------------
# 更新
# --------------------------------------------------------------------------
def download_tarball(name, version, dest_tgz):
    meta, err = fetch_registry(name)
    if not meta:
        return False, "取不到 registry 元数据（%s）" % err
    url = ((meta.get("versions") or {}).get(version, {}).get("dist") or {}).get("tarball")
    if not url:
        return False, "registry 里找不到 %s@%s" % (name, version)
    try:
        req = urllib.request.Request(url, headers={"user-agent": APP_NAME})
        with urllib.request.urlopen(req, timeout=600) as r, open(dest_tgz, "wb") as f:
            shutil.copyfileobj(r, f)
        return True, url
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def extract_tarball(tgz, dest_dir):
    if os.path.isdir(dest_dir):
        shutil.rmtree(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    with tarfile.open(tgz, "r:gz") as tf:
        members = []
        for m in tf.getmembers():
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue
            m.name = parts[1]
            members.append(m)
        tf.extractall(dest_dir, members=members, filter="data")


def set_profile_dep(cfg, name, spec):
    path = profile_pkg_path(cfg)
    prof = _read_json(path, None)
    if not isinstance(prof, dict):
        return False
    prof.setdefault("dependencies", {})[name] = spec
    _write_json(path, prof)
    return True


def update_npm(cfg, plugin):
    """npm 插件更新。

    注意：不能只调 `dsh plugin update`。本机 pnpm 只认 lockfile，若 lockfile 里已记录
    目标版本（例如上一次改依赖时写进去了），它会直接说 "Already up to date" 而不动
    node_modules —— 导致顶层目录与实际版本脱节。所以这里：
      1) 先把依赖写成 ^<latest>（强制 pnpm 解析到该版本）
      2) 跑 dsh plugin update
      3) 版本没变或目录缺失时，删 lockfile + node_modules 做一次干净重建
    """
    name = plugin["name"]
    target = plugin.get("best") or plugin.get("latest")
    lines = []

    if target and ver_gt(target, plugin["version"]):
        spec = "^" + target
        if set_profile_dep(cfg, name, spec):
            lines.append("依赖已改为 %s" % spec)

    rc, out = run_dsh(cfg, ["plugin", "--profile", cfg["profile"], "update", name])
    lines.append("dsh plugin update rc=%s" % rc)
    if out:
        lines.append(out[-600:])

    # 复核：装出来的版本对不对
    now = installed_version(cfg, name)
    lines.append("更新后实际版本：%s" % now)
    if target and now != target:
        lines.append("版本未达预期，执行干净重建...")
        rc2, out2 = rebuild_profile(cfg)
        lines.append("重建 rc=%s" % rc2)
        now2 = installed_version(cfg, name)
        lines.append("重建后版本：%s" % now2)
        if out2:
            lines.append(out2[-600:])
        return (0 if now2 == target else 1), "\n".join(lines)

    return rc, "\n".join(lines)


def installed_version(cfg, name):
    """读当前 node_modules 里该包的实际版本；读不到返回空串。"""
    pj = os.path.join(profile_dir(cfg), "node_modules", name, "package.json")
    p = _read_json(pj, None)
    if isinstance(p, dict):
        return str(p.get("version") or "")
    return ""


def rebuild_profile(cfg):
    """把 lockfile 与 node_modules 全部删掉，交给 dsh plugin install 全新解析。

    包都已在本地 pnpm store，不需要重新联网下载整包，通常几秒完成。
    """
    prof = profile_dir(cfg)
    nm = os.path.join(prof, "node_modules")
    lock = os.path.join(prof, "pnpm-lock.yaml")
    for p in (nm, lock):
        try:
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.isfile(p):
                os.remove(p)
        except OSError as e:
            return 1, "清除 %s 失败：%s" % (p, e)
    return run_dsh(cfg, ["plugin", "--profile", cfg["profile"], "install"])


def run_profile_install(cfg, force_rebuild=False):
    """跑一次 dsh plugin install，返回 (rc, 输出, 链接日志行)。

    顺序很重要：pnpm 在 hoisted 布局下会完全忽略 link: 依赖（既不建链接也不清理），
    而 DSH 自己的 reconcile 又要求 node_modules/<名字>/package.json 必须存在，
    所以必须「先补 junction，再 install」，否则 install 一定以非 0 退出。

    force_rebuild=True 时先删掉 lockfile 与 node_modules，强制 pnpm 重新解析
    （改过依赖 spec 后必须这样做，否则 pnpm 只认 lockfile 会说 "Already up to date"）。
    """
    lines = []
    if force_rebuild:
        rc0, out0 = rebuild_profile(cfg)
        lines.append("强制重建 profile（删 lockfile + node_modules）：rc=%s" % rc0)
        if out0:
            lines.append(out0[-400:])

    changed, why = ensure_pnpm_layout(cfg)
    if changed:
        lines.append("pnpm 布局：%s" % why)

    rows, made, bad = ensure_link_junctions(cfg)
    if made:
        lines.append("链接：新建/修正 %d 个" % made)
    for r in rows:
        lines.append("  · %s" % r)

    rc, out = run_dsh(cfg, ["plugin", "--profile", cfg["profile"], "install"])
    lines.append("dsh plugin install rc=%s" % rc)

    # install 之后再补一次，防止 pnpm 或 DSH 动过 node_modules
    rows2, made2, bad2 = ensure_link_junctions(cfg)
    if made2 or bad2:
        lines.append("复检链接：新建 %d，失败 %d" % (made2, bad2))
        for r in rows2:
            lines.append("  · %s" % r)
    if out:
        lines.append(out[-800:])
    return rc, "\n".join(lines)


def update_link(cfg, plugin):
    """本地链接插件：下载新版到 本地目录 -> 改依赖 -> 重建链接 -> pnpm install"""
    name = plugin["name"]
    latest, err = latest_version(name, plugin.get("private"))
    if not latest:
        return 1, "无法确定最新版本（%s）" % err

    local_root = cfg.get("localRoot") or ""
    dest_dir = os.path.join(local_root, "%s-%s" % (name, latest))
    tgz = os.path.join(local_root, "%s-%s.tgz" % (name, latest))

    lines = []
    if os.path.isdir(dest_dir) and os.path.isfile(os.path.join(dest_dir, "package.json")):
        lines.append("本地目录已存在 %s，跳过下载" % dest_dir)
    else:
        ok, info = download_tarball(name, latest, tgz)
        if not ok:
            return 1, "下载失败：%s" % info
        lines.append("已下载 %s" % tgz)
        try:
            extract_tarball(tgz, dest_dir)
            lines.append("已解压到 %s" % dest_dir)
        except Exception as e:
            return 1, "解压失败：%s: %s" % (type(e).__name__, e)
        try:
            os.remove(tgz)
            lines.append("已删除安装包 %s" % os.path.basename(tgz))
        except OSError:
            pass

    spec = "link:%s" % dest_dir.replace("\\", "/")
    if not set_profile_dep(cfg, name, spec):
        return 1, "写入 profile/package.json 失败"
    lines.append("依赖已改为 %s" % spec)

    rc, out = run_profile_install(cfg, force_rebuild=True)
    lines.append(out)

    # 复核实际链接指向
    real = os.path.join(profile_dir(cfg), "node_modules", name)
    target = _read_junction_target(real)
    lines.append("链接实际指向：%s" % (target or "（读不到）"))
    return rc, "\n".join(lines)


def _probe_ranges(url, timeout=25):
    """探一下支不支持分段 → (最终地址, 总字节数, 是否支持 Range)"""
    req = urllib.request.Request(url, headers={"user-agent": APP_NAME,
                                               "Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            final = r.geturl() or url
            cr = r.headers.get("Content-Range") or ""
            total = 0
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length"):
                total = int(r.headers["Content-Length"])
            return final, total, bool(m)
    except Exception:
        return url, 0, False


def _fetch_range(url, start, end, part_path, timeout=180):
    """下一段；失败重试 3 次。"""
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={
                "user-agent": APP_NAME, "Range": "bytes=%d-%d" % (start, end)})
            with urllib.request.urlopen(req, timeout=timeout) as r, \
                    open(part_path, "wb") as f:
                shutil.copyfileobj(r, f)
            if os.path.getsize(part_path) == end - start + 1:
                return True
        except Exception:
            pass
        time.sleep(1.5 * (attempt + 1))
    return False


def download_file_parallel(url, dest, threads=8, min_size=4 * 1024 * 1024,
                           progress=None):
    """分段多线程下载（GitHub release 单连接只有几十 KB/s，8 线程能到几 MB/s）。

    返回 (ok, 说明)；不支持 Range 或文件太小会返回 (False, 原因)，调用方再退回单连接。
    """
    final, total, ranged = _probe_ranges(url)
    if not ranged or total <= 0:
        return False, "不支持分段下载"
    if total < min_size:
        return False, "文件太小（%.1f MB），不值得分段" % (total / 1048576.0)
    if os.path.isfile(dest) and os.path.getsize(dest) == total:
        return True, "已存在同样大小的文件，跳过下载"

    threads = max(2, min(threads, 16))
    chunk = total // threads + 1
    parts = []
    results = {}

    def worker(idx, s, e):
        p = "%s.part%d" % (dest, idx)
        parts.append(p)
        results[idx] = _fetch_range(final, s, e, p)

    ts = []
    for i in range(threads):
        s = i * chunk
        e = min(total - 1, s + chunk - 1)
        if s > e:
            break
        t = threading.Thread(target=worker, args=(i, s, e), daemon=True)
        t.start()
        ts.append(t)
    for t in ts:
        t.join()

    bad = [i for i, ok in results.items() if not ok]
    if bad:
        for p in parts:
            try:
                os.remove(p)
            except OSError:
                pass
        return False, "有 %d 个分片没下全" % len(bad)

    tmp = dest + ".part"
    try:
        with open(tmp, "wb") as out:
            for i in sorted(results):
                p = "%s.part%d" % (dest, i)
                with open(p, "rb") as f:
                    shutil.copyfileobj(f, out)
        os.replace(tmp, dest)
    finally:
        for p in parts:
            try:
                os.remove(p)
            except OSError:
                pass

    if os.path.getsize(dest) != total:
        return False, "拼起来大小不对（%d ≠ %d）" % (os.path.getsize(dest), total)
    return True, dest


def download_file(url, dest, timeout=600):
    """下载到本地文件 → (ok, 说明)

    先试 8 线程分段（GitHub release 单连接约 100KB/s，分段能到几 MB/s），
    不支持 Range 或文件很小时退回单连接；单连接失败最多重试 3 次。
    """
    ok, why = download_file_parallel(url, dest)
    if ok:
        return True, why
    tmp = dest + ".part"
    err = ""
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"user-agent": APP_NAME})
            with urllib.request.urlopen(req, timeout=timeout) as r, \
                    open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            os.replace(tmp, dest)
            return True, dest
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, e)
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
    try:
        if os.path.isfile(tmp):
            os.remove(tmp)
    except OSError:
        pass
    return False, err


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_checksum(checksum_url, filename, local_path):
    """拿 release 的 SHA256SUMS.txt 对一下 → (True/False/None, 说明)"""
    if not checksum_url:
        return None, "发布页没有 SHA256SUMS.txt，跳过校验"
    text = None
    last = ""
    for attempt in range(3):
        try:
            req = urllib.request.Request(checksum_url,
                                         headers={"user-agent": APP_NAME})
            with urllib.request.urlopen(req, timeout=30) as r:
                text = r.read().decode("utf-8", "replace")
            break
        except Exception as e:
            last = type(e).__name__
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
    if text is None:
        return None, "取校验文件失败（%s），跳过校验" % last
    want = ""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            want = parts[0].lower()
            break
    if not want:
        return None, "校验文件里没有 %s，跳过校验" % filename
    got = sha256_of(local_path)
    return got == want, ("SHA256 一致" if got == want
                         else "SHA256 不一致：%s != %s" % (got, want))


def pick_link_asset(assets, name, version):
    """链接类插件（link: 安装）能用的安装包：优先 .tgz，其次 .zip。"""
    def pick(exts):
        cands = [a for a in assets if a["name"].lower().endswith(exts)]
        pref = [a for a in cands if a["name"].lower().startswith(name.lower())]
        exact = [a for a in pref if version and version in a["name"]]
        for group in (exact, pref, cands):
            if group:
                return group[0]
        return None
    return pick((".tgz", ".tar.gz")) or pick((".zip",))


def _extract_archive(path, dest):
    """把 .zip / .tgz / .tar.gz 解到 dest。"""
    os.makedirs(dest, exist_ok=True)
    low = path.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            z.extractall(dest)
    else:
        with tarfile.open(path, "r:*") as t:
            t.extractall(dest)


def _package_root(dest):
    """压缩包里真正的那层（含 package.json）；只有唯一子目录时钻进去。"""
    if os.path.isfile(os.path.join(dest, "package.json")):
        return dest
    try:
        subs = [d for d in os.listdir(dest) if os.path.isdir(os.path.join(dest, d))]
    except OSError:
        return dest
    subs = [d for d in subs if not d.startswith(".")]
    if len(subs) == 1:
        inner = os.path.join(dest, subs[0])
        if os.path.isfile(os.path.join(inner, "package.json")):
            return inner
    return dest


def _walk_files(root):
    out = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git")]
        for fn in filenames:
            out.add(os.path.relpath(os.path.join(dirpath, fn), root).replace("\\", "/"))
    return out


def _prune_backups(cur, keep=2):
    """同一个插件只留最近 keep 份 .bak-*，免得每次更新堆一个目录。"""
    cur = cur.rstrip("\\/")
    parent = os.path.dirname(cur)
    base = os.path.basename(cur) + ".bak-"
    try:
        olds = sorted((os.path.join(parent, d) for d in os.listdir(parent)
                       if d.startswith(base)), reverse=True)
    except OSError:
        return 0
    removed = 0
    for p in olds[keep:]:
        try:
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
        except OSError:
            pass
    return removed


def update_github_link(cfg, plugin):
    """链接类插件（link: 目录）用 GitHub 发布包更新。

    做法：下载 → 解压到临时目录 → 备份现有目录 → 覆盖 → 把「本地独有的文件」原样放回。
    本地独有文件指的是新包里没有、你目录里有的东西（比如 bili-whale 的 whale-diary.md、
    自己加的 verify 脚本），不这么做一次更新就把它们冲掉了。
    目录名里带旧版本号（如 local/dsh-orb-0.2.0）时，新版本落到同级的 <前缀><新版本>，
    再改 link 目标 —— 这样旧目录天然就是回滚点。
    """
    name = plugin["name"]
    target = plugin.get("best")
    asset = plugin.get("githubAsset")
    lines = []
    if not target:
        return 1, "没有可用的目标版本"
    if not asset:
        return 1, "GitHub %s 没有可用的安装包" % target

    cur = plugin.get("linkPath") or ""
    if not cur or not os.path.isdir(cur):
        return 1, "找不到当前插件目录：%s" % (cur or "（未知）")

    cache_dir = os.path.join(profile_dir(cfg), ".plugin-tarballs")
    os.makedirs(cache_dir, exist_ok=True)
    pkg = os.path.join(cache_dir, asset["name"])
    ok, info = download_file(asset["url"], pkg)
    if not ok:
        return 1, "下载 %s 失败：%s" % (asset["url"], info)
    lines.append("已下载 %s（%.1f MB）" % (pkg, os.path.getsize(pkg) / 1048576.0))

    good, why = verify_checksum(plugin.get("githubChecksumUrl"), asset["name"], pkg)
    lines.append("校验：%s" % why)
    if good is False:
        try:
            os.remove(pkg)
        except OSError:
            pass
        return 1, "\n".join(lines + ["安装包校验失败，已删除"])

    stage = os.path.join(tempfile.gettempdir(), "dsh-link-%s-%d" % (name.replace("/", "_"), os.getpid()))
    try:
        if os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)
        _extract_archive(pkg, stage)
        root = _package_root(stage)
        pj = os.path.join(root, "package.json")
        try:
            meta = json.load(open(pj, encoding="utf-8"))
        except Exception as e:
            return 1, "\n".join(lines + ["包里没有可用的 package.json：%s" % e])
        newver = str(meta.get("version") or "")
        if newver and newver != target:
            lines.append("注意：包内版本 %s 与发布版本 %s 不一致" % (newver, target))
        if meta.get("name") and meta.get("name") != name:
            return 1, "\n".join(lines + ["包名不符：%s ≠ %s" % (meta.get("name"), name)])

        # 备份 + 记录本地独有文件
        base = os.path.basename(cur.rstrip("\\/"))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = cur.rstrip("\\/") + ".bak-%s" % stamp
        shutil.copytree(cur, backup)
        lines.append("已备份 %s" % backup)
        _prune_backups(cur, keep=2)

        old_files = _walk_files(cur)
        new_files = _walk_files(root)
        local_only = sorted(old_files - new_files)

        # 目录名里带旧版本号 → 新版本另开一个同级目录
        parent = os.path.dirname(cur.rstrip("\\/"))
        m = re.match(r"^(.*?)(\d+\.\d+\.\d+)$", base)
        dest = cur
        if m and m.group(2) == plugin.get("version"):
            dest = os.path.join(parent, m.group(1) + target)
            lines.append("新版本装到 %s（旧目录留作回滚）" % dest)
            if os.path.isdir(dest):
                shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(root, dest)
        else:
            shutil.copytree(root, cur, dirs_exist_ok=True)
            lines.append("已覆盖 %s" % cur)

        restored = 0
        for rel in local_only:
            src = os.path.join(backup, rel)
            dst = os.path.join(dest, rel)
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                restored += 1
            except OSError:
                pass
        if local_only:
            lines.append("保留本地独有文件 %d 个（%s）" % (restored, "、".join(local_only[:5])))

        # 换 link 目标
        if dest != cur:
            if not set_profile_dep(cfg, name, "link:" + dest.replace("\\", "/")):
                return 1, "\n".join(lines + ["写入 link 依赖失败"])
            lines.append("link 已指向 %s" % dest)
            rc, out = run_profile_install(cfg)
            lines.append("install rc=%s" % rc)
        now = ""
        try:
            now = str(json.load(open(os.path.join(dest, "package.json"), encoding="utf-8")).get("version") or "")
        except Exception:
            pass
        lines.append("更新后版本：%s" % (now or "?"))
        if now != target:
            return 1, "\n".join(lines)
        return 0, "\n".join(lines)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def update_github(cfg, plugin):
    """GitHub 发布的新版：下载官方 .tgz → 以 file: 依赖写进 profile。

    profile 里写 "file:<tgz>" 后，pnpm 会把 tarball 解成 node_modules 下的真实目录，
    不是 junction / 软链接，满足桌面端「真实目录安装」的要求；
    也不再受 npm 是否已发布影响。
    """
    name = plugin["name"]
    target = plugin.get("best")
    asset = plugin.get("githubAsset")
    lines = []
    if not target:
        return 1, "没有可用的目标版本"
    if not asset:
        return 1, "GitHub %s 没有 .tgz 安装包，无法更新" % target

    cache_dir = os.path.join(profile_dir(cfg), ".plugin-tarballs")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError as e:
        return 1, "创建缓存目录失败：%s" % e
    tgz = os.path.join(cache_dir, asset["name"])

    ok, info = download_file(asset["url"], tgz)
    if not ok:
        return 1, "下载 %s 失败：%s" % (asset["url"], info)
    lines.append("已下载 %s（%.1f MB）" % (tgz, os.path.getsize(tgz) / 1048576.0))

    good, why = verify_checksum(plugin.get("githubChecksumUrl"), asset["name"], tgz)
    lines.append("校验：%s" % why)
    if good is False:
        try:
            os.remove(tgz)
        except OSError:
            pass
        return 1, "\n".join(lines + ["安装包校验失败，已删除"])

    spec = "file:" + tgz.replace("\\", "/")
    if not set_profile_dep(cfg, name, spec):
        return 1, "写入 %s 失败" % profile_pkg_path(cfg)
    lines.append("依赖已改为 %s" % spec)

    rc, out = run_profile_install(cfg)
    now = installed_version(cfg, name)
    lines.append("install rc=%s，实际版本：%s" % (rc, now or "?"))

    if now != target:
        lines.append("版本未达预期，清理 lockfile + node_modules 后重建...")
        rc, out2 = run_profile_install(cfg, force_rebuild=True)
        now = installed_version(cfg, name)
        lines.append("重建 rc=%s，实际版本：%s" % (rc, now or "?"))
        if out2:
            lines.append(out2[-800:])

    if now != target:
        return 1, "\n".join(lines)

    real = os.path.join(profile_dir(cfg), "node_modules", name)
    if _is_reparse_dir(real):
        lines.append("⚠ 警告：装出来的是链接而不是真实目录：%s" % real)
    if out:
        lines.append(out[-800:])
    # 只保留当前版本的 tgz，旧版本删掉省空间（profile 已经不指向它们）
    try:
        for f in os.listdir(cache_dir):
            low = f.lower()
            if low.startswith(name.lower() + "-") and low.endswith(".tgz") \
                    and f != asset["name"]:
                os.remove(os.path.join(cache_dir, f))
    except OSError:
        pass

    lines.append("✔ 已安装 %s %s（GitHub 发布，真实目录）" % (name, target))
    return 0, "\n".join(lines)


def update_plugin(cfg, plugin):
    if plugin.get("source") == "github":
        if plugin["kind"] == "link":
            return update_github_link(cfg, plugin)
        return update_github(cfg, plugin)
    if plugin["kind"] == "link":
        return update_link(cfg, plugin)
    return update_npm(cfg, plugin)


# --------------------------------------------------------------------------
# 开机自启
# --------------------------------------------------------------------------
def _self_command(extra_args):
    if getattr(sys, "frozen", False):
        return '"%s" %s' % (sys.executable, " ".join(extra_args))
    return '"%s" "%s" %s' % (sys.executable, os.path.abspath(__file__),
                             " ".join(extra_args))


def autostart_installed():
    return os.path.isfile(AUTOSTART_BAT)


def install_autostart():
    lines = [
        "@echo off",
        "rem DSH plugin auto-updater - startup entry (generated automatically)",
        "rem Runs ONE update check at logon, then exits. Not a resident process.",
        _self_command(["--worker-detached"]),
        "",
    ]
    os.makedirs(STARTUP_DIR, exist_ok=True)
    with open(AUTOSTART_BAT, "w", encoding="ascii", newline="") as f:
        f.write("\r\n".join(lines))


def remove_autostart():
    try:
        os.remove(AUTOSTART_BAT)
    except Exception:
        pass


def _clean_pyi_env(base_env=None):
    """返回清掉所有 PyInstaller _PYI_* / _MEI* 环境变量与父 _MEIPASS PATH 的干净环境字典。
    所有脱离拉起的子进程（--worker、DeepSeek Harness.exe、NSIS 安装器等）都必须使用它，
    防止父工具箱退出删掉 _MEI 目录后，子进程或下游任意 PyInstaller exe 报 Failed to load Python DLL。
    """
    src = os.environ if base_env is None else base_env
    env = {k: v for k, v in src.items()
           if not k.upper().startswith(("_PYI_", "_MEI"))}
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and "PATH" in env:
        norm_mei = os.path.normcase(os.path.normpath(meipass))
        parts = [p for p in env["PATH"].split(os.pathsep)
                 if os.path.normcase(os.path.normpath(p)) != norm_mei]
        env["PATH"] = os.pathsep.join(parts)
    return env


def spawn_detached(extra_args):
    if getattr(sys, "frozen", False):
        cmd = [sys.executable] + extra_args
    else:
        cmd = [sys.executable, os.path.abspath(__file__)] + extra_args
    subprocess.Popen(cmd, env=_clean_pyi_env(), creationflags=CREATE_DETACHED | CREATE_NO_WINDOW,
                     close_fds=True, cwd=PORTABLE, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --------------------------------------------------------------------------
# 开机一次性检查
# --------------------------------------------------------------------------
def _clean_stale_locks(cfg, quiet=True):
    """清掉 dsh 的 atomic-write 僵尸锁。

    锁文件（`<profile>/package.json.lock`）里存的是持有者 PID。进程被强杀 / 崩溃后
    文件不会自己消失，之后**所有** `dsh plugin ...` 都会
    `timed out waiting for the writer lock` —— 自动更新失败就是这么来的。
    """
    killed = []
    try:
        prof = profile_dir(cfg)
        if not os.path.isdir(prof):
            return killed
        for name in os.listdir(prof):
            if not name.endswith(".lock"):
                continue
            p = os.path.join(prof, name)
            try:
                pid = int((open(p, encoding="utf-8", errors="replace").read() or "").strip() or 0)
            except Exception:
                pid = 0
            if pid <= 0:
                continue
            alive = True
            try:
                r = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid],
                                   capture_output=True, text=True, timeout=15,
                                   encoding="utf-8", errors="replace",
                                   creationflags=CREATE_NO_WINDOW)
                alive = str(pid) in (r.stdout or "")
            except Exception:
                alive = True          # 判断不了就别动
            if alive:
                continue
            try:
                os.remove(p)
                killed.append((name, pid))
                if not quiet:
                    print("  ✔ 清掉僵尸锁 %s（PID %d 已不存在）" % (name, pid))
            except OSError:
                pass
    except Exception:
        pass
    return killed


def _ask_close_dsh_and_update(outdated_or_n, timeout_sec=90, preview=False):
    """dsh 在跑、又有更新时弹窗问一句 → True=现在关掉 DSH 并更新。
    90 秒没人点就当作"稍后"（返回 False），不把开机流程卡死。

    优先弹出与主界面统一画风的现代 pywebview 置顶卡片弹窗（显示具体插件更新清单与倒计时条）；
    若图形环境不可用则自动无缝回退到 Windows 原生 MessageBoxTimeoutW。
    """
    n_outdated = outdated_or_n if isinstance(outdated_or_n, int) else len(outdated_or_n or [])
    try:
        import dsh_gui
        return bool(dsh_gui.launch_update_prompt(
            sys.modules[__name__], outdated_or_n, timeout_sec=timeout_sec, preview=preview))
    except Exception as e:
        log_auto("现代更新弹窗启动失败（%s），回退系统弹窗" % e)

    try:
        import ctypes
        u32 = ctypes.windll.user32
        MB_YESNO = 0x04
        MB_ICONQUESTION = 0x20
        MB_TOPMOST = 0x00040000
        MB_SETFOREGROUND = 0x00010000
        IDYES = 6
        title = "DSH 工具箱 · 发现插件更新"
        msg = ("发现 %d 个 DSH 插件可更新。\n\n"
               "但 DSH 正在运行，替换插件文件前必须先关掉它"
               "（否则会报 EPERM、可能把插件装成半截）。\n\n"
               "要现在关闭 DSH 并更新吗？\n"
               "  · 是 → 关闭 DSH、更新插件（更新完将自动体检并重开 DSH）\n"
               "  · 否 → 这次跳过，下次开机再问" % n_outdated)
        flags = MB_YESNO | MB_ICONQUESTION | MB_TOPMOST | MB_SETFOREGROUND

        # ── 置顶 owner 窗口（STATIC 是系统预定义类，不用注册）──
        WS_EX_TOPMOST = 0x00000008
        WS_EX_TOOLWINDOW = 0x00000080
        hwnd_owner = None
        try:
            u32.CreateWindowExW.restype = ctypes.c_void_p
            u32.CreateWindowExW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                            ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            hwnd_owner = u32.CreateWindowExW(
                WS_EX_TOPMOST | WS_EX_TOOLWINDOW, "STATIC", "dsh-update-prompt",
                0, 0, 0, 1, 1, None, None, None, None)
        except Exception:
            hwnd_owner = None

        try:
            u32.MessageBoxTimeoutW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                               ctypes.c_wchar_p, ctypes.c_uint,
                                               ctypes.c_ushort, ctypes.c_uint]
            u32.MessageBoxTimeoutW.restype = ctypes.c_int
            r = u32.MessageBoxTimeoutW(hwnd_owner, msg, title, flags, 0, 90000)
        except Exception:
            u32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                        ctypes.c_wchar_p, ctypes.c_uint]
            u32.MessageBoxW.restype = ctypes.c_int
            r = u32.MessageBoxW(hwnd_owner, msg, title, flags)
        if hwnd_owner:
            try:
                u32.DestroyWindow(ctypes.c_void_p(hwnd_owner))
            except Exception:
                pass
        return r == IDYES
    except Exception as e:
        log_auto("弹窗失败（%s）⇒ 按跳过处理" % e)
        return False


def _kill_dsh_for_update():
    """用户点了「是」才走到这里：关掉 DSH 好让插件文件能替换。"""
    try:
        subprocess.run('taskkill /IM "DeepSeek Harness.exe" /F /T', shell=True,
                       capture_output=True, timeout=60,
                       creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        log_auto("关闭 dsh 失败：%s" % e)


# --------------------------------------------------------------------------
# runtime（内置 pnpm/python）完整性：DSH 升级失败后最常见后遗症
#
# DSH 官方升级器自我升级失败（error32，DSH 自启占着安装目录），
# 之后 resources/runtime 只建了空壳，pnpm.mjs 没了 →
# `dsh plugin update` 全部 MODULE_NOT_FOUND，7 个插件「改了版本却装不上」。
# 而 `--version` 不需要 pnpm，所以常规 CLI 探测看不出问题。
# --------------------------------------------------------------------------
_RUNTIME_PNPM_REL = os.path.join(
    "primary-runtime", "dependencies", "pnpm", "bin", "pnpm.mjs")
_RUNTIME_BACKUP = ""


def runtime_probe(cfg):
    """检查 DSH runtime 是否完整 → (ok, info)。不改文件。"""
    root = _dsh_install_dir(cfg) or (cfg.get("dshDir") or "")
    rt = os.path.join(root, "resources", "runtime")
    pnpm = os.path.join(rt, _RUNTIME_PNPM_REL)
    if os.path.isfile(pnpm):
        return True, "runtime 完整（pnpm 在位）"
    # 兼容 0.2.x 老结构（没有 primary-runtime 那层）
    old = os.path.join(rt, "dependencies", "pnpm", "bin", "pnpm.mjs")
    if os.path.isfile(old):
        return True, "runtime 完整（0.2.x 结构）"
    n = 0
    for _r, _d, fs in os.walk(rt):
        n += len(fs)
    return False, "runtime 缺失/空壳（%d 文件，pnpm 不在）" % n


def runtime_restore(cfg, quiet=False):
    """从用户配置的 runtimeBackupDir 备份目录恢复 runtime → (ok, msg)。"""
    root = _dsh_install_dir(cfg) or (cfg.get("dshDir") or "")
    rt = os.path.join(root, "resources", "runtime")
    src = (cfg.get("runtimeBackupDir") or _RUNTIME_BACKUP or "").strip()
    if not src or not os.path.isdir(src):
        return False, "未配置有效的 runtimeBackupDir 备份目录（建议重新运行官方安装包修复 Runtime）"
    ok, info = runtime_probe(cfg)
    if ok:
        return True, "无需恢复：" + info
    try:
        if dsh_running():
            return False, "DSH 正在运行，先退出再恢复 runtime"
        # 老结构的 dependencies 挪进 primary-runtime/（0.3.0 CLI 要这层）
        need_layer = (os.path.isdir(os.path.join(rt, "dependencies"))
                      and not os.path.isdir(os.path.join(rt, "primary-runtime")))
        if need_layer:
            os.makedirs(os.path.join(rt, "primary-runtime"), exist_ok=True)
            for item in os.listdir(rt):
                if item == "primary-runtime":
                    continue
                s = os.path.join(rt, item)
                d = os.path.join(rt, "primary-runtime", item)
                if not os.path.exists(d):
                    shutil.move(s, d)
        else:
            # 完全空的壳：把备份内容复制进 runtime/primary-runtime/
            dst = os.path.join(rt, "primary-runtime")
            os.makedirs(dst, exist_ok=True)
            for item in os.listdir(src):
                s = os.path.join(src, item)
                d = os.path.join(dst, item)
                if os.path.isdir(s):
                    shutil.copytree(s, d, dirs_exist_ok=True)
                elif os.path.isfile(s):
                    shutil.copy2(s, d)
    except OSError as e:
        return False, "恢复失败：%s" % e
    # app/runtime junction（解包版 CLI 用）——建不了也不算失败，封版不需要它
    junction_note = ""
    app_rt = os.path.join(root, "resources", "app", "runtime")
    if os.path.isdir(os.path.join(root, "resources", "app")):
        try:
            if not os.path.exists(app_rt):
                subprocess.run(["cmd", "/c", "mklink", "/J", app_rt, rt],
                               capture_output=True, timeout=30,
                               creationflags=CREATE_NO_WINDOW)
                junction_note = "（已建 app/runtime 链接）"
        except OSError:
            pass
    ok2, info2 = runtime_probe(cfg)
    if not ok2:
        return False, "恢复后仍不完整：" + info2
    msg = "runtime 已恢复（pnpm 在位）%s" % junction_note
    if not quiet:
        print("     ✔ " + msg)
    return True, msg


def pending_upgrade_conflict(cfg):
    """检测「pending 有客户端安装包 + DSH 在跑」→ 返回说明文字或 None。

    这种状态下 DSH 官方升级器会 error32（占目录）反复失败，
    并可能留下空壳 runtime，导致后续所有插件更新 MODULE_NOT_FOUND。
    """
    updater = os.path.join(os.environ.get("LOCALAPPDATA", ""),
                           "@deepseek-aidsh-desktop-updater", "pending")
    if not os.path.isdir(updater):
        return None
    installers = [f for f in os.listdir(updater)
                  if f.lower().endswith(".exe") and "harness" in f.lower()]
    if not installers or not dsh_running():
        return None
    return "待装安装包 %s，但 DSH 正在运行 ⇒ 官方升级会 error32，请先完全退出 DSH" % installers[0]


def run_worker():
    cfg = load_config()
    if not cfg.get("enabled"):
        log_auto("跳过：自动更新已关闭")
        return 0

    # 先清僵尸锁：不然这次更新会卡在 "timed out waiting for the writer lock"
    for name, pid in _clean_stale_locks(cfg):
        log_auto("清掉僵尸锁 %s（PID %d 已不存在）" % (name, pid))

    # 顺手修「dsh 用一阵子就起不来」：启动认证 Cookie 堆积（不受 minGap 限制）
    auto_cookie_clean(cfg)

    # DSH 官方升级失败后会留下空壳 runtime →
    # 所有 `dsh plugin update` 都 MODULE_NOT_FOUND。开机就先补上，别等更新失败才发现。
    try:
        rt_ok, rt_info = runtime_probe(cfg)
        if not rt_ok:
            log_auto("runtime 异常：%s ⇒ 尝试从 本地目录备份恢复" % rt_info)
            rok, rmsg = runtime_restore(cfg, quiet=True)
            log_auto("  runtime 恢复：%s %s" % ("✔" if rok else "✘", rmsg))
    except Exception as e:
        log_auto("  runtime 检查异常：%s: %s" % (type(e).__name__, e))
    # 升级器冲突预警：pending 有包 + DSH 在跑 = 下次官方升级必 error32
    conflict = pending_upgrade_conflict(cfg)
    if conflict:
        log_auto("⚠ " + conflict)

    st = load_state()
    gap = int(cfg.get("minGapMinutes") or 20) * 60
    if st.get("lastCheckAt") and (time.time() - st["lastCheckAt"]) < gap:
        log_auto("跳过：距上次检查不足 %s 分钟" % cfg.get("minGapMinutes"))
        return 0

    log_auto("开机检查：扫描已装插件...")
    changed, why = ensure_pnpm_layout(cfg)
    if changed:
        log_auto("  pnpm 布局：%s" % why)
    results = check_all(cfg)

    broken = [r for r in results if r.get("needsRepair")]
    if broken:
        log_auto("发现 %d 个插件链接失效，尝试修复：%s"
                 % (len(broken), "、".join(r["name"] for r in broken)))
        rc, out = run_profile_install(cfg)
        log_auto("  修复 rc=%s" % rc)
        if rc != 0:
            log_auto("  " + out.replace("\n", " ")[:300])
        results = check_all(cfg)

    outdated = [r for r in results if r.get("outdated")]
    log_auto("共 %d 个插件，%d 个有新版本" % (len(results), len(outdated)))

    # dsh 在跑时替换插件文件会 EPERM（踩过）
    # 以前只写一行日志就放弃，用户根本不知道有更新（"开机检测后没动静"）。
    # 现在弹窗问一句：要不要关掉 DSH 现在更新？
    skip_updates = bool(outdated) and dsh_running()
    if skip_updates:
        log_auto("检测到 %d 个可更新，但 dsh 正在运行 ⇒ 弹窗询问" % len(outdated))
        if _ask_close_dsh_and_update(outdated):
            log_auto("用户选择立即更新 ⇒ 关闭 dsh")
            _kill_dsh_for_update()
            time.sleep(2)
            skip_updates = False
        else:
            log_auto("用户选择稍后更新（或弹窗超时）⇒ 这次跳过")

    for r in results:
        log_auto("  %-22s %-10s -> %-10s %s" % (r["name"], r["version"],
                                                r.get("best") or r.get("latest") or "—",
                                                r["status"]))

    for r in ([] if skip_updates else outdated):
        log_auto("更新 %s：%s -> %s（%s）..." % (r["name"], r["version"],
                                                r.get("best"), r.get("source")))
        rc, out = update_plugin(cfg, r)
        log_auto("  %s" % ("完成" if rc == 0 else "失败 rc=%s" % rc))
        if rc != 0 and out:
            log_auto("  " + out.replace("\n", " ")[:300])
    drifted = [r for r in results if r.get("drifted") and not r.get("outdated")
               and r.get("github") == r["version"] and r.get("githubAsset")]
    for r in ([] if skip_updates else drifted):
        log_auto("同步 %s 的 profile 记录：%s ..." % (r["name"], r["version"]))
        r2 = dict(r)
        r2["best"] = r["version"]
        r2["source"] = "github"
        rc, out = update_plugin(cfg, r2)
        log_auto("  %s" % ("完成" if rc == 0 else "失败 rc=%s" % rc))
        if rc != 0 and out:
            log_auto("  " + out.replace("\n", " ")[:300])


    results = check_all(cfg)
    remember(cfg, results)
    changed = [r for r in results if r.get("outdated")]
    done = (len(outdated) - len(changed)) + len(drifted)
    if skip_updates:
        save_state({"lastResult": "有 %d 个新版本，但 dsh 正在运行，未更新" % len(outdated)})
        return 0

    save_state({"lastResult": ("已更新 %d 个插件（已自动收尾）" % done
                               if outdated else "全部已是最新")})
    if done:
        log_auto("更新完成 %d 个 ⇒ 执行更新后收尾" % done)
        import contextlib
        import io as _io
        buf = _io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                _post_update_pipeline(cfg, done)
        except Exception as e:
            log_auto("收尾异常：%s: %s" % (type(e).__name__, e))
        for line in buf.getvalue().splitlines():
            if line.strip():
                log_auto("  " + line.rstrip())
    return 0


# --------------------------------------------------------------------------
# dsh 启动认证 Cookie（修「用一阵子就起不来」）
# --------------------------------------------------------------------------
def dsh_cookie_dbs():
    """dsh 桌面端所有 Cookie 数据库（主库 + 各 Partition 库）。"""
    found = []
    main = os.path.join(DSH_DESKTOP_DATA, "Network", "Cookies")
    if os.path.isfile(main):
        found.append(main)
    parts = os.path.join(DSH_DESKTOP_DATA, "Partitions")
    if os.path.isdir(parts):
        try:
            names = sorted(os.listdir(parts))
        except Exception:
            names = []
        for name in names:
            p = os.path.join(parts, name, "Network", "Cookies")
            if os.path.isfile(p):
                found.append(p)
    return found


AUTH_COOKIE_SQL = ("SELECT COUNT(*) FROM cookies "
                   "WHERE host_key='127.0.0.1' AND name LIKE 'dsh-auth-%'")
AUTH_COOKIE_DEL = ("DELETE FROM cookies "
                   "WHERE host_key='127.0.0.1' AND name LIKE 'dsh-auth-%'")


def count_auth_cookies(db, timeout=0.3):
    """该库里 127.0.0.1 的 dsh-auth-* 条数；读不到（被占用/表不存在）返回 None。"""
    # Chromium/Electron 在 Windows 独占锁库时 open() 立即抛 PermissionError（<0.1ms），
    # 避免 sqlite3 逐库干等 300ms 超时拖慢启动 1.5 秒。
    try:
        with open(db, "rb") as _probe:
            _probe.read(16)
    except OSError:
        return None
    con = None
    try:
        con = sqlite3.connect(db, timeout=timeout)
        row = con.execute(AUTH_COOKIE_SQL).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def auth_cookie_stats():
    """→ ([(db, 条数或 None)], 合计条数)"""
    rows = []
    total = 0
    for db in dsh_cookie_dbs():
        n = count_auth_cookies(db)
        rows.append((db, n))
        if n:
            total += n
    return rows, total


def dsh_running():
    try:
        p = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq DeepSeek Harness.exe", "/NH"],
            capture_output=True, text=True, errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=10)
        return "DeepSeek Harness.exe" in (p.stdout or "")
    except Exception:
        return False


def dsh_running_guard(doing="更新插件", offer_close=False):
    """dsh 桌面端在跑时不能替换插件文件：pnpm 会 EPERM，把插件装成半截。

    实测 09:01：开机自动更新时 dsh 还开着，dsh-our-free-model
    只被塞进一个 vendor 目录、没有 package.json，插件直接从列表里消失
    （pnpm 报 ERR_PNPM_EPERM importPackage），而且之后每次 install 都卡在同一个目录。

    offer_close=True：既然更新完会自动把 DSH 开回来（autoStartDsh），
    那"先关掉"这一步也能代劳 —— 问一句就关，省得用户自己找托盘图标。
    """
    if not dsh_running():
        return False
    print("")
    print("  ⚠ DeepSeek Harness 正在运行，不能%s。" % doing)
    print("    它会把 node_modules 里的文件锁住，pnpm 更新时会报 EPERM，")
    print("    并留下半个插件（就是这么把 dsh-our-free-model 装坏的）。")

    cfg = load_config()
    if not offer_close:
        print("    请先完全退出 dsh（窗口关掉 + 托盘图标右键退出），再回来执行。")
        return True

    if not cfg.get("autoStartDsh", True):
        # 自动开没开，就别擅自关 —— 否则用户会突然发现 DSH 没了
        print("    请先完全退出 dsh（窗口关掉 + 托盘图标右键退出），再回来执行。")
        print("    （想让它自动关+自动开：菜单 [11] → 2 把「自动打开 DSH」打开）")
        return True

    print("")
    print("    现在关掉 DSH 并继续吗？（更新完会自动帮你打开）")
    print("    ⚠ 正在生成的那一轮会被中断，其余会话内容都已落盘。")
    try:
        ans = input("    (y/N) ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        ans = "n"
    if ans != "y":
        print("    已取消，什么都没动。")
        return True

    print("")
    print("  正在关闭 DSH ...")
    _kill_dsh_for_update()
    # taskkill 返回 ≠ 进程已退干净，等文件锁释放（最多 10 秒）
    for _ in range(20):
        if not dsh_running():
            break
        time.sleep(0.5)
    if dsh_running():
        print("  ✘ 10 秒内没能关掉 DSH（可能卡在退出确认）⇒ 请手动退出后再试。")
        return True
    time.sleep(1)          # 再给文件锁一点点时间
    print("  ✔ DSH 已关闭，继续。")
    return False


def clean_auth_cookies():
    """删掉堆积的认证 Cookie → (删掉条数, [(db, 删前, 删后)], 错误说明)"""
    removed = 0
    rows = []
    err = ""
    for db in dsh_cookie_dbs():
        con = None
        try:
            con = sqlite3.connect(db, timeout=5)
            before = int(con.execute(AUTH_COOKIE_SQL).fetchone()[0])
            if before:
                con.execute(AUTH_COOKIE_DEL)
                con.commit()
            after = int(con.execute(AUTH_COOKIE_SQL).fetchone()[0])
            removed += before - after
            rows.append((db, before, after))
        except Exception as e:
            if not err:
                err = "%s: %s" % (type(e).__name__, e)
            rows.append((db, -1, -1))
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
    return removed, rows, err


def _short_path(p, keep=56):
    return p if len(p) <= keep else "..." + p[-(keep - 3):]


def action_cookie_clean():
    print("")
    print("  ── 修复 dsh 起不来（清理启动认证 Cookie）──")
    print("  症状：双击 dsh 闪退 / 无反应，崩溃日志里是")
    print("        Error: desktop welcome: Web authentication failed")
    print("  原因：宿主每次启动都随机换端口，认证 Cookie 名带端口哈希，")
    print("        于是每启动一次就多一条 127.0.0.1 的 dsh-auth-*，")
    print("        30 天不过期、从不回收。攒到 70 多条时 Cookie 请求头超过")
    print("        Node 默认 16KB 头上限，宿主回 431 → 桌面端判定认证失败；")
    print("        而且每次失败还会再加一条，于是永久卡死。")
    print("  处理：删掉这些一次性凭证即可，不影响账号登录。")
    print("")

    dbs = dsh_cookie_dbs()
    if not dbs:
        print("  没找到 dsh 桌面端的 Cookie 数据库：")
        print("    %s" % DSH_DESKTOP_DATA)
        print("  （dsh 从没启动过，或者装在别的位置？）")
        return 1

    rows, total = auth_cookie_stats()
    unreadable = [db for db, n in rows if n is None]
    print("  当前堆积情况：")
    for db, n in rows:
        print("    %-7s %s" % ("读不到" if n is None else "%d 条" % n, _short_path(db)))
    print("    " + "-" * 58)
    print("    合计 %d 条（到 %d 条建议清理，70 条以上必炸）" % (total, COOKIE_WARN_COUNT))

    if total == 0:
        print("")
        if unreadable:
            print("  ⚠ 数据库读不到 —— 多半是 dsh 正在运行、把文件锁住了。")
            print("    请完全退出 dsh（窗口关掉 + 托盘图标右键退出）后重试。")
            return 1
        print("  ✔ 没有堆积，无需清理。")
        return 0

    if dsh_running():
        print("")
        print("  ⚠ DeepSeek Harness 正在运行。请先完全退出")
        print("    （窗口关掉 + 托盘图标右键退出），再回来执行。")
        return 1

    removed, rows2, err = clean_auth_cookies()
    print("")
    for db, before, after in rows2:
        if before < 0:
            print("    ✗ 清理失败：%s" % _short_path(db))
        elif before == 0:
            print("    · 无需清理：%s" % _short_path(db))
        else:
            print("    ✔ 清理 %d 条（原 %d 条）：%s"
                  % (before - after, before, _short_path(db)))
    if err:
        print("")
        print("  错误：%s" % err)
        print("  提示 database is locked 说明 dsh 还开着，退出后重试。")
        return 1

    print("")
    print("  共清理 %d 条。现在双击 dsh 应该能正常启动了。" % removed)
    log_manual("清理 dsh 启动认证 Cookie：%d 条" % removed)
    return 0


def auto_cookie_clean(cfg):
    """开机检查时顺手清一次（只在 DSH 没运行、且超过阈值时动手）。"""
    if not cfg.get("autoCookieClean", True):
        return 0
    try:
        _rows, total = auth_cookie_stats()
        if total < COOKIE_WARN_COUNT:
            return 0
        if dsh_running():
            log_auto("认证 Cookie 已 %d 条，但 dsh 正在运行，本次跳过清理" % total)
            return 0
        removed, _rows2, err = clean_auth_cookies()
        if err:
            log_auto("认证 Cookie 清理失败（%d 条）：%s" % (total, err))
            return 0
        log_auto("认证 Cookie 已堆积 %d 条（会让 dsh 起不来），已自动清理 %d 条"
                 % (total, removed))
        return removed
    except Exception as e:
        log_auto("认证 Cookie 检查异常：%s: %s" % (type(e).__name__, e))
        return 0


# --------------------------------------------------------------------------
# 本地语音识别（whisper.cpp，给 dsh-video-storyboard 的台词转写用）
# --------------------------------------------------------------------------
ASR_PORT = 8123
ASR_UPSTREAM_PORT = 8124


def asr_dir(cfg=None):
    cfg = cfg or load_config()
    return os.path.join(dsh_home(cfg), "tools", "whisper")


def _is_local_port_listening(port):
    """Win32 GetExtendedTcpTable 毫秒级探测本地监听端口（<1ms），避免连接未开端口干等 1.5s。"""
    if os.name != "nt":
        return True
    try:
        import socket
        import struct
        iphlpapi = ctypes.windll.iphlpapi
        size = ctypes.c_ulong(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 0, 0)
        if size.value == 0:
            return True
        buf = (ctypes.c_ubyte * size.value)()
        if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 0, 0) != 0:
            return True
        num = struct.unpack_from("<I", buf, 0)[0]
        for i in range(num):
            _st, _la, lport, _ra, _rp = struct.unpack_from("<5I", buf, 4 + i * 20)
            if socket.ntohs(lport & 0xFFFF) == port:
                return True
        return False
    except Exception:
        return True


def asr_health():
    """服务在跑就返回 health 字典，否则 None。"""
    if not _is_local_port_listening(ASR_PORT):
        return None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/health" % ASR_PORT, timeout=0.8) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _listening_pids(port):
    pids = set()
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, timeout=8, errors="replace",
                             creationflags=CREATE_NO_WINDOW).stdout
    except Exception:
        return pids
    suffix = ":%d" % port
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" \
                and parts[1].endswith(suffix) and parts[3].upper() == "LISTENING":
            try:
                pids.add(int(parts[4]))
            except ValueError:
                pass
    return pids


def asr_stop():
    """结束 ASR 服务：先按端口找进程（/T 连子进程一起），再兜底清 whisper-server。"""
    pids = _listening_pids(ASR_PORT) | _listening_pids(ASR_UPSTREAM_PORT)
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
    try:
        subprocess.run(["taskkill", "/IM", "whisper-server.exe", "/T", "/F"],
                       capture_output=True, timeout=15,
                       creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass
    return sorted(pids)


def _node_exe():
    # 优先用户自己装的 node（和 start-asr.cmd 里写的一致），再退到 PATH 上的
    for c in (os.path.join(USER_HOME, "nodejs", "node.exe"), shutil.which("node")):
        if c and os.path.isfile(c):
            return c
    return None


# ── 本地语音识别那套文件的补丁（）────────────────────────────────
# 三个坑都是实测踩出来的，重装 / 插件更新后可能回退，所以做成幂等补丁：
#   ① start-asr.cmd 是 UTF-8 无 BOM + LF ⇒ cmd 按 GBK 解析中文行会把命令拆断
#      （'~dp0asr-proxy.mjs" 不是内部或外部命令），node 压根不跑 ⇒ 永远连不上。
#   ② asr-proxy.mjs 的 /health 无条件 200 ⇒ 按需拉起后一探就"就绪"，模型还在
#      加载，第一次转写必失败；也没有 /shutdown，插件只能按端口杀。
#   ③ asr.json 没有 manage ⇒ 服务只能常驻（whisper-medium 吃 1.7GB）。
ASR_CMD_ASCII = r'''@echo off
chcp 65001 >nul
cd /d "%~dp0"
title DSH ASR (whisper.cpp) - close this window to stop

set "NODE=%USERPROFILE%\nodejs\node.exe"
if not exist "%NODE%" (
  for /f "delims=" %%i in ('where node 2^>nul') do if not defined FOUND_NODE set "FOUND_NODE=%%i"
  if defined FOUND_NODE set "NODE=%FOUND_NODE%"
)
if not exist "%NODE%" (
  echo [ERROR] node not found: %NODE%
  pause
  exit /b 1
)

echo ============================================
echo   Local ASR service for dsh-video-storyboard
echo ============================================
echo   endpoint : http://127.0.0.1:8123/v1/audio/transcriptions
echo   model    : models\ggml-medium.bin  (about 1.5 GB, 2 GB RAM)
echo.
echo   Keep this window open while you use it.
echo   First start takes 40-90 s to load the model.
echo.

"%NODE%" "%~dp0asr-proxy.mjs"

echo.
echo [stopped] service exited.
pause
'''

ASR_SPAWN_OLD = """    cwd: HERE,
    stdio: 'ignore',
    windowsHide: true,
  });"""

ASR_SPAWN_NEW = """    cwd: HERE,
    stdio: 'ignore',
    // ⚠️ 实测：windowsHide: true 在"无控制台父进程"里会让 whisper-server
    //   创建失败 —— spawn 返回成功、但进程立刻没了，连 exit/error 事件都不给，
    //   于是 /health 永远 502、转写永远失败。改成 false 后一次就通了。
    windowsHide: false,
  });"""

ASR_PROXY_OLD = """const server = http.createServer((req, res) => {
  if (req.method === 'GET' && (req.url === '/' || req.url === '/health')) {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true, upstream: '127.0.0.1:' + UP_PORT, model: path.basename(MODEL) }));
    return;
  }"""

ASR_PROXY_NEW = """/**
 * 上游（whisper-server）到底起来了没有。
 * 以前 /health 无条件 200 —— 插件按需拉起后一探就"就绪"，
 * 可模型还在加载（1.5G 要 90~130 秒）⇒ 第一次转写必然失败。
 */
function probeUpstream(timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port: UP_PORT, path: '/health', timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on('error', () => resolve(false));
    req.on('timeout', () => { req.destroy(); resolve(false); });
  });
}

const server = http.createServer(async (req, res) => {
  if (req.method === 'GET' && (req.url === '/' || req.url === '/health')) {
    const up = await probeUpstream();
    res.writeHead(up ? 200 : 503, { 'content-type': 'application/json' });
    res.end(JSON.stringify({
      ok: up, upstream: '127.0.0.1:' + UP_PORT, model: path.basename(MODEL),
      starting: !up,
    }));
    return;
  }
  // 插件空闲会自动 POST /shutdown：优雅退出比按端口杀可靠，顺手带走 whisper-server
  if (req.method === 'POST' && req.url === '/shutdown') {
    console.log('[asr] 收到 /shutdown，退出（连 whisper-server 一起收）');
    try { child?.kill(); } catch { /* ignore */ }
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{"ok":true}');
    setTimeout(() => process.exit(0), 150);
    return;
  }"""


def ensure_asr_files(cfg=None, quiet=False):
    """修好本地语音识别那套文件 → 返回修了什么（空列表 = 本来就对）"""
    cfg = cfg or load_config()
    folder = asr_dir(cfg)
    if not os.path.isdir(folder):
        return []
    notes = []
    stamp = time.strftime("%Y%m%d-%H%M%S")

    # ① start-asr.cmd：cmd 只认 ASCII + CRLF
    cmd = os.path.join(folder, "start-asr.cmd")
    if os.path.isfile(cmd):
        try:
            raw = open(cmd, "rb").read()
            if (not all(c < 128 for c in raw)) or (b"\r\n" not in raw):
                shutil.copy2(cmd, cmd + ".bak-" + stamp)
                with open(cmd, "wb") as f:
                    f.write(ASR_CMD_ASCII.replace("\n", "\r\n").encode("ascii"))
                notes.append("start-asr.cmd 重写成 ASCII+CRLF（原来 cmd 解析不了，node 没跑起来）")
        except OSError as e:
            notes.append("start-asr.cmd 修复失败：%s" % e)

    # ② asr-proxy.mjs：/health 探上游 + /shutdown
    proxy = os.path.join(folder, "asr-proxy.mjs")
    if os.path.isfile(proxy):
        try:
            t = open(proxy, encoding="utf-8", errors="replace").read()
            orig = t
            bits = []
            if "probeUpstream" not in t and ASR_PROXY_OLD in t:
                t = t.replace(ASR_PROXY_OLD, ASR_PROXY_NEW, 1)
                bits.append("「/health 探上游 + /shutdown」")
            if "windowsHide: false" not in t and ASR_SPAWN_OLD in t:
                t = t.replace(ASR_SPAWN_OLD, ASR_SPAWN_NEW, 1)
                bits.append("「windowsHide 改 false」")
            if bits:
                shutil.copy2(proxy, proxy + ".bak-" + stamp)
                open(proxy, "w", encoding="utf-8", newline="").write(t)
                notes.append("asr-proxy.mjs 补上 " + "、".join(bits))
            elif t == orig and "probeUpstream" not in t:
                notes.append("asr-proxy.mjs 锚点没命中（可能改版了），没动")
        except OSError as e:
            notes.append("asr-proxy.mjs 修复失败：%s" % e)

    # ③ asr.json：manage（按需启动 + 空闲自动关）
    aj = os.path.join(dsh_home(cfg), "asr.json")
    node = _node_exe()
    if node and os.path.isfile(aj):
        try:
            conf = _read_json(aj, {})
            if isinstance(conf, dict) and not conf.get("manage"):
                conf["manage"] = {
                    "start": [node, proxy],
                    "waitMs": 180000,
                    "idleMs": 300000,
                }
                _write_json(aj, conf)
                notes.append("asr.json 加上 manage（按需启动，空闲 5 分钟自动关）")
        except OSError as e:
            notes.append("asr.json 修复失败：%s" % e)

    if notes and not quiet:
        pass      # 调用方自己打印
    return notes


def action_asr_toggle():
    cfg = load_config()
    folder = asr_dir(cfg)
    cmd = os.path.join(folder, "start-asr.cmd")
    h = asr_health()
    print("")
    if h:
        print("  本地语音识别正在运行：模型 %s · 端口 %d" % (h.get("model") or "?", ASR_PORT))
        print("  （它就是那个开着的小窗口，关窗口也会停）")
        ans = input("  要停掉吗？(y/N) ").strip().lower()
        if ans == "y":
            pids = asr_stop()
            print("  已停止%s" % ("（结束进程 %s）" % ", ".join(map(str, pids)) if pids else ""))
        return
    # ⚠️ 以前**优先**直接 Popen node，结果代理活不久 ——
    #   Popen 默认继承父进程的 stdout/stderr 句柄，工具箱一退出，父控制台关掉，
    #   node 下次 console.log 就 EPIPE 退出（连带着 process.on('exit') 把
    #   whisper-server 也杀了）⇒ 用户看到「已启动」，过一会儿再查就是"连不上"。
    #   现在**优先走 start-asr.cmd**：它自己开一个独立控制台窗口，句柄归它自己，
    #   工具箱退出不影响；窗口开着=服务在跑，关掉=停（跟设计意图一致）。
    # ⭐ 启动前先把那套文件修好（编码 / 端点 / 按需启动）——
    #   三个坑都会让"启动了但其实跑不起来"，修完再起才有意义。
    try:
        fixed = ensure_asr_files(cfg)
    except Exception as e:
        fixed = []
        print("  自检补丁出错（不影响启动）：%s" % e)
    if fixed:
        print("  启动前先修了几处：")
        for x in fixed:
            print("    · " + x)
        print("")

    proxy = os.path.join(folder, "asr-proxy.mjs")
    node = _node_exe()
    started = None
    log_path = os.path.join(folder, "asr.log")
    # ⚠️ 定案（踩了一整轮才理清）：
    #   ① 直接 Popen node 会继承父进程的 stdout 句柄 —— 工具箱一退出、父控制台关掉，
    #      node 下次 console.log 就 EPIPE 崩掉（它的 process.on('exit') 顺手把
    #      whisper-server 也杀了）⇒ 用户看到"已启动"，过一会儿再查就是"连不上"。
    #   ② 走 start-asr.cmd 才是对的路：它自己开独立控制台，句柄归自己。
    #      但那个脚本原来是 **UTF-8 + LF** 编码，cmd 按 GBK 解析中文行会把命令拆断
    #      （`'~dp0asr-proxy.mjs"' 不是内部或外部命令`），node 压根没跑起来 ——
    #      已重写成 **纯 ASCII + CRLF**，实测双击/脚本启动都正常。
    #   所以：**cmd 优先**，node 只作兜底（并把输出重定向到 asr.log，避免 EPIPE）。
    if os.path.isfile(cmd):
        try:
            os.startfile(cmd)  # noqa: S606 - 用户自己的启动脚本，独立窗口
            started = "cmd"
        except Exception as e:
            print("  启动脚本失败（%s: %s），改试直接跑 node…" % (type(e).__name__, e))
    if started is None and node and os.path.isfile(proxy):
        try:
            logf = open(log_path, "wb")
            # ⚠️ 必须用 CREATE_NO_WINDOW（不是 CREATE_NEW_CONSOLE）：
            #   实测 CREATE_NEW_CONSOLE + 无窗口的父进程组合下，proxy 里的
            #   spawn(whisper-server) 会"成功返回但进程立刻消失"（连 exit 事件都没有），
            #   换成 CREATE_NO_WINDOW 后一次就通（8124 起来、1.7GB、/health 200）。
            subprocess.Popen([node, proxy], cwd=folder, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            logf.close()          # 父进程放手，子进程仍持有写端
            started = "node"
        except Exception as e:
            print("  直接跑 node 也失败：%s: %s" % (type(e).__name__, e))
    if started is None:
        print("  没找到 %s 或 node" % cmd)
        print("  先装 whisper 那一套（见 ~/.dsh/tools/whisper/README.txt）")
        return
    print("  已启动。首次要等模型加载（约 40~90 秒），之后每次转写一两秒。")
    print("  没有黑窗口是正常的（日志在 %s）—— 状态看菜单首页那一行，" % log_path)
    print("  停服务：再按一次 [11]。")


# --------------------------------------------------------------------------
# DSH 版本兼容检查 / 精确版本豁免
# --------------------------------------------------------------------------
SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.\-]+))?")


def _semver_key(v):
    """把 0.2.2-rc.1 变成可比较的键；语义版本规则：同一核心版本下，预发布 < 正式版。"""
    m = SEMVER_RE.match(str(v).strip())
    if not m:
        return None
    core = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    pre = m.group(4)
    if not pre:
        return (core, 1, ())
    parts = []
    for x in pre.split("."):
        parts.append((0, int(x), "") if x.isdigit() else (1, 0, x))
    return (core, 0, tuple(parts))


def _range_satisfied(expr, runtime):
    """判断 runtime 是否满足 engines.dsh 这类简单范围；复杂语法返回 None（不猜）。"""
    rk = _semver_key(runtime)
    if rk is None:
        return None
    for alt in str(expr or "").split("||"):
        clauses = re.findall(
            r"(>=|<=|>|<|=|\^|~)?\s*(v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?)",
            alt.strip())
        if not clauses:
            return None
        ok = True
        for op, val in clauses:
            vk = _semver_key(val)
            if vk is None:
                return None
            if op in ("", "^", "~"):
                ok = ok and rk >= vk
            elif op == ">=":
                ok = ok and rk >= vk
            elif op == ">":
                ok = ok and rk > vk
            elif op == "<=":
                ok = ok and rk <= vk
            elif op == "<":
                ok = ok and rk < vk
            elif op == "=":
                ok = ok and rk == vk
            else:
                return None
        if ok:
            return True
    return False


def dsh_runtime_version(cfg):
    rc, out = run_dsh(cfg, ["--version"], timeout=90)
    m = SEMVER_RE.search(out or "")
    return m.group(0).lstrip("v") if m else ""


def version_exemptions(cfg):
    rc, out = run_dsh(cfg, ["plugin", "--profile", cfg.get("profile", "desktop"),
                            "version-exemptions"], timeout=90)
    s = out or ""
    i = s.find("{")
    if i < 0:
        return {}
    try:
        ex = json.loads(s[i:s.rfind("}") + 1])
        return ex if isinstance(ex, dict) else {}
    except Exception:
        return {}


def scan_compat(cfg, save=True):
    """扫描所有已装插件的 engines.dsh，找出被宿主跳过的那些。"""
    runtime = dsh_runtime_version(cfg)
    ex = version_exemptions(cfg) if runtime else {}
    base = os.path.join(profile_dir(cfg), "node_modules")
    prof = _read_json(profile_pkg_path(cfg), {})
    rows = []
    for name in sorted((prof.get("dependencies") or {}).keys()):
        p = _read_json(os.path.join(base, name, "package.json"), None)
        if not isinstance(p, dict):
            continue
        rng = str((p.get("engines") or {}).get("dsh") or "").strip()
        if not rng:
            continue
        sat = _range_satisfied(rng, runtime)
        key = "%s@%s" % (name, p.get("version") or "?")
        rows.append({
            "name": name,
            "version": p.get("version") or "?",
            "range": rng,
            "state": "ok" if sat else ("unknown" if sat is None else "incompatible"),
            "exempted": runtime in (ex.get(key) or []),
        })
    result = {"runtime": runtime, "at": now_str(),
              "bad": [r for r in rows if r["state"] == "incompatible"],
              "unknown": [r for r in rows if r["state"] == "unknown"],
              "count": len(rows)}
    if save:
        try:
            save_state({"compat": result})
        except Exception:
            pass
    return result


def compat_row_state(cfg):
    """profile 里那条 dsh-ops-compat 覆盖行的状态（省 token 模式的反面）。"""
    path = os.path.join(profile_dir(cfg), "cordis.patch.yml")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return {"present": False, "enabled": False}
    m = re.search(r"^- id:\s*dsh-ops-compat\s*$([\s\S]*?)(?=^- id:|\Z)",
                  text, re.M)
    if not m:
        return {"present": False, "enabled": False}
    block = m.group(1)
    disabled = re.search(r"^\s*disabled:\s*true\s*$", block, re.M | re.I)
    return {"present": True, "enabled": not disabled}


def cleanup_exemptions(cfg, runtime=None):
    """撤掉已经没用的版本豁免 → 被清理的 (pkg@ver, runtime) 列表。

    失效的三种情况：
      · 插件已更新（本机实际版本 ≠ 豁免里记的版本）
      · 新版插件的 engines.dsh 已经覆盖当前宿主（真的兼容了，不需要豁免）
      · 豁免里记的宿主版本 ≠ 当前宿主（DSH 升版后旧豁免不会再生效，只是残留）
    """
    runtime = runtime or dsh_runtime_version(cfg)
    if not runtime:
        return []
    ex = version_exemptions(cfg)
    base = os.path.join(profile_dir(cfg), "node_modules")
    removed = []
    for key, runtimes in ex.items():
        name, sep, ver = key.rpartition("@")
        if not sep or not name:
            continue
        p = _read_json(os.path.join(base, name, "package.json"), None)
        actual = (p or {}).get("version") or ""
        rng = str(((p or {}).get("engines") or {}).get("dsh") or "")
        now_ok = bool(rng and _range_satisfied(rng, runtime))
        for rv in (runtimes or []):
            if not rv:
                continue
            stale = (not p) or (actual != ver) or now_ok or (rv != runtime)
            if not stale:
                continue
            rc, out = run_dsh(cfg, ["plugin", "--profile", cfg.get("profile", "desktop"),
                                    "revoke-version", key, "--dsh-version", rv],
                              timeout=180)
            if rc == 0:
                removed.append((key, rv))
    return removed


def action_compat_fix():
    cfg = load_config()
    print("")
    print("  正在检查宿主版本与插件兼容声明...")
    raw_runtime = dsh_runtime_version(cfg)
    # 先清掉已经没用的旧豁免（插件更新 / DSH 升版 / 新版已兼容）
    cleaned = cleanup_exemptions(cfg, raw_runtime)
    if cleaned:
        print("  已清理 %d 条失效豁免：" % len(cleaned))
        for key, rv in cleaned:
            print("    %s · DSH %s" % (key, rv))
    r = scan_compat(cfg)
    runtime = r["runtime"]
    if not runtime:
        print("  读不到 DSH 版本（检查 config.json 的 dshDir）")
        return
    print("  当前 DSH : %s" % runtime)
    print("  带 engines.dsh 声明的插件：%d 个" % r["count"])
    cs = compat_row_state(cfg)
    if cs["present"]:
        print("  省 token 模式 : %s" % ("关闭（兼容模式行已开启，官方工具可见）"
                                    if cs["enabled"] else "开启（兼容模式行被禁用）"))
    print(THIN)
    if not r["bad"] and not r["unknown"]:
        print("  ✔ 全部兼容，版本豁免已回到干净状态。")
        if cs["present"] and cs["enabled"]:
            print("  注：兼容模式行是另一回事（解决官方 read 被拦截），与插件版本无关；")
            print("      想恢复省 token 就删掉 cordis.patch.yml 里的 dsh-ops-compat 三行并重启 DSH。")
        return
    for item in r["bad"]:
        flag = "已豁免" if item["exempted"] else "⚠ 会被宿主跳过"
        print("  %-34s %-9s %s" % (item["name"], item["version"], flag))
        print("      声明范围：%s" % item["range"])
    for item in r["unknown"]:
        print("  %-34s %-9s 无法判断（%s）" % (item["name"], item["version"], item["range"]))
    todo = [i for i in r["bad"] if not i["exempted"]]
    if not todo:
        print("\n  不兼容的都已豁免，无需操作。")
        return
    print(THIN)
    print("  DSH 的原话：放行可能崩溃或丢数据。豁免只对「这个插件版本 + 这个 DSH 版本」有效，")
    print("  DSH 一升版就要重新授予；撤销用 revoke-version。")
    ans = input("\n  要为上面 %d 个插件授予豁免吗？(y/N) " % len(todo)).strip().lower()
    if ans != "y":
        print("  已取消。")
        return
    for item in todo:
        pkg = "%s@%s" % (item["name"], item["version"])
        rc, out = run_dsh(cfg, ["plugin", "--profile", cfg.get("profile", "desktop"),
                                "allow-version", pkg, "--dsh-version", runtime,
                                "--accept-risk"], timeout=180)
        tail = " ".join((out or "").splitlines()[-1:])
        print("  %s → rc=%s %s" % (pkg, rc, tail[:100]))
    r2 = scan_compat(cfg)
    left = [i for i in r2["bad"] if not i["exempted"]]
    print("\n  结果：%s" % ("全部已放行 ✔" if not left
                            else "仍有 %d 个未放行：%s" % (len(left),
                                                    "、".join(i["name"] for i in left))))
    print("  重启 DSH 后生效。")
    print("  以后插件更新或 DSH 升版，再按一次 [12] 会自动撤掉失效豁免、只保留需要的。")


# --------------------------------------------------------------------------
def _find_node():
    """找一个能跑 session_repair.mjs 的 node.exe"""
    for p in (os.path.join(USER_HOME, "nodejs", "node.exe"),
              shutil.which("node") or "",
              os.path.join(os.environ.get("ProgramFiles") or "", "nodejs", "node.exe")):
        if p and os.path.isfile(p):
            return p
    return ""


def _session_repair_script():
    """打包后在 _MEIPASS，开发时在 src 目录"""
    for p in (os.path.join(RES, "session_repair.mjs"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "session_repair.mjs")):
        if os.path.isfile(p):
            return p
    return ""


def _run_session_repair(node, script, mode, target, timeout=600):
    p = subprocess.run([node, script, mode, target], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=CREATE_NO_WINDOW)
    out = []
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def action_auto_after_update():
    """更新完的自动收尾开关（体检 / 自动开 DSH）"""
    cfg = load_config()
    a = bool(cfg.get("postUpdateHealth", True))
    b = bool(cfg.get("autoStartDsh", True))
    print("")
    print("  更新插件后的自动收尾")
    print(THIN)
    print("    ① 自动体检（补丁丢了自动重打）  %s" % ("开" if a else "关"))
    print("    ② 自动打开 DSH                  %s" % ("开" if b else "关"))
    print(THIN)
    print("  [1] 两个都开（推荐）")
    print("  [2] 只体检，不自动开 DSH")
    print("  [3] 两个都关（回到旧行为：只提示，自己重启）")
    print("  [0] 不改")
    ans = input("\n  选择：").strip()
    if ans == "1":
        cfg["postUpdateHealth"], cfg["autoStartDsh"] = True, True
    elif ans == "2":
        cfg["postUpdateHealth"], cfg["autoStartDsh"] = True, False
    elif ans == "3":
        cfg["postUpdateHealth"], cfg["autoStartDsh"] = False, False
    else:
        print("  没改。")
        return
    save_config(cfg)
    print("  已保存：体检 %s · 自动开 DSH %s"
          % ("开" if cfg["postUpdateHealth"] else "关",
             "开" if cfg["autoStartDsh"] else "关"))


def action_session_health():
    """扫描所有会话里「缺 id 的消息」并修复。

    两次事故：往 agent inbox 投递消息时手写了裸对象（不带 id/role），
    DSH 回放会话会抛 "lacks an identified message"，整个会话打不开。
    这里能扫出来并补回 id（配对规则：spliced → 其后第一个 user/message 用同一个 uuid）。
    """
    node = _find_node()
    script = _session_repair_script()
    if not node:
        print("  ✘ 找不到 node.exe（这个功能靠 Node 解压多帧 zstd，Python 没有 zstd 库）")
        print("     装一个 Node，或把 node 加进 PATH 再来")
        return
    if not script:
        print("  ✘ 找不到 session_repair.mjs（打包时没带上？）")
        return
    cfg = load_config()
    root = os.path.join(dsh_home(cfg), "sessions")
    if not os.path.isdir(root):
        print("  ✘ 没有 sessions 目录：%s" % root)
        return
    print("  正在扫描会话（每个会话都要解压多帧 zstd，会话多时会慢一会儿）...")
    try:
        rows = _run_session_repair(node, script, "scan", root)
    except subprocess.TimeoutExpired:
        print("  ✘ 扫描超时（会话太多？）")
        return
    except Exception as e:
        print("  ✘ 扫描失败：%s: %s" % (type(e).__name__, e))
        return
    bad = [r for r in rows if r.get("bad")]
    err = [r for r in rows if r.get("error")]
    print("  扫描 %d 个会话：有问题 %d 个，读取失败 %d 个" % (len(rows), len(bad), len(err)))
    for r in bad:
        name = os.path.basename(os.path.dirname(r["file"]))
        print("    ⚠ %d 处缺 id：%s" % (r.get("bad", 0), name[:34]))
    for r in err:
        name = os.path.basename(os.path.dirname(r["file"]))
        print("    ✘ 读不了：%s（%s）" % (name[:34], str(r.get("error"))[:50]))
    if not bad:
        print("  ✔ 全部健康 —— 没有会导致「历史加载失败」的坏消息。")
        return
    print("")
    print("  这些会话现在打开会报「is corrupt / lacks an identified message」。")
    ans = input("  要修复吗？（会先备份成 .bak-时间戳）(y/N) ").strip().lower()
    if ans != "y":
        print("  已取消。")
        return
    ok = 0
    for r in bad:
        name = os.path.basename(os.path.dirname(r["file"]))
        try:
            res = _run_session_repair(node, script, "fix", r["file"], timeout=300)
            j = res[-1] if res else {"error": "没有输出"}
        except Exception as e:
            j = {"error": "%s: %s" % (type(e).__name__, e)}
        if j.get("error"):
            print("    ✘ %s：%s" % (name[:34], str(j["error"])[:60]))
        else:
            ok += 1
            print("    ✔ 修好 %d 处：%s" % (j.get("fixed", 0), name[:34]))
    print("")
    print("  修好 %d/%d 个。**重启 DSH** 之后再打开那些会话。" % (ok, len(bad)))


# 控制台
# --------------------------------------------------------------------------
SEP = "=" * 68
THIN = "-" * 68


def _status_of(cfg, name):
    return (load_state().get("plugins") or {}).get(name) or {}


def render_status():
    cfg = load_config()
    st = load_state()
    plugins = discover_plugins(cfg)
    cache = st.get("plugins") or {}

    print("")
    print(SEP)
    print("               DSH 工具箱")
    print("  插件更新 / 修复 / 本地语音识别 · 纯本地运行")
    print(SEP)
    print("  自动更新       : %s" % ("已开启" if cfg.get("enabled") else "已关闭"))
    print("  开机自启项     : %s" % ("已安装" if autostart_installed() else "未安装"))
    print("  触发方式       : 开机（登录）时检查一次，无常驻进程")
    _spec = find_dsh_spec(cfg)
    print("  DSH 安装目录   : %s  [%s]" % (cfg.get("dshDir"),
                                        ("正常（%s CLI）" % _spec[0]) if _spec else "未找到"))
    print("  最近检查       : %s" % (st.get("lastCheckIso") or "（还没检查过）"))
    _crows, _ctotal = auth_cookie_stats()
    _cunread = sum(1 for _db, _n in _crows if _n is None)
    if _ctotal >= COOKIE_WARN_COUNT:
        _ck = "%d 条  ⚠ 偏多，建议用 [9] 清理" % _ctotal
    elif _ctotal:
        _ck = "%d 条 · 正常" % _ctotal
    elif _cunread:
        _ck = "（dsh 运行中，读不到）"
    else:
        _ck = "0 条 · 正常"
    print("  启动认证 Cookie : %s" % _ck)
    _pending = [n for n, c in cache.items() if (c or {}).get("outdated")]
    if _pending:
        _ph = "（dsh 运行中，退出后才能更新）" if dsh_running() else "（选 [4] 更新）"
        print("  待更新         : %d 个 %s" % (len(_pending), _ph))
    _asrh = asr_health()
    if _asrh:
        _asr = "运行中 · %s" % (_asrh.get("model") or "whisper")
    elif os.path.isfile(os.path.join(asr_dir(cfg), "start-asr.cmd")):
        _asr = "未启动（选 [10] 开）"
    else:
        _asr = "未安装"
    print("  本地语音识别   : %s" % _asr)
    _compat = (st.get("compat") or {})
    _crt = _compat.get("runtime") or ""
    if not _crt:
        _cmsg = "未检查（选 [11]）"
    else:
        _bad = _compat.get("bad") or []
        _nbad = len([i for i in _bad if not i.get("exempted")])
        if _nbad:
            _cmsg = "%s · ⚠ %d 个不兼容（选 [11]）" % (_crt, _nbad)
        elif _bad:
            _cmsg = "%s · %d 个已豁免" % (_crt, len(_bad))
        else:
            _cmsg = "%s · 全部兼容 ✔" % _crt
    print("  宿主版本兼容   : %s" % _cmsg)
    print(THIN)
    print("  %-22s %-9s %-9s %-10s %s" % ("插件", "已装", "最新", "来源", "状态"))
    print(THIN)
    for p in plugins:
        c = cache.get(p["name"]) or {}
        if p["kind"] == "link":
            kind = "本地链接" if p.get("linked", True) else "本地链接✗"
        elif str(p.get("spec") or "").startswith("file:"):
            kind = "GitHub包"
        else:
            kind = "npm"
        print("  %-22s %-9s %-9s %-10s %s" % (
            p["name"], p["version"], c.get("best") or c.get("latest") or "—", kind,
            c.get("status") or "未检查"))
    if not plugins:
        print("  （没发现插件，检查 config.json 的 profile / dshHome）")
    print(THIN)
    gh_rows = [(p["name"], c.get("github"), c.get("best") or c.get("latest"))
               for p in plugins
               for c in [cache.get(p["name"]) or {}]
               if c.get("github")]
    for name, gh, npmv in gh_rows:
        flag = "" if _ver_tuple(gh) <= _ver_tuple(npmv or "0.0.0") else "  ← 比 npm 新"
        print("  GitHub  %-16s tag %-9s (npm %s)%s" % (name, gh, npmv or "—", flag))
    if gh_rows:
        print(THIN)
    print("  [1] 开启自动更新（开机检查一次）")
    print("  [2] 关闭自动更新")
    print("  [3] 检查全部插件（只查不更）")
    print("  [4] 检查并更新全部")
    print("  [5] 修复 profile（pnpm 布局 + 本地插件 junction 链接）")
    print("  [7] 查看自动更新日志（最近 25 条）")
    print("  [8] 打开常用目录（程序文件夹 / 开机自启文件夹）")
    print("  [9] 修复 dsh 起不来（清理堆积的启动认证 Cookie，不影响账号登录）")
    print("  [10] 本地语音识别开关（Whisper ASR）")
    print("  [11] 升级后处理（版本豁免 / 自动收尾开关 / 恢复 runtime）")
    print("  [12] 会话坏消息体检（扫描并修复缺 id 会话）")
    print("  [14] 破甲状态体检（只读查看，修复请用 [16]）")
    print("  [15] 修复 DSH 更新失败（安装目录被占用 · 改名失败）")
    print("  [16] 破甲一键重装 / 修复（apply + 原子交换 + 修插话，失败自动回退）")
    print("  [0] 退出")
    print(THIN)


def action_enable():
    cfg = load_config()
    cfg["enabled"] = True
    save_config(cfg)
    install_autostart()
    print("")
    print("  ✔ 已开启自动更新。")
    print("    以后每次开机（登录）会自动检查全部插件，有新版就静默更新。")
    print("")
    print("    开机自启文件位置：")
    print("      文件夹：%s" % STARTUP_DIR)
    print("      文件名：%s" % AUTOSTART_NAME)
    print("    说明：Windows 自带的「启动」文件夹，不需要管理员权限，")
    print("          也不是常驻进程——只在开机时跑一次就退出，不消耗 AI 额度。")


def action_disable():
    cfg = load_config()
    cfg["enabled"] = False
    save_config(cfg)
    remove_autostart()
    print("")
    print("  ✔ 已关闭自动更新，开机自启项已移除。")
    print("    手动检查（菜单 [3]/[4]）仍然可用。")


def action_repair(quiet=False):
    """修复 profile：pnpm 布局 + 所有 link: 依赖的 junction。"""
    cfg = load_config()
    if not quiet:
        print("")
        print("  正在修复 profile（布局 + 本地链接）...")
    if dsh_running() and not quiet:
        print("  ⚠ dsh 正在运行：这次 install 可能因文件占用失败（EPERM）。")
        print("    如果失败，退出 dsh 后再跑一次 [5]。")
    changed, why = ensure_pnpm_layout(cfg)
    rows, made, bad = ensure_link_junctions(cfg)
    rc, out = run_dsh(cfg, ["plugin", "--profile", cfg["profile"], "install"])
    rows2, made2, bad2 = ensure_link_junctions(cfg)

    if not quiet:
        print("  · pnpm 布局：%s" % why)
        for r in rows or ["（没有 link: 依赖）"]:
            print("  · 链接 %s" % r)
        print("  · dsh plugin install rc=%s" % rc)
        if made2 or bad2:
            print("  · 复检：新建 %d，失败 %d" % (made2, bad2))
        if rc != 0 and out:
            print("    " + out.replace("\n", "\n    ")[:1200])

    after = discover_plugins(cfg)
    broken = [p["name"] for p in after
              if p["kind"] == "link" and not p.get("linked", True)]
    if not quiet:
        if broken:
            print("  ⚠ 仍有链接异常：%s" % "、".join(broken))
        else:
            print("  ✔ 修复完成，%d 个插件全部可解析。" % len(after))
    log_manual("修复 profile：布局=%s，链接新建 %d，install rc=%s，残留异常 %s"
               % (why, made + made2, rc, broken or "无"))
    return 0 if (rc == 0 and not broken) else 1


def dsh_exe(cfg):
    """桌面端主程序路径（更新完要把它拉起来）"""
    p = os.path.join(cfg.get("dshDir") or "", "DeepSeek Harness.exe")
    return p if os.path.isfile(p) else None


def start_dsh(cfg, wait=10):
    """把 DSH 拉起来 → (ok, 说明)

    以前更新完只打一句「重启 DSH 后生效」，DSH 是关着的，
    用户以为工具箱会自己开——结果得手动去点。这里补上。
    """
    exe = dsh_exe(cfg)
    if not exe:
        return False, "找不到 DeepSeek Harness.exe（config.json 的 dshDir = %s）" % (
            cfg.get("dshDir") or "（空）")
    if dsh_running():
        return True, "DSH 已经在运行，没有重复启动"
    try:
        subprocess.Popen([exe], cwd=os.path.dirname(exe), env=_clean_pyi_env(),
                         creationflags=CREATE_DETACHED, close_fds=True,
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return False, "启动失败：%s: %s" % (type(e).__name__, e)
    # Electron 起来要几秒，等一小会儿再回话（别让用户以为没开）
    deadline = time.time() + max(0, wait)
    while time.time() < deadline:
        if dsh_running():
            return True, "DSH 已启动（插件已按新代码加载）"
        time.sleep(0.5)
    return True, "已发出启动命令，但 10 秒内没看到进程（可能还在初始化，去看一眼）"


# --------------------------------------------------------------------------
# [17] dsh-purge 破甲补丁体检 / 修复
#
# 为什么单独做一个功能：
#   官方桌面端把宿主封在 resources/app.asar 里。dsh-purge 点「应用」时
#   只把补丁写进解包目录 resources\app，若 app.asar 没被挪走，Electron
#   仍然加载 app.asar —— 面板显示 N/N applied，实际跑的是原版宿主。
#   就踩了这个坑（社区 issue #281）。
#   这里只读体检识别「假成功」，修复时调用 dsh-purge 自带的 Node 函数，
#   不自己拼路径改宿主文件。
# --------------------------------------------------------------------------
_PURGE_MARK = "[dsh-purge]"
_PURGE_PROBE_REL = os.path.join(
    "dsh", "node_modules", "@deepseek-ai", "dsh-user-approval",
    "lib", "types", "index.js")


def _purge_layout(cfg):
    """返回 (dshDir, exe, resources, asar, bak, appDir, pluginDir, profileDir)。"""
    root = cfg.get("dshDir") or ""
    res = os.path.join(root, "resources")
    exe = os.path.join(root, "DeepSeek Harness.exe")
    home = dsh_home(cfg)
    prof = profile_dir(cfg)
    plugin = os.path.join(prof, "node_modules", "dsh-purge")
    return {
        "root": root, "exe": exe if os.path.isfile(exe) else None,
        "resources": res,
        "asar": os.path.join(res, "app.asar"),
        "bak": os.path.join(res, "app.asar.bak"),
        "app": os.path.join(res, "app"),
        "plugin": plugin if os.path.isfile(os.path.join(plugin, "package.json")) else None,
        "profile": prof, "home": home,
    }


def _purge_installed_version(layout):
    if not layout.get("plugin"):
        return None
    try:
        return (_read_json(os.path.join(layout["plugin"], "package.json"), {}) or {}).get("version")
    except Exception:
        return None


def _asar_has_mark(asar, rel):
    """只读解析 asar 头部，判断内部某个文件是否含 [dsh-purge] 标记。

    asar 格式：偏移 12 的 uint32 是 header JSON 长度，文件数据在 16+len-4 之后。
    只读取，不解包、不落盘。
    """
    try:
        import struct
        with open(asar, "rb") as f:
            head = f.read(16)
            if len(head) < 16:
                return None
            jlen = struct.unpack_from("<I", head, 12)[0]
            if jlen <= 0 or jlen > 64 * 1024 * 1024:
                return None
            doc = json.loads(f.read(jlen).decode("utf-8"))
            base = 16 + jlen - 4
            node = doc.get("files") or {}
            parts = [p for p in rel.replace("\\", "/").split("/") if p]
            for part in parts:
                node = (node.get(part) or {}) if isinstance(node, dict) else {}
                node = node.get("files") if isinstance(node, dict) and "files" in node else node
                if not isinstance(node, dict):
                    return None
            off = int(node.get("offset", 0))
            size = int(node.get("size", 0))
            if size <= 0 or size > 64 * 1024 * 1024:
                return None
            f.seek(base + off)
            text = f.read(size).decode("utf-8", "replace")
            return _PURGE_MARK in text
    except Exception:
        return None


def _file_has_mark(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return _PURGE_MARK in f.read()
    except Exception:
        return None


def _purge_probe(layout):
    """只读体检 → (level, rows, note)。

    level: ok / fake / not_applied / no_plugin / broken
    """
    rows = []
    rows.append(("宿主目录", layout["root"] or "（config.json 的 dshDir 为空）"))
    rows.append(("桌面 exe", layout["exe"] or "未找到"))
    rows.append(("profile", layout["profile"]))

    ver = _purge_installed_version(layout)
    rows.append(("dsh-purge", ver or "未安装"))
    if not layout["plugin"]:
        return "no_plugin", rows, "未安装 dsh-purge，先装插件再体检。"

    asar_exists = os.path.isfile(layout["asar"])
    bak_exists = os.path.isfile(layout["bak"])
    app_exists = os.path.isdir(layout["app"])
    rows.append(("app.asar", "在位（sealed）" if asar_exists else "已挪走（解包模式）"))
    rows.append(("app.asar.bak", "存在" if bak_exists else "无"))
    rows.append(("resources\\app", "存在" if app_exists else "无"))

    probe = os.path.join(layout["app"], _PURGE_PROBE_REL)
    app_marked = _file_has_mark(probe) if app_exists else None
    asar_marked = _asar_has_mark(layout["asar"], _PURGE_PROBE_REL) if asar_exists else None
    rows.append(("解包目录补丁", "有标记" if app_marked else ("无标记" if app_marked is False else "读不到")))
    rows.append(("app.asar 补丁", "有标记" if asar_marked else ("无标记" if asar_marked is False else "读不到")))

    if asar_exists and app_marked and asar_marked is False:
        return ("fake", rows,
                "假成功：补丁写进了解包目录，但 app.asar 未挪走、里面没有补丁。Electron 仍加载原版。")
    if asar_exists and app_marked:
        return ("fake", rows, "app.asar 仍在位，可能加载原版；建议修复。")
    if asar_exists:
        return ("not_applied", rows, "补丁还没写进解包目录，先在 DSH 面板点一次「应用」。")
    if not app_exists or app_marked is not True:
        return ("broken", rows, "app.asar 已挪走，但解包目录不可读或补丁标记缺失。")
    return ("ok", rows, "正常：从解包目录加载，补丁已落地。")


def _purge_js(layout, code, timeout=120):
    """调用 dsh-purge 自带的 Node 模块（stdin 传 ESM 脚本）。"""
    node = shutil.which("node")
    if not node:
        # 本机 node 可能只在 WorkBuddy 的私有目录里，兜底从 PATH 的 dsh 所在目录找
        exe = shutil.which("dsh.cmd") or shutil.which("dsh")
        if exe:
            guess = os.path.join(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(exe)))), "node.exe")
            if os.path.isfile(guess):
                node = guess
    if not node:
        return False, "找不到 node.exe（修复需要 dsh-purge 自带的 Node 模块）"
    cwd = layout["plugin"]
    env = os.environ.copy()
    env["DSH_SURFACE"] = "desktop"
    env["DSH_DESKTOP_INSTALL"] = layout["root"]
    try:
        p = subprocess.run([node, "--input-type=module", "-"], input=code,
                           cwd=cwd, capture_output=True, text=True,
                           errors="replace", env=env, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
    out = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
    if p.returncode != 0:
        return False, out[-1200:] or ("Node 退出码 %s" % p.returncode)
    return True, out[-4000:]


def action_purge_health():
    """[17] dsh-purge 破甲补丁体检 + 一键修复。"""
    cfg = load_config()
    layout = _purge_layout(cfg)
    level, rows, note = _purge_probe(layout)
    label = {"ok": "正常", "fake": "假成功", "not_applied": "未应用",
             "no_plugin": "未安装", "broken": "布局异常"}.get(level, level)

    print("")
    print("  " + "=" * 62)
    print("  dsh-purge 破甲补丁体检")
    print("  " + "=" * 62)
    for k, v in rows:
        print("  %-16s %s" % (k, v))
    print("  " + "-" * 62)
    print("  结论：%s —— %s" % (label, note))

    if level == "ok":
        print("")
        print("  无需修复。")
        log_manual("破甲体检：正常")
        return 0
    if level == "no_plugin":
        print("")
        print("  请先在 DSH 里安装 dsh-purge 插件（本工具箱不负责安装）。")
        return 1

    if level == "not_applied":
        print("")
        print("  请打开 DSH，在会话标题旁的 dsh-purge 面板点一次「应用」，")
        print("  然后完全退出 DSH，再回来跑本功能确认。")
        return 1

    # fake / broken：只给出指引，修复统一走 [19]（旧的 renameAsarAside +
    # 改 dsh.cmd 那套是按 0.2.x 写的，在 0.3.0 上会把 CLI 入口弄坏，已废弃）。
    print("")
    print("  需要修复：请完全退出 DSH（窗口 + 托盘），然后跑菜单 [16]")
    print("  「破甲一键重装 / 修复」——它会走正规 apply + 原子交换，")
    print("  并自动修好插话，失败会回退，不会让 DSH 起不来。")
    return 1


def _post_update_pipeline(cfg, updated=0, force_open=False):
    """更新完的收尾：体检（自动修）→ 拉起 DSH。

    为什么要连在一起：插件更新会把 node_modules 里的源码整份换掉，
    本地补丁（进程内投递 / 私信互斥 / 会话归组 / 额度跳过 / 表情包 / 看图）
    全部丢失，而且更新前强制要求 DSH 退出。以前跑完只留一句
    「重启 DSH 后生效」，两件事都得用户自己记着 —— 反馈要自动化。
    """
    print("")
    print(THIN)
    print("  更新后收尾%s" % ("（本次更新了 %d 个）" % updated if updated else ""))
    print(THIN)

    if cfg.get("postUpdateHealth", False):
        try:
            scan_compat(cfg, save=True)
        except Exception as e:
            print("  ✘ 兼容检查异常：%s: %s" % (type(e).__name__, e))

    print("")
    want_open = bool(cfg.get("autoStartDsh", True)) and (updated > 0 or force_open)
    if want_open:
        ok, msg = start_dsh(cfg)
        print("  %s %s" % ("✔" if ok else "✘", msg))
        if not ok:
            print("     手动开：%s" % (dsh_exe(cfg) or "（dshDir 没配对）"))
    elif cfg.get("autoStartDsh", True):
        print("  · 这次没有实际更新，不自动启动 DSH")
    else:
        print("  · 自动启动已关闭（config.json 的 autoStartDsh），记得自己开 DSH")
        print("     （不开的话，改过的插件不会加载）")


def action_check(update=False):
    cfg = load_config()
    print("")
    print("  正在检查 %d 个插件..." % len(discover_plugins(cfg)))
    results = check_all(cfg)
    remember(cfg, results)
    # 顺带刷一下宿主兼容缓存（失败不影响主流程）
    try:
        scan_compat(cfg)
    except Exception:
        pass

    print(THIN)
    for r in results:
        extra = ""
        gh = r.get("github")
        if gh and _ver_tuple(gh) > _ver_tuple(r.get("latest") or "0.0.0"):
            extra = "  [GitHub tag %s]" % gh
        print("  %-22s %-10s -> %-10s %s%s" % (r["name"], r["version"],
                                               r.get("best") or r.get("latest") or "—",
                                               r["status"], extra))
    print(THIN)

    broken = [r for r in results if r.get("needsRepair")]
    if broken:
        print("  发现 %d 个链接失效，先修复..." % len(broken))
        action_repair(quiet=False)
        results = check_all(cfg)
        remember(cfg, results)

    outdated = [r for r in results if r.get("outdated")]
    drifted = [r for r in results if r.get("drifted") and not r.get("outdated")
               and r.get("github") == r["version"] and r.get("githubAsset")]
    if not outdated and not drifted:
        print("  ✔ 全部已是最新。")
        if update:
            # [4] 是「检查并更新」的入口，用户点它就是想要「弄好并开起来」，
            #   即使没有可更新项，也顺带体检 + 确认 DSH 开着（补丁可能上次更新后丢了）。
            _post_update_pipeline(cfg, 0, force_open=True)
        return

    if not update:
        if outdated:
            print("  发现 %d 个可更新：%s" % (len(outdated),
                                            "、".join(r["name"] for r in outdated)))
        if drifted:
            print("  发现 %d 个 profile 记录待同步：%s" % (len(drifted),
                                                         "、".join(r["name"] for r in drifted)))
        print("  要更新请选 [4]。")
        return

    if dsh_running_guard("更新插件", offer_close=True):
        return

    print("  开始更新 %d 个插件..." % len(outdated))
    for r in outdated:
        print("")
        print("  ▶ %s：%s -> %s（%s）" % (r["name"], r["version"], r.get("best"),
                                        "GitHub 发布" if r.get("source") == "github" else "npm"))
        rc, out = update_plugin(cfg, r)
        if out:
            print("    " + out.replace("\n", "\n    ")[:1500])
        print("    %s" % ("✔ 完成" if rc == 0 else "✘ 失败 rc=%s" % rc))
        log_manual("%s %s -> %s rc=%s" % (r["name"], r["version"], r.get("best"), rc))

    for r in drifted:
        print("")
        print("  ↻ 同步 %s 的 profile 记录为 %s ..." % (r["name"], r["version"]))
        r2 = dict(r)
        r2["best"] = r["version"]
        r2["source"] = "github"
        rc, out = update_plugin(cfg, r2)
        if out:
            print("    " + out.replace("\n", "\n    ")[:1200])
        print("    %s" % ("✔ 完成" if rc == 0 else "✘ 失败 rc=%s" % rc))
        log_manual("同步 %s %s rc=%s" % (r["name"], r["version"], rc))


    results = check_all(cfg)
    remember(cfg, results)
    still = [r for r in results if r.get("outdated")]
    print("")
    if still:
        print("  ⚠ 仍有 %d 个未更新成功：%s" % (len(still), "、".join(r["name"] for r in still)))
        print("    （npm 的 minimumReleaseAge 会让发布不足 24 小时的版本暂不可用，属正常）")
    else:
        print("  ✔ 更新完成。")
    # 更新会覆盖 node_modules 里的源码（补丁全丢）+ 更新前强制退出了 DSH，
    #   所以收尾必须「体检补丁」+「把 DSH 开回来」，不能只留一句提示。
    _post_update_pipeline(cfg, len(outdated) + len(drifted), force_open=True)


def action_update_one(name):
    """只更新一个插件（命令行 --update <名字> 用）。"""
    cfg = load_config()
    results = check_all(cfg)
    remember(cfg, results)
    target = next((r for r in results if r["name"] == name), None)
    if not target:
        print("  找不到插件：%s" % name)
        print("  已发现：%s" % "、".join(r["name"] for r in results))
        return 2
    if not target.get("outdated"):
        if target.get("drifted") and target.get("github") == target["version"] \
                and target.get("githubAsset"):
            print("  %s 实际已是最高版本 %s，但 profile 记录是 %s，开始同步..."
                  % (name, target["version"], target["specVersion"]))
            target = dict(target)
            target["best"] = target["version"]
            target["source"] = "github"
        else:
            print("  %s 已是最新（%s）" % (name, target["version"]))
            return 0
    if dsh_running_guard("更新插件", offer_close=True):
        return 1
    print("")
    print("  ▶ %s：%s -> %s（来源 %s）" % (name, target["version"],
                                          target["best"], target["source"]))
    rc, out = update_plugin(cfg, target)
    if out:
        print("    " + out.replace("\n", "\n    ")[:3000])
    print("    %s" % ("✔ 完成" if rc == 0 else "✘ 失败 rc=%s" % rc))
    log_manual("%s %s -> %s rc=%s" % (name, target["version"], target["best"], rc))
    remember(cfg, check_all(cfg))
    print("    重启 DSH 后生效。")
    return rc


def action_logs():
    print("")
    print("  ── 自动更新日志（auto-log.txt，最近 25 条）──")
    rows = tail(AUTO_LOG, 25)
    print("\n".join("  " + r for r in rows) if rows else "  （暂无）")
    print("")
    print("  ── 手动更新日志（update-log.txt，最近 25 条）──")
    rows = tail(MANUAL_LOG, 25)
    print("\n".join("  " + r for r in rows) if rows else "  （暂无）")


def action_open(path):
    try:
        os.startfile(path)
        print("\n  已打开：%s" % path)
    except Exception as e:
        print("\n  打开失败（%s），请手动打开：%s" % (e, path))


# [18] 修复 DSH 桌面端「更新失败」
#
# 现象（定位）：DSH 提示更新失败，重开还是旧版，反复如此。
# 证据：%LOCALAPPDATA%\@deepseek-aidsh-desktop-updater\installer-logs\directory-failure-*.log
#         Operation: MoveFileExW
#         Windows error: 32（另一个程序正在使用此文件，进程无法访问）
#         Source:      <dshDir>
#         Destination: <dshDir>.old-{GUID}
#       安装器第一步要把整个安装目录改名，目录被正在运行的 DSH 占着 ⇒
#       重试 10 次后放弃安装，装回旧版。跟网络、磁盘、权限都无关。
# 处理：彻底结束所有 DSH 进程 → 直接跑已下载好的安装包 →
#       仍失败就手动把目录改成 .old-manual 再装一次 → 清理 → 重新拉起。

UPDATER_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or "",
                           "@deepseek-aidsh-desktop-updater")


def _dsh_install_dir(cfg):
    """安装目录：先问正在运行的 DSH，再退回 config.json 的 dshDir。"""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process 'DeepSeek Harness' -ErrorAction SilentlyContinue | "
             "Select-Object -First 1 -ExpandProperty Path"],
            capture_output=True, text=True, timeout=20,
            creationflags=CREATE_NO_WINDOW).stdout.strip()
        if out and os.path.isfile(out):
            return os.path.dirname(out)
    except Exception:
        pass
    d = (cfg.get("dshDir") or "").strip()
    if d and os.path.isdir(d):
        return d
    for guess in (
        os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "DeepSeek Harness"),
        r"C:\Program Files\DeepSeek Harness",
        r"D:\DeepSeek Harness",
        r"C:\Program Files\DeepSeek Harness",
    ):
        if guess and os.path.isdir(guess):
            return guess
    return ""


def _pending_installers():
    hits = []
    for d in (os.path.join(UPDATER_DIR, "pending"), UPDATER_DIR):
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            low = f.lower()
            if low.endswith(".exe") and "deepseek-harness" in low:
                p = os.path.join(d, f)
                try:
                    hits.append((os.path.getmtime(p), p))
                except OSError:
                    pass
    hits.sort(reverse=True)
    return [p for _, p in hits]


def _asar_app_version(asar_path):
    """只读解析 app.asar，取内嵌 package.json 的 version。

    ASAR 布局：前 16 字节头，其中 [12:16] 是 JSON 长度；JSON 之后按 4 字节
    对齐，条目 offset/size 相对于对齐后的数据区起点。
    """
    try:
        import struct as _struct
        with open(asar_path, "rb") as fh:
            head = fh.read(16)
            n = _struct.unpack("<I", head[12:16])[0]
            raw = fh.read(n).decode("utf-8")
        obj = json.loads(raw)
        pj = obj.get("files", {}).get("package.json") or {}
        size, off = int(pj.get("size") or 0), int(pj.get("offset") or 0)
        base = 16 + n + ((4 - (n % 4)) % 4)
        with open(asar_path, "rb") as fh:
            fh.seek(base + off)
            data = fh.read(size)
        return str(json.loads(data.decode("utf-8")).get("version") or "")
    except Exception:
        return ""


def _app_version(app_dir):
    # DSH 桌面端把 app 封在 resources/app.asar 里，磁盘上通常没有
    # resources/app/package.json；旧版只读那个路径 → 永远返回空 →
    # 功能[18]误判「没装上」，重装/改名反复折腾。先读 asar，再退回解包目录。
    asar = os.path.join(app_dir, "resources", "app.asar")
    if os.path.isfile(asar):
        v = _asar_app_version(asar)
        if v:
            return v
    p = os.path.join(app_dir, "resources", "app", "package.json")
    try:
        import json as _json
        with open(p, encoding="utf-8") as fh:
            return str(_json.load(fh).get("version") or "")
    except Exception:
        return ""


def _dsh_pids(app_dir):
    pids = set()
    clean_dir = os.path.normpath((app_dir or "").strip()) if (app_dir or "").strip() else ""
    if clean_dir:
        ps_dir = clean_dir.replace("'", "''")
        ps_filter = (
            "$_.ProcessName -like '*DeepSeek Harness*' -or "
            "($_.Path -and $_.Path.StartsWith('%s', [System.StringComparison]::OrdinalIgnoreCase))"
            % ps_dir
        )
    else:
        # Never match empty Path prefix (which would match every process on Windows).
        ps_filter = "$_.ProcessName -like '*DeepSeek Harness*'"
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process | Where-Object { %s } | Select-Object -ExpandProperty Id" % ps_filter],
            capture_output=True, text=True, timeout=40,
            creationflags=CREATE_NO_WINDOW).stdout
    except Exception:
        return pids
    for tok in out.split():
        if tok.strip().isdigit():
            pids.add(tok.strip())
    return pids


def _kill_dsh(app_dir):
    subprocess.run(["taskkill", "/F", "/IM", "DeepSeek Harness.exe"],
                   capture_output=True, creationflags=CREATE_NO_WINDOW)
    for pid in _dsh_pids(app_dir):
        subprocess.run(["taskkill", "/F", "/PID", pid],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
    deadline = time.time() + 30
    while time.time() < deadline:
        left = _dsh_pids(app_dir)
        if not left:
            return True
        for pid in left:
            subprocess.run(["taskkill", "/F", "/PID", pid],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        time.sleep(1.0)
    return not _dsh_pids(app_dir)


def _rename_dir(src, dst, tries=12, delay=1.0):
    err = ""
    for _ in range(tries):
        try:
            os.rename(src, dst)
            return True, ""
        except OSError as e:
            err = str(e)
            time.sleep(delay)
    return False, err


def _rmtree_dir(path, tries=8, delay=0.8):
    for _ in range(tries):
        try:
            shutil.rmtree(path)
            return True
        except OSError:
            time.sleep(delay)
    return not os.path.exists(path)


def _purge_info():
    info = {"version": "", "range": "", "path": "", "applied": ""}
    cands = [
        os.path.join(USER_HOME, ".dsh", "profiles", pn, "node_modules", "dsh-purge")
        for pn in _all_profile_names()
    ]
    for base in cands:
        pj = os.path.join(base, "package.json")
        if not os.path.isfile(pj):
            continue
        try:
            d = json.load(open(pj, encoding="utf-8"))
        except Exception:
            continue
        info["version"] = str(d.get("version") or "")
        info["range"] = str((d.get("engines") or {}).get("dsh") or "")
        info["path"] = base
        break
    ap = os.path.join(USER_HOME, ".dsh", "dsh-purge", "applied.json")
    try:
        info["applied"] = str(json.load(open(ap, encoding="utf-8")).get("version") or "")
    except Exception:
        pass
    return info


def _installer_version(exe):
    m = re.search(r"deepseek-harness-(.+?)-win", os.path.basename(exe))
    return m.group(1) if m else ""


def _purge_blocks(purge, target):
    rng = (purge.get("range") or "").strip()
    if not rng or not target:
        return False, ""
    m = re.search(r"<\s*([0-9][0-9A-Za-z.\-]*)", rng)
    if not m:
        return False, ""
    cap = m.group(1)
    a = [int(x) for x in re.findall(r"\d+", target)]
    b = [int(x) for x in re.findall(r"\d+", cap)]
    why = "破甲只声明支持 dsh " + rng + "，目标是 " + target
    for i in range(min(len(a), len(b))):
        if a[i] != b[i]:
            return (a[i] > b[i]), why
    return (len(a) > len(b)), why


# --------------------------------------------------------------------------
# [19] 破甲一键重装 / 修复
#
# 踩坑汇总成一个入口：
#   · 破甲 #86 会把「插话」(agent.steer) 改成「排队」(agent.followup → next-turn)，
#     表现就是插话插不进当前轮。已在 dsh-purge 的 core.js 永久禁用该 replacement，
#     这里再做一次兜底：直接检查宿主文件，发现 followup 就改回 steer。
#   · 破甲解包版启用要走「正规 apply + 原子交换」，中途失败必须把 asar 放回去，
#     否则 DSH 起不来（今天误判过一次解包目录为空）。
# 幂等：可在封版 / 解包版 / 假成功任意状态反复调用。
# --------------------------------------------------------------------------
STEER_BROKEN = 'agent.followup(message); // [dsh-purge-86] queue steer → next-turn'
STEER_FIXED = 'agent.steer(message);'
STEER_TARGET_REL = os.path.join(
    "dsh", "node_modules", "@deepseek-ai", "dsh-api-session-controller", "lib", "index.js")


def _fix_steer_in_unpacked(cfg, quiet=False):
    """兜底修插话：解包版里把 #86 改坏的 followup 改回 steer → (changed, note)。"""
    layout = _purge_layout(cfg)
    app = layout.get("app") or ""
    target = os.path.join(app, STEER_TARGET_REL)
    if not os.path.isfile(target):
        return False, "解包版宿主文件不存在，跳过插话修复"
    try:
        text = open(target, encoding="utf-8").read()
    except OSError as e:
        return False, "读宿主文件失败：%s" % e
    if STEER_FIXED in text and STEER_BROKEN not in text:
        return False, "插话已是正常（steer）"
    if STEER_BROKEN not in text:
        return False, "没找到 #86 的 followup 标记，未改动（可能已被新版修复）"
    bak = target + ".before-steer-fix"
    try:
        if not os.path.isfile(bak):
            shutil.copy2(target, bak)
        open(target, "w", encoding="utf-8").write(text.replace(STEER_BROKEN, STEER_FIXED))
    except OSError as e:
        return False, "写宿主文件失败：%s" % e
    if not quiet:
        print("     ✔ 插话已修复（followup → steer），备份 %s" % os.path.basename(bak))
    return True, "插话已修复"


def action_purge_reinstall(assume_yes=False, from_upgrade=False):
    """破甲一键重装 / 修复（菜单 [16]，功能18 升级后也会调用）。

    做三件事：① 兜底修插话 ② 必要时正规 apply + 原子交换 ③ 失败自动回退。
    from_upgrade=True 时是升级后自动调用，语气上简短些。
    """
    cfg = load_config()
    layout = _purge_layout(cfg)
    print("")
    print(THIN)
    print("  破甲一键重装 / 修复")
    print(THIN)
    if not layout.get("exe") or not layout.get("plugin"):
        print("  ✘ 找不到 DSH 或 dsh-purge 插件，先装好再跑。")
        return 1
    level, _rows, note = _purge_probe(layout)
    print("  当前状态：%s —— %s" % (level, note))
    if dsh_running():
        print("  ✘ DSH 正在运行。请完全退出（窗口 + 托盘）后再跑。")
        return 1

    # 状态 ok（已在解包版）：只兜底修插话，不动 asar。
    if level == "ok":
        print("  [1/2] 检查插话状态...")
        changed, msg = _fix_steer_in_unpacked(cfg)
        print("        %s" % msg)
        print("  [2/2] 破甲已是最新版并启用，无需重装。")
        print("  ✔ 完成。启动 DSH 即可。")
        return 0

    if not assume_yes and not from_upgrade:
        print("")
        print("  接下来会：① 跑 dsh-purge 正规 apply 打补丁")
        print("            ② 挪走 app.asar 让补丁生效（原版保留为 .bak）")
        print("            ③ 修好插话（steer）")
        print("            任一步失败自动把 asar 放回去，不会让 DSH 起不来。")
        ans = input("  继续吗？(y/N) ").strip().lower()
        if ans not in ("y", "yes"):
            print("  已取消，没动任何文件。")
            return 0

    # 找出 node：dsh-purge apply 要用它跑 CLI
    node = _find_node()
    if not node:
        print("  ✘ 找不到 node.exe，无法跑 dsh-purge apply。")
        return 1
    plugin = layout["plugin"]
    asar = layout["asar"]
    bak = os.path.join(layout["resources"], "app.asar.purge-bak")
    moved = False

    # ① 正规 apply（forApply + desktop 环境，走 staged + 校验）
    print("  [1/3] 跑 dsh-purge 正规 apply（staged + 校验）...")
    env = os.environ.copy()
    env["DSH_SURFACE"] = "desktop"
    try:
        p = subprocess.run(
            [node, os.path.join(plugin, "bin", "dsh-purge.js"), "--apply"],
            cwd=plugin, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300,
            creationflags=CREATE_NO_WINDOW)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        ok = p.returncode == 0 and "All done" in out
        tail = " ".join(out.splitlines()[-3:])
        print("        %s %s" % ("✔" if ok else "✘", tail[:120]))
        if not ok:
            print("        apply 失败，未改 asar。")
            return 1
    except Exception as e:
        print("  ✘ apply 异常：%s" % e)
        return 1

    # ② 原子交换：asar -> .purge-bak（原版保留）
    print("  [2/3] 挪走 app.asar 让解包补丁生效...")
    if not os.path.isfile(asar):
        if os.path.isfile(bak):
            print("        asar 已挪走（之前留下），跳过。")
        else:
            print("  ✘ asar 和备份都不在，状态异常，停止以免破坏安装。")
            return 1
    else:
        # 解包目录必须有内容才交换（这次的教训：别只看 ls 前三行）
        app = layout["app"]
        file_count = 0
        for _root, _dirs, files in os.walk(app):
            file_count += len(files)
            if file_count > 1000:
                break
        if file_count <= 1000:
            print("  ✘ 解包目录文件数 %d（异常，应 >1000），不交换，避免 DSH 起不来。" % file_count)
            return 1
        try:
            if os.path.isfile(bak):
                os.remove(bak)
            os.rename(asar, bak)
            moved = True
            print("        ✔ app.asar → app.asar.purge-bak（原版 %d 字节保留）"
                  % os.path.getsize(bak))
        except OSError as e:
            print("  ✘ asar 改名失败：%s" % e)
            return 1

    # ③ 兜底修插话
    print("  [3/3] 检查插话（steer）...")
    changed, msg = _fix_steer_in_unpacked(cfg)
    print("        %s" % msg)

    # 最后校验：破甲探测应为 ok；失败则回退 asar
    level2, _r2, note2 = _purge_probe(_purge_layout(cfg))
    if level2 != "ok":
        print("  ✘ 收尾校验失败：%s —— %s" % (level2, note2))
        if moved and os.path.isfile(bak) and not os.path.isfile(asar):
            try:
                os.rename(bak, asar)
                print("     已自动回退：asar 放回，DSH 可用封版启动。")
            except OSError as e:
                print("     ⚠ 回退失败，请手动把 app.asar.purge-bak 改回 app.asar：%s" % e)
        return 1

    print("  ✔ 完成：破甲已启用、插话正常。启动 DSH 即可。")
    log_manual("破甲一键重装：成功")
    return 0


def _parse_app_update_yml(app_dir):
    """读取 DSH 安装目录下 resources/app-update.yml 的官方更新源配置。"""
    yml_path = os.path.join(app_dir or "", "resources", "app-update.yml")
    if not os.path.isfile(yml_path):
        return None
    try:
        txt = open(yml_path, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    m_url = re.search(r"^\s*url:\s*(\S+)", txt, re.M)
    m_ch = re.search(r"^\s*channel:\s*(\S+)", txt, re.M)
    if not m_url:
        return None
    base = m_url.group(1).strip().strip("\"'")
    if not base.endswith("/"):
        base += "/"
    ch = (m_ch.group(1).strip().strip("\"'") if m_ch else "stable") or "stable"
    return {"baseUrl": base, "channel": ch, "feedUrl": base + ch + ".yml"}


def _parse_feed_yml(txt):
    """解析 electron-updater 的 stable.yml（支持 >- 折叠多行值），零第三方依赖。"""
    lines = txt.splitlines()

    def _get_scalar(key):
        pat = re.compile(r"^(\s*)%s:\s*(.*)$" % re.escape(key))
        for i, ln in enumerate(lines):
            m = pat.match(ln)
            if not m:
                continue
            indent = len(m.group(1))
            val = m.group(2).strip()
            if val in (">-", ">", "|-", "|"):
                parts = []
                for nxt in lines[i + 1:]:
                    if not nxt.strip():
                        continue
                    n_ind = len(nxt) - len(nxt.lstrip(" "))
                    if n_ind <= indent:
                        break
                    parts.append(nxt.strip())
                return "".join(parts)
            return val.strip("\"'")
        return ""

    version = _get_scalar("version")
    url = _get_scalar("path") or _get_scalar("url")
    # 有些 feed 的 url 在 files 列表项里（- url: >-）
    if not url:
        for i, ln in enumerate(lines):
            m = re.match(r"^(\s*)-\s+url:\s*(.*)$", ln)
            if m:
                indent = len(m.group(1)) + 2
                val = m.group(2).strip()
                if val in (">-", ">", "|-", "|"):
                    parts = []
                    for nxt in lines[i + 1:]:
                        if not nxt.strip():
                            continue
                        if (len(nxt) - len(nxt.lstrip(" "))) <= indent:
                            break
                        parts.append(nxt.strip())
                    url = "".join(parts)
                else:
                    url = val.strip("\"'")
                break
    sha512 = _get_scalar("sha512")
    size_s = _get_scalar("size")
    size = int(size_s) if size_s.isdigit() else 0
    rel_date = _get_scalar("releaseDate")
    staging_s = _get_scalar("stagingPercentage")
    staging = int(staging_s) if staging_s.isdigit() else None
    return {
        "version": version,
        "url": url,
        "size": size,
        "sha512": sha512,
        "releaseDate": rel_date,
        "stagingPercentage": staging,
    }


def check_dsh_client_update(cfg=None, save=True):
    """联网检查 DSH 客户端官方最新版本（读取 resources/app-update.yml → stable.yml）。"""
    cfg = cfg or load_config()
    cfg_dir = (cfg.get("dshDir") or "").strip()
    app_dir = cfg_dir if (cfg_dir and os.path.isdir(cfg_dir)) else _dsh_install_dir(cfg)
    cur_ver = _app_version(app_dir) if app_dir else ""
    res = {
        "ok": False,
        "checkedAt": time.time(),
        "checkedIso": now_str(),
        "currentVersion": cur_ver,
        "latestVersion": "",
        "hasUpdate": False,
        "downloadUrl": "",
        "fileName": "",
        "sizeBytes": 0,
        "sizeMb": 0,
        "sha512": "",
        "releaseDate": "",
        "stagingPercentage": None,
        "channel": "",
        "feedUrl": "",
        "purgeVersion": "",
        "purgeRange": "",
        "purgeBlocked": False,
        "purgeReason": "",
        "pendingReady": False,
        "error": "",
    }
    if not app_dir:
        res["error"] = "找不到 DSH 安装目录"
        return res
    meta = _parse_app_update_yml(app_dir)
    if not meta:
        res["error"] = "找不到 resources/app-update.yml"
        return res
    res["channel"] = meta["channel"]
    res["feedUrl"] = meta["feedUrl"]
    try:
        req = urllib.request.Request(meta["feedUrl"], headers={"User-Agent": APP_NAME})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception as e:
        res["error"] = "%s: %s" % (type(e).__name__, str(e)[:80])
        return res

    feed = _parse_feed_yml(body)
    latest = feed.get("version") or ""
    if not latest:
        res["error"] = "无法解析官方 feed 版本号"
        return res

    dl_url = feed.get("url") or ""
    if dl_url and not dl_url.startswith(("http://", "https://")):
        dl_url = meta["baseUrl"] + dl_url.lstrip("/")
    fname = os.path.basename(dl_url.split("?")[0]) if dl_url else ("deepseek-harness-%s-win-x64.exe" % latest)

    has_upd = False
    if cur_ver:
        try:
            has_upd = _ver_key(latest) > _ver_key(cur_ver)
        except Exception:
            has_upd = (latest != cur_ver)
    else:
        has_upd = True

    purge = _purge_info()
    p_blocked, p_why = (False, "")
    if purge.get("version"):
        p_blocked, p_why = _purge_blocks(purge, latest)

    pend_dir = os.path.join(UPDATER_DIR, "pending")
    pend_exe = os.path.join(pend_dir, fname)
    pend_ready = os.path.isfile(pend_exe) and (not feed["size"] or os.path.getsize(pend_exe) == feed["size"])

    res.update({
        "ok": True,
        "latestVersion": latest,
        "hasUpdate": has_upd,
        "downloadUrl": dl_url,
        "fileName": fname,
        "sizeBytes": feed["size"],
        "sizeMb": int(round(feed["size"] / 1048576.0)) if feed["size"] else 0,
        "sha512": feed["sha512"],
        "releaseDate": feed["releaseDate"],
        "stagingPercentage": feed["stagingPercentage"],
        "purgeVersion": purge.get("version") or "",
        "purgeRange": purge.get("range") or "",
        "purgeBlocked": bool(p_blocked),
        "purgeReason": p_why or "",
        "pendingReady": bool(pend_ready),
    })
    if save:
        try:
            save_state({"dshClientUpdate": res})
        except Exception:
            pass
    return res


def action_check_dsh_client_update():
    """检查 DSH 客户端官方更新并打印清晰结论。"""
    cfg = load_config()
    print("")
    print(THIN)
    print("  检查 DSH 客户端官方更新")
    print(THIN)
    print("  正在连接 DeepSeek 官方更新源...")
    info = check_dsh_client_update(cfg, save=True)
    if not info.get("ok"):
        print("  ✘ 检查失败：%s" % (info.get("error") or "未知错误"))
        return 1
    print("  更新通道：%s（%s）" % (info["channel"], info["feedUrl"]))
    print("  当前版本：%s" % (info["currentVersion"] or "读不到"))
    print("  官方最新：%s%s" % (
        info["latestVersion"],
        ("（灰度 %d%%）" % info["stagingPercentage"]) if info.get("stagingPercentage") is not None else ""))
    if info.get("releaseDate"):
        print("  发布时间：%s" % info["releaseDate"])
    if info.get("purgeVersion"):
        flag = "⚠ 超出破甲支持范围" if info["purgeBlocked"] else "✔ 破甲兼容"
        print("  破甲兼容：dsh-purge v%s（支持 %s）→ %s"
              % (info["purgeVersion"], info["purgeRange"] or "未声明", flag))
        if info["purgeBlocked"]:
            print("           " + info["purgeReason"])
    print(THIN)
    if not info["hasUpdate"]:
        print("  ✔ 当前 DSH 客户端已是最新版本。")
        return 0
    print("  ▶ 发现新版：%s -> %s（安装包 %s，约 %d MB）"
          % (info["currentVersion"] or "?", info["latestVersion"],
             info["fileName"], info["sizeMb"]))
    if info["pendingReady"]:
        print("  ✔ 安装包已在本地 pending 目录就绪，可直接一键接管安装。")
    else:
        print("  · 本地尚未下载该安装包，可点「下载并升级 DSH」直接从官方源校验下载并安装。")
    return 0


def _download_dsh_installer(info):
    """按 check_dsh_client_update() 返回的信息，下载安装包到 pending/ 并严格做 SHA512 校验。
    返回 (ok, exe_path_or_err)。
    """
    pend_dir = os.path.join(UPDATER_DIR, "pending")
    os.makedirs(pend_dir, exist_ok=True)
    dest_exe = os.path.join(pend_dir, info["fileName"])
    if os.path.isfile(dest_exe) and (not info["sizeBytes"] or os.path.getsize(dest_exe) == info["sizeBytes"]):
        print("  ✔ 本地已有完整安装包：%s，跳过下载。" % info["fileName"])
        return True, dest_exe

    if not info.get("downloadUrl"):
        return False, "官方 feed 缺少下载地址，请先在 DSH 内点击检查更新。"

    print("  [下载] 正在从官方源下载 %s（下载期间不影响继续使用 DSH）..." % info["fileName"])
    part = dest_exe + ".part"
    h = hashlib.sha512()
    total = info["sizeBytes"] or 0
    done = 0
    last_pct = -1
    try:
        req = urllib.request.Request(info["downloadUrl"], headers={"User-Agent": APP_NAME})
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            if not total:
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total = int(cl)
            while True:
                chunk = r.read(262144)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if total > 0:
                    pct = int(done * 100 / total)
                    if pct >= last_pct + 10 or pct == 100:
                        last_pct = pct
                        print("         下载进度：%3d%%（%.1f / %.1f MB）"
                              % (pct, done / 1048576.0, total / 1048576.0))
    except Exception as e:
        try:
            if os.path.isfile(part):
                os.remove(part)
        except OSError:
            pass
        return False, "下载失败：%s: %s" % (type(e).__name__, e)

    got_sha = base64.b64encode(h.digest()).decode("ascii")
    want_sha = info.get("sha512") or ""
    if want_sha and got_sha != want_sha:
        try:
            os.remove(part)
        except OSError:
            pass
        return False, "SHA512 校验失败，安装包可能损坏，已自动删除。"
    print("  ✔ 下载完成且 SHA512 校验通过！")
    try:
        if os.path.isfile(dest_exe):
            os.remove(dest_exe)
        os.replace(part, dest_exe)
    except OSError as e:
        return False, "保存安装包失败：%s" % e

    # 清理旧版残留 .exe，确保 _pending_installers() 优先拿到刚下的新版
    for old_f in os.listdir(pend_dir):
        if old_f.lower().endswith(".exe") and old_f != info["fileName"]:
            try:
                os.remove(os.path.join(pend_dir, old_f))
            except OSError:
                pass
    return True, dest_exe


def _run_nsis_installer(exe, app_dir, silent=True, timeout=180):
    """运行 DSH 的 NSIS 安装包。

    NSIS 黄金铁律：
      1) /S 必须大写；
      2) /D=<目录> 必须是最后一个参数，且**绝不能加双引号**（即使路径含空格如 C:\\Program Files\\DeepSeek Harness）。
      Windows 下给 subprocess.run 传原始字符串 + shell=False，可绕开 list2cmdline 自动加引号，
      原封不动送给 CreateProcessW。
    """
    if silent and app_dir:
        clean_dir = app_dir.rstrip("\\/")
        cmd = '"%s" /S /D=%s' % (exe, clean_dir)
    elif silent:
        cmd = '"%s" /S' % exe
    else:
        cmd = [exe]
    try:
        subprocess.run(cmd, shell=False, env=_clean_pyi_env(), check=False, timeout=timeout)
        return True, ""
    except subprocess.TimeoutExpired:
        print("  · 安装器 %d 秒未退出，结束残留安装器进程..." % timeout)
        try:
            subprocess.run(["taskkill", "/F", "/IM", os.path.basename(exe)],
                           capture_output=True, timeout=30,
                           creationflags=CREATE_NO_WINDOW)
        except OSError:
            pass
        return True, "timeout"
    except Exception as e:
        return False, str(e)


def _cleanup_installed_exes(installed_version):
    """客户端升级验证成功后，自动清理 pending/ 中已完成（版本 <= 当前已装版本）的大体积安装包。"""
    freed = 0
    removed = []
    for d in (os.path.join(UPDATER_DIR, "pending"), UPDATER_DIR):
        if not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for f in names:
            fl = f.lower()
            if not (fl.startswith("deepseek-harness-") and fl.endswith(".exe")):
                continue
            full = os.path.join(d, f)
            if not os.path.isfile(full):
                continue
            v = _installer_version(full)
            if installed_version and v:
                try:
                    if _ver_key(v) > _ver_key(installed_version):
                        continue
                except Exception:
                    continue
            try:
                sz = os.path.getsize(full)
                os.remove(full)
                freed += sz
                removed.append(f)
            except OSError:
                pass
    if removed:
        print("  ✔ 已自动清理已完成安装包（释放 %.1f MB）：%s"
              % (freed / 1048576.0, "、".join(removed)))
    return removed, freed


def _install_dsh_exe_no_start(app_dir, exe, old_version):
    """在 DSH 已关闭的前提下静默运行 NSIS 安装包（含 error 32 改名回退与交互兜底），不启动 DSH。
    安装成功并验证版本号变化后，自动清理已完成的大体积安装包。
    返回 (ok, new_version_or_err)。
    """
    print("  ▶ 静默运行安装包（NSIS /S，免手动点击「安装」）...")
    ok_run, run_err = _run_nsis_installer(exe, app_dir, silent=True, timeout=180)
    if not ok_run:
        return False, "安装包没跑起来：%s" % run_err

    time.sleep(3)
    new_version = _app_version(app_dir)
    bak = app_dir + ".old-manual"

    if new_version and new_version != old_version:
        print("  ✔ 静默安装成功：%s -> %s" % (old_version or "?", new_version))
        _cleanup_installed_exes(new_version)
        return True, new_version

    print("    静默直装未完成（版本仍是 %s），改用手动改名 + 静默重装方案..." % (new_version or "?"))
    if os.path.isdir(bak):
        _rmtree_dir(bak)
    ok, err = _rename_dir(app_dir, bak)
    if not ok:
        return False, "目录仍被占用：%s（请关掉停在该目录的资源管理器窗口/Everything后重试）" % err

    print("    旧目录改名成功，再次静默安装...")
    ok_run2, run_err2 = _run_nsis_installer(exe, app_dir, silent=True, timeout=180)
    if not ok_run2:
        return False, "安装包没跑起来：%s（旧目录备份在 %s）" % (run_err2, bak)

    time.sleep(3)
    new_version = _app_version(app_dir)
    if not new_version or new_version == old_version:
        # 兜底回退：若极少数环境拦截了静默参数，回退到可视安装窗口让用户点一次
        print("    ⚠ 静默模式未写入新版本，自动回退为可视安装窗口（请点一下「安装」）...")
        ok_run3, run_err3 = _run_nsis_installer(exe, app_dir, silent=False, timeout=180)
        if not ok_run3:
            return False, "安装包没跑起来：%s（旧目录备份在 %s）" % (run_err3, bak)
        time.sleep(3)
        new_version = _app_version(app_dir)

    if not new_version or new_version == old_version:
        return False, "还是没装上（旧目录备份保留在 %s）" % bak

    print("  ✔ 客户端安装成功：%s -> %s" % (old_version or "?", new_version))
    if _rmtree_dir(bak):
        print("    旧目录备份已清理。")
    else:
        print("    ⚠ 旧目录没删干净，不影响使用：%s" % bak)
    _cleanup_installed_exes(new_version)
    return True, new_version


def action_check_everything():
    """统一检查：DSH 客户端官方新版 + 全部 25 个插件可用新版。"""
    cfg = load_config()
    print("")
    print(THIN)
    print("  全量检查：DSH 客户端本体 + 全部插件")
    print(THIN)
    print("  [1/2] 检查 DSH 客户端官方更新...")
    dcu = check_dsh_client_update(cfg, save=True)
    if not dcu.get("ok"):
        print("        ⚠ 客户端检查失败：%s" % (dcu.get("error") or "未知"))
    elif dcu["hasUpdate"]:
        pflag = "⚠ 超出破甲支持范围" if dcu["purgeBlocked"] else "✔ 破甲兼容"
        print("        ▶ 发现新版：%s -> %s（约 %d MB · %s）"
              % (dcu["currentVersion"] or "?", dcu["latestVersion"], dcu["sizeMb"], pflag))
    else:
        print("        ✔ 客户端已是官方最新（v%s）" % (dcu["latestVersion"] or dcu["currentVersion"]))

    print("")
    print("  [2/2] 检查全部插件...")
    action_check(update=False)
    return 0


def action_update_everything(assume_yes=False, force=False):
    """一站式全量更新：DSH 客户端本体 + 全部插件（全程只关一次 DSH，自动重打破甲与体检并重启）。"""
    cfg = load_config()
    cfg_dir = (cfg.get("dshDir") or "").strip()
    app_dir = cfg_dir if (cfg_dir and os.path.isdir(cfg_dir)) else _dsh_install_dir(cfg)
    old_client_ver = _app_version(app_dir) if app_dir else ""

    print("")
    print(THIN)
    print("  一站式全量更新（DSH 客户端本体 + 全部插件）")
    print(THIN)

    # ── 阶段 1：全量检查（不关 DSH）──
    print("  [1/7] 同时检查 DSH 客户端新版与全部插件...")
    dcu = check_dsh_client_update(cfg, save=True)
    results = check_all(cfg)
    remember(cfg, results)

    broken = [r for r in results if r.get("needsRepair")]
    if broken:
        print("        发现 %d 个插件链接失效，先修复..." % len(broken))
        action_repair(quiet=False)
        results = check_all(cfg)
        remember(cfg, results)

    outdated = [r for r in results if r.get("outdated")]
    drifted = [r for r in results if r.get("drifted") and not r.get("outdated")
               and r.get("github") == r["version"] and r.get("githubAsset")]

    # 判断客户端是否需要升级（官方源有新版，或本地 pending 已有更新包）
    want_client = False
    local_pend_exe = None
    target_client_ver = ""
    if dcu.get("ok") and dcu.get("hasUpdate"):
        want_client = True
        target_client_ver = dcu["latestVersion"]
    else:
        pends = _pending_installers()
        if pends:
            tv = _installer_version(pends[0])
            if not old_client_ver or not tv or _ver_key(tv) > _ver_key(old_client_ver):
                want_client = True
                local_pend_exe = pends[0]
                target_client_ver = tv or "新版"

    if not want_client and not outdated and not drifted:
        print("  ✔ DSH 客户端（v%s）与全部 %d 个插件均已是最新版本！"
              % (old_client_ver or "?", len(results)))
        _post_update_pipeline(cfg, 0, force_open=True)
        return 0

    # 打印清晰计划清单
    print(THIN)
    if want_client:
        sz = ("约 %d MB" % dcu["sizeMb"]) if dcu.get("ok") and dcu.get("sizeMb") else "本地包"
        print("  · DSH 客户端：%s -> %s（%s）" % (old_client_ver or "?", target_client_ver, sz))
    else:
        print("  · DSH 客户端：已是最新（v%s），无需升级" % (old_client_ver or "?"))
    if outdated:
        print("  · 待更新插件（%d 个）：%s" % (len(outdated), "、".join(r["name"] for r in outdated)))
    if drifted:
        print("  · 待同步记录（%d 个）：%s" % (len(drifted), "、".join(r["name"] for r in drifted)))
    print(THIN)

    # 若本体被破甲拦住且 dsh-purge 自身也没有新版可更，提前给出明确说明
    purge_in_outdated = next((r for r in outdated if r["name"] == "dsh-purge"), None)
    client_blocked_now = bool(want_client and dcu.get("purgeBlocked") and not force)
    if client_blocked_now and not purge_in_outdated:
        print("  ⚠ 注意：DSH 新版 %s 超出当前破甲支持范围（%s），本次将安全跳过客户端升级。"
              % (target_client_ver, dcu.get("purgeReason") or ""))
        want_client = False
        if not outdated and not drifted:
            print("  没有其他可更新项，已停止。")
            return 2

    # 记录升级前破甲是否在位
    try:
        _pre_lvl, _, _ = _purge_probe(_purge_layout(cfg))
    except Exception:
        _pre_lvl = ""
    had_purge_before = (_pre_lvl == "ok")

    # 一次性确认（清晰告知全程只关一次 DSH，完事自动重打破甲与重启）
    if not assume_yes:
        summary_bits = []
        if want_client:
            summary_bits.append("DSH 本体 %s -> %s" % (old_client_ver or "?", target_client_ver))
        if outdated or drifted:
            summary_bits.append("%d 个插件" % (len(outdated) + len(drifted)))
        print("  即将一站式更新：%s。" % " + ".join(summary_bits))
        print("  流程：先下载校验（不关 DSH）→ 关一次 DSH → 完成安装与插件更新 →%s 自动重开 DSH。"
              % (" 自动重打破甲与体检 →" if had_purge_before else " 自动体检 →"))
        ans = input("  确认开始全量更新吗？(y/N) ").strip().lower()
        if ans not in ("y", "yes"):
            print("  已取消，未改动任何文件。")
            return 0

    # ── 阶段 2：下载并校验 DSH 客户端安装包（此时仍不关 DSH！）──
    client_exe = local_pend_exe
    if want_client and not client_exe:
        print("")
        print("  [2/7] 下载并校验 DSH 客户端安装包...")
        ok_dl, dl_res = _download_dsh_installer(dcu)
        if not ok_dl:
            print("  ✘ %s" % dl_res)
            if not outdated and not drifted:
                return 1
            print("  ⚠ 跳过客户端升级，继续更新插件...")
            want_client = False
        else:
            client_exe = dl_res
    else:
        print("  [2/7] 安装包准备就绪（%s）。" % (os.path.basename(client_exe) if client_exe else "无需下载客户端"))

    # ── 阶段 3：一次性关闭 DSH ──
    print("")
    print("  [3/7] 结束全部 DSH 进程（全程只关这一次）...")
    if dsh_running():
        if app_dir:
            if not _kill_dsh(app_dir):
                print("  ✘ 仍有 DSH 进程未退出干净，请手动彻底退出后重试。")
                return 1
        else:
            _kill_dsh_for_update()
            time.sleep(2)
        print("        ✔ DSH 已完全退出。")
    else:
        print("        ✔ DSH 当前未运行，继续。")

    # ── 阶段 4：若 dsh-purge 有新版，抢先更新它再复核客户端破甲上限 ──
    updated_plugins = 0
    remaining_outdated = list(outdated)
    if purge_in_outdated:
        print("")
        print("  [4/7] 抢先更新破甲插件 dsh-purge：%s -> %s ..."
              % (purge_in_outdated["version"], purge_in_outdated.get("best")))
        rc, out = update_plugin(cfg, purge_in_outdated)
        if out:
            print("        " + out.replace("\n", "\n        ")[:1000])
        print("        %s" % ("✔ dsh-purge 更新完成" if rc == 0 else "✘ dsh-purge 更新失败 rc=%s" % rc))
        log_manual("dsh-purge %s -> %s rc=%s" % (purge_in_outdated["version"], purge_in_outdated.get("best"), rc))
        if rc == 0:
            updated_plugins += 1
        remaining_outdated = [r for r in remaining_outdated if r["name"] != "dsh-purge"]

        # 更新完 dsh-purge 后重新校验目标 DSH 版本是否放行
        if want_client and not force:
            p_now = _purge_info()
            blk, why = _purge_blocks(p_now, target_client_ver) if p_now.get("version") else (False, "")
            if blk:
                print("  ⚠ 即使更新 dsh-purge 后，新版 DSH %s 仍超出破甲支持范围（%s）→ 跳过本体升级。"
                      % (target_client_ver, why))
                want_client = False
    else:
        print("  [4/7] 破甲插件无需抢先更新，继续。")

    # ── 阶段 5：升级 DSH 客户端本体 + 自检恢复 Runtime ──
    client_upgraded = False
    new_client_ver = old_client_ver
    if want_client and client_exe and app_dir:
        print("")
        print("  [5/7] 升级 DSH 客户端本体（%s -> %s）..." % (old_client_ver or "?", target_client_ver))
        ok_inst, inst_res = _install_dsh_exe_no_start(app_dir, client_exe, old_client_ver)
        if ok_inst:
            client_upgraded = True
            new_client_ver = inst_res
            log_manual("DSH 客户端升级：%s -> %s" % (old_client_ver or "?", new_client_ver))
            # 防止安装器偷偷拉起 DSH 干扰后续插件更新与破甲重装
            if dsh_running():
                print("        安装器自动拉起了 DSH，先暂时关闭以继续完成插件与破甲收尾...")
                _kill_dsh(app_dir)
                time.sleep(1.5)
            # 自检并自动恢复内置 Runtime
            try:
                rt_ok, rt_info = runtime_probe(cfg)
                if not rt_ok:
                    print("        ⚠ 检测到 %s，自动从 本地目录恢复..." % rt_info)
                    rok, rmsg = runtime_restore(cfg, quiet=True)
                    print("        %s Runtime 恢复：%s" % ("✔" if rok else "✘", rmsg))
                else:
                    print("        ✔ %s" % rt_info)
            except Exception as e:
                print("        ⚠ Runtime 检查异常：%s" % e)
        else:
            print("  ✘ 客户端升级未完成：%s" % inst_res)
    else:
        print("  [5/7] 跳过客户端本体升级。")

    # ── 阶段 6：批量更新其余全部插件 + 图标与本地补丁 ──
    if remaining_outdated or drifted:
        print("")
        print("  [6/7] 批量更新其余 %d 个插件..." % (len(remaining_outdated) + len(drifted)))
        for r in remaining_outdated:
            print("        ▶ %s：%s -> %s（%s）"
                  % (r["name"], r["version"], r.get("best"),
                     "GitHub 发布" if r.get("source") == "github" else "npm"))
            rc, out = update_plugin(cfg, r)
            if out:
                print("          " + out.replace("\n", "\n          ")[:1000])
            print("          %s" % ("✔ 完成" if rc == 0 else "✘ 失败 rc=%s" % rc))
            log_manual("%s %s -> %s rc=%s" % (r["name"], r["version"], r.get("best"), rc))
            if rc == 0:
                updated_plugins += 1

        for r in drifted:
            print("        ↻ 同步 %s 的 profile 记录为 %s ..." % (r["name"], r["version"]))
            r2 = dict(r)
            r2["best"] = r["version"]
            r2["source"] = "github"
            rc, out = update_plugin(cfg, r2)
            print("          %s" % ("✔ 完成" if rc == 0 else "✘ 失败 rc=%s" % rc))
            log_manual("同步 %s %s rc=%s" % (r["name"], r["version"], rc))
            if rc == 0:
                updated_plugins += 1

        remember(cfg, check_all(cfg))
    else:
        print("  [6/7] 其余插件无需更新。")

    # ── 阶段 7：可选补丁复核 + 兼容复查 + 启动 DSH ──
    print("")
    print("  [7/7] 全自动收尾（兼容复查 + 启动 DSH）...")
    if dsh_running():
        if app_dir:
            _kill_dsh(app_dir)
            time.sleep(1.5)

    purge_reinstalled = False
    if client_upgraded and had_purge_before:
        p_after = _purge_info()
        p_blk, p_why = _purge_blocks(p_after, new_client_ver) if p_after.get("version") else (False, "")
        if p_blk:
            print("        ⚠ 新宿主 %s 超出破甲支持范围（%s），跳过自动重打破甲。" % (new_client_ver, p_why))
        else:
            print("        正在自动重打破甲 + 原子交换 + 修插话...")
            prc = action_purge_reinstall(assume_yes=True, from_upgrade=True)
            purge_reinstalled = (prc == 0)
            if not purge_reinstalled:
                print("        ⚠ 破甲重装失败（已自动回退原版 asar，DSH 仍可正常启动）。")

    compat_warn = 0
    try:
        cleanup_exemptions(cfg, new_client_ver or dsh_runtime_version(cfg))
        cr = scan_compat(cfg, save=True)
        unex = [i for i in (cr.get("bad") or []) if not i.get("exempted")]
        compat_warn = len(unex)
        if compat_warn:
            print("        ⚠ 有 %d 个插件与新宿主不兼容（可在急救中心一键豁免）：%s"
                  % (compat_warn, "、".join(i["name"] for i in unex[:5])))
        else:
            print("        ✔ 插件版本兼容性：全部兼容")
    except Exception as e:
        print("        · 兼容复查跳过：%s" % e)


    # 刷新客户端更新缓存
    try:
        check_dsh_client_update(cfg, save=True)
    except Exception:
        pass

    # 最后一次性启动满血新版 DSH
    if cfg.get("autoStartDsh", True) or client_upgraded:
        ok_s, msg_s = start_dsh(cfg)
        print("        %s %s" % ("✔" if ok_s else "✘", msg_s))
        if not ok_s and app_dir:
            exe_path = os.path.join(app_dir, "DeepSeek Harness.exe")
            if os.path.isfile(exe_path):
                try:
                    subprocess.Popen([exe_path], cwd=app_dir, env=_clean_pyi_env(),
                                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
                    print("        已直接拉起：%s" % exe_path)
                except Exception as e:
                    print("        手动开：%s（%s）" % (exe_path, e))

    print(THIN)
    done_parts = []
    if client_upgraded:
        done_parts.append("DSH 本体 %s -> %s" % (old_client_ver or "?", new_client_ver))
    if updated_plugins:
        done_parts.append("更新插件 %d 个" % updated_plugins)
    if purge_reinstalled:
        done_parts.append("破甲与插话已自动恢复")
    print("  ✔ 一站式全量更新完成：%s！" % (" · ".join(done_parts) if done_parts else "全部就绪"))
    print(THIN)
    return 0


def action_upgrade_dsh_client(assume_yes=False, force=False):
    """一站式升级 DSH 客户端：查官方源 → 破甲兼容校验 → 下载+SHA512校验 → 关进程覆盖安装。"""
    cfg = load_config()
    print("")
    print(THIN)
    print("  DSH 客户端一站式检查与安全升级")
    print(THIN)
    info = check_dsh_client_update(cfg, save=True)
    if not info.get("ok"):
        print("  ⚠ 官方源检查失败（%s），改查本地 pending 目录..." % info.get("error"))
        return action_fix_dsh_update(assume_yes=assume_yes, force=force)

    cur = info["currentVersion"]
    latest = info["latestVersion"]
    print("  当前版本：%s" % (cur or "读不到"))
    print("  官方最新：%s（%s，约 %d MB）" % (latest, info["fileName"], info["sizeMb"]))
    if not info["hasUpdate"]:
        if _pending_installers():
            return action_fix_dsh_update(assume_yes=assume_yes, force=force)
        print("  ✔ 当前 DSH 客户端已是最新版本，无需升级。")
        return 0

    if info["purgeBlocked"] and not force:
        print("")
        print("  ⚠ 先别升：" + info["purgeReason"])
        print("     请先把破甲插件 dsh-purge 更新到支持该宿主的版本后再升级。")
        return 2

    if not info["pendingReady"] and not assume_yes:
        ans = input("  要从 DeepSeek 官方源下载 %s（约 %d MB）并安装吗？(y/N) "
                    % (latest, info["sizeMb"])).strip().lower()
        if ans not in ("y", "yes"):
            print("  已取消。")
            return 0

    ok_dl, dl_res = _download_dsh_installer(info)
    if not ok_dl:
        print("  ✘ %s" % dl_res)
        return 1

    rc = action_fix_dsh_update(assume_yes=assume_yes, force=force)
    try:
        check_dsh_client_update(cfg, save=True)
    except Exception:
        pass
    return rc


def action_fix_dsh_update(assume_yes=False, force=False):
    cfg = load_config()
    app_dir = _dsh_install_dir(cfg)
    print("")
    print(THIN)
    print("  修复 DSH 更新失败")
    print(THIN)
    if not app_dir:
        print("  ✘ 找不到 DSH 安装目录（config.json 里的 dshDir 也没配）")
        print("     配置文件：%s" % CONFIG_PATH)
        return 1
    print("  安装目录：%s" % app_dir)
    old_version = _app_version(app_dir)
    print("  当前版本：%s" % (old_version or "读不到"))

    installers = _pending_installers()
    if not installers:
        print("")
        print("  ✘ 没找到已下载的安装包。")
        print("     先在 DSH 里点「检查更新」等它下载完，再回来跑这一项。")
        print("     下载目录：%s" % os.path.join(UPDATER_DIR, "pending"))
        return 1
    exe = installers[0]
    purge = _purge_info()
    target_ver = _installer_version(exe)
    # 官方升级器装完常把安装包留在 pending 不删。
    # 如果安装包版本 <= 当前版本，说明已经装过了（或残留），别再重装一遍。
    cur_ver = _app_version(app_dir)
    if cur_ver and target_ver and _ver_key(target_ver) <= _ver_key(cur_ver):
        print("  安装包 %s 不比当前 %s 新，跳过（无需重装）。" % (target_ver, cur_ver))
        return 0
    if purge.get("version"):
        print("  破甲    ：dsh-purge v%s（支持 dsh %s）" % (purge["version"], purge.get("range") or "未声明"))
        blocked, why = _purge_blocks(purge, target_ver)
        if blocked and not force:
            print("")
            print("  ⚠ 先别升：" + why)
            print("     升上去以后破甲应用不了，宿主会因为默认值和提示词没清洗而起不来。")
            print("     正确顺序：先把破甲更新到支持新宿主的版本，再回来跑本项。")
            print("     确实要硬升：命令行加 --force。")
            return 2
    print("  安装包  ：%s（%.0f MB）" % (os.path.basename(exe),
                                     os.path.getsize(exe) / 1048576.0))

    logs = os.path.join(UPDATER_DIR, "installer-logs")
    if os.path.isdir(logs):
        fails = [f for f in os.listdir(logs) if f.startswith("directory-failure")]
        if fails:
            print("  失败记录：%d 条（最近 %s）" % (len(fails), sorted(fails)[-1]))
            print("     报的是目录改名失败（Windows error 32），不是网络问题。")

    # 升级前先记录破甲是否在位（解包版生效），升级完抢在启动 DSH 之前全自动重打
    _pre_purge_level = ""
    try:
        _pre_purge_level, _r0, _n0 = _purge_probe(_purge_layout(cfg))
    except Exception:
        _pre_purge_level = ""
    had_purge_before = (_pre_purge_level == "ok")

    if not assume_yes:
        print("")
        print("  接下来会全自动完成：结束 DSH → 安装新版 →%s 恢复运行。"
              % (" 自动重打破甲与修插话 →" if had_purge_before else ""))
        ans = input("  继续吗？(y/N) ").strip().lower()
        if ans not in ("y", "yes"):
            print("  已取消。")
            return 0

    print("")
    print("  [1/5] 结束 DSH 进程...")
    if not _kill_dsh(app_dir):
        print("  ✘ 还有进程没退干净。任务管理器里手动结束后再跑一次。")
        return 1
    print("       已全部退出。")

    print("  [2/5] 静默安装新版客户端（NSIS /S，免手点安装；完成后自动清理安装包）...")
    ok_inst, inst_res = _install_dsh_exe_no_start(app_dir, exe, old_version)
    if not ok_inst:
        print("  ✘ %s" % inst_res)
        return 1
    new_version = inst_res

    # [4/5] 升级后全自动收尾（抢在启动 DSH 之前完成，免去手动退出再点修复！）
    print("  [4/5] 升级后自动收尾（Runtime 检查 + 自动重打破甲 + 兼容扫描）...")
    # 有些 NSIS 安装器装完会自己拉起 DSH，若已在运行则先干净关闭再动 asar/runtime
    if dsh_running():
        print("       检测到安装器自动拉起了 DSH，先暂时关闭以完成收尾...")
        _kill_dsh(app_dir)
        time.sleep(1.5)

    # ① 内置 Runtime 自检自愈
    try:
        rt_ok, rt_info = runtime_probe(cfg)
        if not rt_ok:
            print("       ⚠ 升级后检测到 %s，自动从 本地目录恢复..." % rt_info)
            rok, rmsg = runtime_restore(cfg, quiet=True)
            print("       %s Runtime 恢复：%s" % ("✔" if rok else "✘", rmsg))
        else:
            print("       ✔ %s" % rt_info)
    except Exception as e:
        print("       ⚠ Runtime 检查异常：%s" % e)

    # ② 破甲全自动重装（含修插话 + 失败自动回退 asar，不会让 DSH 起不来）
    purge_reinstalled = False
    if had_purge_before:
        p_after = _purge_info()
        p_blk, p_why = _purge_blocks(p_after, new_version) if p_after.get("version") else (False, "")
        if p_blk:
            print("       ⚠ 新版本 %s 超出当前破甲支持范围（%s），跳过自动重打。" % (new_version, p_why))
        elif dsh_running():
            print("       ⚠ DSH 仍在运行，暂时跳过自动重打破甲（退出后点「破甲一键重装」即可）。")
        else:
            print("       正在自动重打破甲 + 原子交换 + 修插话...")
            prc = action_purge_reinstall(assume_yes=True, from_upgrade=True)
            purge_reinstalled = (prc == 0)
            if not purge_reinstalled:
                print("       ⚠ 破甲自动重装未成功（已自动回退原版 asar，DSH 仍可正常启动）。")

    # ③ 插件版本兼容自动复查
    compat_warn = 0
    try:
        cleanup_exemptions(cfg, new_version)
        cr = scan_compat(cfg, save=True)
        unex = [i for i in (cr.get("bad") or []) if not i.get("exempted")]
        compat_warn = len(unex)
        if compat_warn:
            print("       ⚠ 发现 %d 个插件与新宿主不兼容（可在「急救中心 → 版本兼容与豁免」一键放行）：%s"
                  % (compat_warn, "、".join(i["name"] for i in unex[:5])))
        else:
            print("       ✔ 插件版本兼容性检查：全部兼容")
    except Exception as e:
        print("       · 兼容检查跳过：%s" % e)

    print("  [5/5] 启动满血新版 DSH...")
    ok, msg = start_dsh(cfg)
    print("       %s %s" % ("✔" if ok else "✘", msg))
    if not ok:
        exe_path = os.path.join(app_dir, "DeepSeek Harness.exe")
        if os.path.isfile(exe_path):
            try:
                subprocess.Popen([exe_path], cwd=app_dir, env=_clean_pyi_env(),
                                 creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
                print("       已直接拉起：%s" % exe_path)
            except Exception as e:
                print("       手动开：%s（%s）" % (exe_path, e))
    print(THIN)
    if purge_reinstalled:
        print("  ✔ 一站式升级全部完成：%s -> %s，破甲与插话已自动恢复，直接用就行！"
              % (old_version or "?", new_version))
    elif had_purge_before:
        print("  · 客户端已升至 %s，但破甲未自动恢复，需要时可退出 DSH 后点「破甲一键重装」。" % new_version)
    else:
        print("  ✔ 客户端已升至 %s 并启动完成。" % new_version)
    if compat_warn:
        print("  · 提示：有 %d 个插件需要版本豁免，点「急救与修复 → 插件版本兼容与豁免」即可。" % compat_warn)
    print(THIN)
    return 0


def _submenu(title, items, back="返回"):
    """通用子菜单：items = [(标号, 说明, 函数), ...]，返回 True 表示已处理。"""
    print("")
    print("  " + "-" * 60)
    print("  " + title)
    for key, desc, _fn in items:
        print("    [%s] %s" % (key, desc))
    print("    [0] " + back)
    print("  " + "-" * 60)
    try:
        c = input("  请选择: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("")
        return True
    if c == "0":
        return True
    for key, _desc, fn in items:
        if c == key:
            fn()
            return True
    print("  无效选择。")
    return True


def action_open_dirs():
    """[8] 打开常用目录（原 [8][9] 合并）。"""
    _submenu("打开常用目录", [
        ("1", "程序文件夹（工具箱本体 / 配置 / 日志）", lambda: action_open(PORTABLE)),
        ("2", "开机自启文件夹（登录时自动检查的快捷方式）", lambda: action_open(STARTUP_DIR)),
    ])


def action_runtime_check():
    """检查内置 runtime（pnpm/python），缺失则一键从 本地目录备份恢复。"""
    cfg = load_config()
    print("")
    print(THIN)
    print("  内置 runtime 检查（pnpm / python）")
    print(THIN)
    ok, info = runtime_probe(cfg)
    print("  状态：%s" % info)
    conflict = pending_upgrade_conflict(cfg)
    if conflict:
        print("  ⚠ " + conflict)
    if ok:
        print("  ✔ 无需处理。")
        return 0
    print("")
    print("  runtime 缺失时，`dsh plugin update` 会全部失败")
    print("  （Cannot find module .../pnpm/bin/pnpm.mjs）。")
    if dsh_running():
        print("  ✘ DSH 正在运行，请完全退出后再恢复。")
        return 1
    if input("  从 本地目录备份恢复？(y/N) ").strip().lower() not in ("y", "yes"):
        print("  已取消。")
        return 0
    rok, rmsg = runtime_restore(cfg)
    print("  %s %s" % ("✔" if rok else "✘", rmsg))
    return 0 if rok else 1


def action_after_update():
    """[11] 升级后处理：版本豁免 / 自动收尾开关 / runtime 恢复。"""
    _submenu("升级后处理", [
        ("1", "给不兼容插件加版本豁免（升级后插件被跳过时用）", action_compat_fix),
        ("2", "设置「更新后自动收尾」开关（体检 + 自动打开 DSH）", action_auto_after_update),
        ("3", "检查/恢复内置 runtime（插件更新全失败时用）", action_runtime_check),
    ])


def action_health_center():
    """[12] 会话坏消息体检。"""
    action_session_health()


def run_menu():
    while True:
        render_status()
        try:
            ans = input("请选择操作: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            break

        if ans == "0":
            break
        elif ans == "1":
            action_enable()
        elif ans == "2":
            action_disable()
        elif ans == "3":
            action_check(update=False)
        elif ans == "4":
            action_check(update=True)
        elif ans == "5":
            action_repair()
        elif ans == "7":
            action_logs()
        elif ans == "8":
            action_open_dirs()
        elif ans == "9":
            action_cookie_clean()
        elif ans == "10":
            action_asr_toggle()
        elif ans == "11":
            action_after_update()
        elif ans == "12":
            action_health_center()
        elif ans == "14":
            # 只读体检，明确指向 [16]；不再有第二套修复逻辑（旧修复在 0.3.0 上是错的）
            action_purge_health()
        elif ans == "15":
            action_fix_dsh_update()
        elif ans == "16":
            action_purge_reinstall()
        else:
            print("\n  无效选择，请输入 0-16。")

        try:
            input("\n按回车返回菜单...")
        except (EOFError, KeyboardInterrupt):
            print("")
            break

    print("\n  已退出。\n")
    return 0


# --------------------------------------------------------------------------
def main():
    args = sys.argv[1:]
    _setup_console(want_console=bool(args))
    # 首次运行落地一份默认配置，方便直接改 dshDir / localRoot 等
    if not os.path.isfile(CONFIG_PATH):
        try:
            save_config(load_config())
        except Exception:
            pass

    if "--check-all" in args:
        return action_check_everything()
    if "--update-everything" in args:
        return action_update_everything(assume_yes=("--yes" in args), force=("--force" in args))
    if "--check-dsh" in args:
        return action_check_dsh_client_update()
    if "--upgrade-dsh" in args:
        return action_upgrade_dsh_client(assume_yes=("--yes" in args), force=("--force" in args))
    if "--preview-update-prompt" in args:
        sample = [
            {"name": "dsh-our-free-model", "version": "3.1.2", "best": "3.2.4", "source": "github", "kind": "npm"},
            {"name": "dsh-context", "version": "0.96.0", "best": "0.99.0", "source": "npm", "kind": "npm"},
        ]
        yes = _ask_close_dsh_and_update(sample, timeout_sec=90, preview=True)
        print("preview result: %s" % ("立即更新" if yes else "跳过/关闭"))
        return 0
    if "--worker-detached" in args:
        spawn_detached(["--worker"])
        return 0
    if "--worker" in args:
        return run_worker()
    if "--status" in args:
        render_status()
        return 0
    if "--check" in args:
        action_check(update=False)
        return 0
    if "--update" in args:
        i = args.index("--update")
        return action_update_one(args[i + 1] if len(args) > i + 1 else "")
    if "--update-all" in args:
        action_check(update=True)
        return 0
    if "--start-dsh" in args:
        cfg = load_config()
        ok, msg = start_dsh(cfg)
        print("  %s %s" % ("✔" if ok else "✘", msg))
        return 0 if ok else 1
    if "--repair" in args:
        return action_repair(quiet=False)
    if "--fix-update" in args:
        return action_fix_dsh_update(assume_yes=("--yes" in args), force=("--force" in args))
    if "--cookie-clean" in args:
        return action_cookie_clean()
    if "--purge-health" in args:
        return action_purge_health()
    if "--purge-reinstall" in args:
        return action_purge_reinstall(assume_yes=("--yes" in args))
    if "--runtime-check" in args:
        return action_runtime_check()
    if "--compat" in args:
        cfg = load_config()
        r = scan_compat(cfg)
        print("DSH %s · 检查了 %d 个带 engines.dsh 的插件" % (r["runtime"], r["count"]))
        for i in r["bad"]:
            print("  %s@%s %s · %s" % (i["name"], i["version"], i["range"],
                                      "已豁免" if i["exempted"] else "不兼容，会被跳过"))
        if not r["bad"]:
            print("  全部兼容 ✔")
        cs = compat_row_state(cfg)
        if cs["present"]:
            print("  省 token 模式：%s" % ("关闭（兼容模式行已开启）" if cs["enabled"]
                                       else "开启（兼容模式行被禁用）"))
        ex = version_exemptions(cfg)
        if ex:
            print("  版本豁免：%s" % ", ".join(
                "%s→%s" % (k, "/".join(v)) for k, v in ex.items()))
        return 0

    if "--cli" in args:
        return run_menu()

    # 默认启动现代桌面 GUI（pywebview）；若双击无控制台启动失败则弹可读系统提示框
    try:
        import dsh_gui
        return dsh_gui.launch_gui(sys.modules[__name__])
    except Exception as e:
        err_msg = (
            "Failed to start DSH Toolbox desktop UI:\n"
            "%s: %s\n\n"
            "Please ensure Microsoft Edge WebView2 Runtime is installed (Windows 10 may need a one-time install), "
            "or run from source with `--cli`."
            % (type(e).__name__, e)
        )
        if getattr(sys, "frozen", False):
            try:
                ctypes.windll.user32.MessageBoxW(0, err_msg, APP_TITLE, 0x10)
            except Exception:
                pass
            return 1
        try:
            _setup_console(want_console=True)
            print("  ⚠ 桌面界面启动失败（%s: %s），已回退到命令行菜单。" % (type(e).__name__, e))
        except Exception:
            pass
        return run_menu()


if __name__ == "__main__":
    sys.exit(main())
