# -*- coding: utf-8 -*-
"""DSH 工具箱 · 现代桌面 GUI 桥接层（基于 pywebview / Edge WebView2）

架构特点：
  1. 零破坏复用 dsh_plugins_updater.py 中的全部核心函数；
  2. 后台任务线程安全拦截 stdout/stderr，实时按行流式推送到前端底部终端抽屉；
  3. 自动拦截后台任务里的 builtins.input()，无缝弹出前端模态确认框并回传结果；
  4. 支持深浅色主题持久化到 config.json，保持 private_mode=True 不产生浏览器缓存垃圾。
"""
import base64
import builtins
import ctypes
import io
import json
import locale
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import webbrowser

import dsh_fun

_NO_WINDOW_INSTALLED = False
_DPI_ENABLED = False


def _detect_default_lang(cfg=None):
    """Resolve UI language ('zh-CN' or 'en'): config preference first, then OS locale."""
    if isinstance(cfg, dict):
        raw = str(cfg.get("uiLang") or "").strip().lower()
        if raw.startswith("en"):
            return "en"
        if raw.startswith("zh"):
            return "zh-CN"
    try:
        loc = locale.getlocale()[0] or ""
        if not loc and os.name == "nt":
            lid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "zh-CN" if (lid & 0x3FF) == 0x04 else "en"
        return "zh-CN" if str(loc).lower().startswith(("zh", "chinese")) else "en"
    except Exception:
        return "zh-CN"


def _enable_dpi_awareness():
    """启用 Windows Per-Monitor V2 高 DPI 感知，确保 125%/150% 高分屏界面锐利、弹窗居中坐标准确。"""
    global _DPI_ENABLED
    if _DPI_ENABLED or os.name != "nt":
        return
    _DPI_ENABLED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _focus_existing_window(title):
    """单实例防双开：若已有同名工具箱窗口运行，走 WM_SYSCOMMAND(SC_RESTORE) 唤醒并重绘 WebView2，返回 True。"""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, str(title))
        if not hwnd:
            return False
        if user32.IsIconic(hwnd):
            # 必须走 WM_SYSCOMMAND(SC_RESTORE) 而非裸 ShowWindow(SW_RESTORE)，
            # 否则 WinForms 宿主的 Edge WebView2 合成器不会收到恢复事件，容易出现黑屏。
            user32.SendMessageTimeoutW(
                ctypes.c_void_p(hwnd), 0x0112, 0xF120, 0, 0x0002, 1500, None
            )
            time.sleep(0.08)
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        user32.SetForegroundWindow(hwnd)
        # 触发 WinForms + WebView2 子窗口立刻重绘并同步合成器可见性
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd), None, 0, 0, 0, 0,
            0x0001 | 0x0002 | 0x0004 | 0x0020 | 0x0040,  # NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED|SHOWWINDOW
        )
        user32.RedrawWindow(
            ctypes.c_void_p(hwnd), None, None,
            0x0001 | 0x0004 | 0x0080 | 0x0100 | 0x0400,  # INVALIDATE|ERASE|ALLCHILDREN|UPDATENOW|FRAME
        )
        return True
    except Exception:
        return False


def _set_win_titlebar_dark(title, dark):
    """在 Windows 10/11 上让原生标题栏随深浅色主题同步切换。"""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = user32.FindWindowW(None, str(title))
        if not hwnd:
            return
        val = ctypes.c_int(1 if dark else 0)
        # DWMWA_USE_IMMERSIVE_DARK_MODE: Win11/Win10 20H1+ 用 20，旧版 Win10 用 19
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            if res == 0:
                break
        # 触发非客户区重绘让标题栏颜色立刻刷新
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd), None, 0, 0, 0, 0,
            0x0001 | 0x0002 | 0x0004 | 0x0020,  # NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED
        )
    except Exception:
        pass


def _install_no_console_patch():
    """GUI 模式下给所有重定向输出的控制台子进程自动附带 CREATE_NO_WINDOW，彻底消除黑框闪烁。"""
    global _NO_WINDOW_INSTALLED
    if _NO_WINDOW_INSTALLED or os.name != "nt":
        return
    _NO_WINDOW_INSTALLED = True
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    orig_popen = subprocess.Popen

    class _NoConsolePopen(orig_popen):
        def __init__(self, *args, **kwargs):
            flags = kwargs.get("creationflags", 0)
            # 只要没显式要求新控制台或脱离启动，且捕获了输出/未设置 flags，就加上 CREATE_NO_WINDOW
            if not (flags & (no_win | new_console | detached)):
                if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
                    kwargs["creationflags"] = flags | no_win
            super().__init__(*args, **kwargs)

    subprocess.Popen = _NoConsolePopen


class _ThreadTeeStream:
    """仅拦截指定任务线程的 stdout/stderr，其余线程直通原始流。"""

    def __init__(self, orig_stream, manager):
        self._orig = orig_stream
        self._mgr = manager
        self._buf = ""

    def write(self, data):
        if not data:
            return 0
        if threading.get_ident() == self._mgr.active_tid:
            text = str(data)
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._mgr.emit_log(line.rstrip("\r"))
            return len(text)
        if self._orig is not None:
            try:
                return self._orig.write(data)
            except Exception:
                return len(data)
        return len(data)

    def flush(self):
        if threading.get_ident() == self._mgr.active_tid:
            if self._buf:
                self._mgr.emit_log(self._buf.rstrip("\r"))
                self._buf = ""
            return
        if self._orig is not None:
            try:
                self._orig.flush()
            except Exception:
                pass

    def flush_task_buf(self):
        if self._buf:
            self._mgr.emit_log(self._buf.rstrip("\r"))
            self._buf = ""

    def isatty(self):
        return False

    def __getattr__(self, name):
        if self._orig is not None:
            return getattr(self._orig, name)
        raise AttributeError(name)


class _TaskManager:
    """单任务互斥运行器：流式日志 + 交互式 input() 弹窗桥接。"""

    def __init__(self):
        self.window = None
        self.active_tid = None
        self._lock = threading.Lock()
        self._running = False
        self._closed = False
        self._prompt_event = threading.Event()
        self._prompt_waiting = False
        self._prompt_answer = ""
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        self._orig_input = builtins.input
        self._tee_out = None
        self._tee_err = None
        self.on_task_finished = None

    def attach(self, window):
        self.window = window
        self._tee_out = _ThreadTeeStream(self._orig_stdout, self)
        self._tee_err = _ThreadTeeStream(self._orig_stderr, self)
        sys.stdout = self._tee_out
        sys.stderr = self._tee_err
        builtins.input = self._hooked_input

    def detach(self):
        self._closed = True
        self._prompt_answer = "n"
        self._prompt_event.set()
        try:
            sys.stdout = self._orig_stdout
            sys.stderr = self._orig_stderr
            builtins.input = self._orig_input
        except Exception:
            pass

    def _eval_js(self, code):
        if self._closed or self.window is None:
            return
        try:
            self.window.evaluate_js(code)
        except Exception:
            pass

    def emit_log(self, line):
        self._eval_js("window.__onTaskLog && window.__onTaskLog(%s)" % json.dumps(line))

    def emit_done(self, ok, label):
        payload = json.dumps({"ok": bool(ok), "label": str(label)})
        self._eval_js("window.__onTaskDone && window.__onTaskDone(%s)" % payload)

    def emit_health_report(self, report):
        payload = json.dumps(report, ensure_ascii=False)
        self._eval_js("window.__onHealthReport && window.__onHealthReport(%s)" % payload)

    def emit_achievements(self, newly_unlocked):
        if not newly_unlocked:
            return
        payload = json.dumps(newly_unlocked, ensure_ascii=False)
        self._eval_js("window.__onAchievementsUnlocked && window.__onAchievementsUnlocked(%s)" % payload)

    def _hooked_input(self, prompt=""):
        if threading.get_ident() != self.active_tid:
            return self._orig_input(prompt)
        if self._closed:
            return "n"
        if self._tee_out:
            self._tee_out.flush_task_buf()
        clean_prompt = str(prompt or "").strip()
        if clean_prompt:
            self.emit_log("  ? " + clean_prompt)
        self._prompt_event.clear()
        self._prompt_waiting = True
        self._prompt_answer = "n"
        self._eval_js(
            "window.__onTaskPrompt && window.__onTaskPrompt(%s)"
            % json.dumps({"prompt": clean_prompt or "请确认是否继续？(y/N)"})
        )
        answered = self._prompt_event.wait(timeout=300.0)
        self._prompt_waiting = False
        if not answered:
            self.emit_log("  ! 等待确认超时（300 秒），已自动取消。")
            return "n"
        ans = self._prompt_answer
        self.emit_log("  > " + (ans if ans else "（取消）"))
        return ans

    def answer_prompt(self, value):
        if not self._prompt_waiting:
            return
        self._prompt_answer = str(value if value is not None else "")
        self._prompt_event.set()

    def start_task(self, label, fn, action_id=""):
        with self._lock:
            if self._running:
                return {"started": False, "error": "已有任务正在运行，请等待当前任务完成"}
            self._running = True

        def _worker():
            self.active_tid = threading.get_ident()
            ok = True
            try:
                res = fn()
                if isinstance(res, int) and res != 0:
                    ok = False
            except Exception as e:
                ok = False
                self.emit_log("✘ 执行异常：%s: %s" % (type(e).__name__, e))
                for tb_ln in traceback.format_exc().splitlines()[-6:]:
                    self.emit_log("  " + tb_ln)
            finally:
                if self._tee_out:
                    self._tee_out.flush_task_buf()
                if self._tee_err:
                    self._tee_err.flush_task_buf()
                self.active_tid = None
                with self._lock:
                    self._running = False
                if callable(self.on_task_finished):
                    try:
                        newly = self.on_task_finished(action_id, ok, label)
                        if newly:
                            self.emit_achievements(newly)
                    except Exception:
                        pass
                self.emit_done(ok, label)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return {"started": True}


class ToolboxApi:
    """暴露给前端 window.pywebview.api 的结构化接口。"""

    def __init__(self, updater, task_mgr):
        self._u = updater
        self._mgr = task_mgr
        self._pat_lock = threading.Lock()
        self._boot_counted = False
        self._icon_b64 = self._load_png_data_url("icon.png")
        self._jiminai_b64 = self._load_png_data_url("jiminai_avatar.png")
        self._pat_sfx = self._load_pat_sfx()
        if self._mgr is not None:
            self._mgr.on_task_finished = self._on_task_finished

    def _lang(self, cfg=None):
        return _detect_default_lang(cfg if cfg is not None else self._u.load_config())

    def _mutate_fun(self, mutator, lang=None):
        """Atomically update state.json fun stats & evaluate newly unlocked achievements."""
        lk = lang or self._lang()
        with self._pat_lock:
            st = self._u.load_state()
            pats = int(st.get("jiminaiPats") or 0)
            fun = dsh_fun.normalize_fun(st.get("fun"), current_pats=pats)
            extra = mutator(fun, st) or {}
            new_pats = int(extra.get("pats", pats))
            newly = dsh_fun.evaluate_achievements(fun, current_pats=new_pats, lang=lk)
            patch = {"fun": fun}
            if "pats" in extra:
                patch["jiminaiPats"] = new_pats
            self._u.save_state(patch)
            return fun, new_pats, newly

    def _on_task_finished(self, action_id, ok, label):
        def _upd(fun, _st):
            if ok:
                fun["taskOk"] = int(fun.get("taskOk") or 0) + 1
            else:
                fun["taskErr"] = int(fun.get("taskErr") or 0) + 1
            if action_id == "full_health_check":
                fun["healthChecks"] = int(fun.get("healthChecks") or 0) + 1
        _fun, _pats, newly = self._mutate_fun(_upd)
        return newly

    def _load_pat_sfx(self):
        out = {}
        for key, fn in (("press", "pat_press.wav"),
                        ("release", "pat_release.wav"),
                        ("special", "pat_special.wav")):
            for base in (os.path.join(self._u.RES, "sfx"),
                         os.path.join(self._u.PORTABLE, "src", "sfx")):
                p = os.path.join(base, fn)
                if os.path.isfile(p):
                    try:
                        with open(p, "rb") as f:
                            out[key] = base64.b64encode(f.read()).decode("ascii")
                        break
                    except Exception:
                        pass
        return out

    def _load_png_data_url(self, filename):
        candidates = [
            os.path.join(self._u.RES, filename),
            os.path.join(self._u.PORTABLE, "src", filename),
        ]
        for p in candidates:
            if os.path.isfile(p):
                try:
                    with open(p, "rb") as f:
                        b64 = base64.b64encode(f.read()).decode("ascii")
                    return "data:image/png;base64," + b64
                except Exception:
                    pass
        return ""

    def get_dashboard(self, include_assets=True):
        u = self._u
        cfg = u.load_config()
        st = u.load_state()
        lang = self._lang(cfg)
        try:
            plugins_raw = u.discover_plugins(cfg)
        except Exception:
            plugins_raw = []
        cache = st.get("plugins") or {}

        try:
            spec = u.find_dsh_spec(cfg)
        except Exception:
            spec = None
        # 优先直读已配置的 dshDir，避免每次刷新仪表盘都起 PowerShell 进程
        cfg_dir = (cfg.get("dshDir") or "").strip()
        if cfg_dir and os.path.isdir(cfg_dir):
            app_dir = cfg_dir
        else:
            try:
                app_dir = u._dsh_install_dir(cfg)
            except Exception:
                app_dir = ""
        dsh_ver = u._app_version(app_dir) if app_dir else ""
        try:
            dsh_run = u.dsh_running()
        except Exception:
            dsh_run = False

        # Cookie stats
        try:
            crows, ctotal = u.auth_cookie_stats()
            cunread = sum(1 for _db, _n in crows if _n is None)
        except Exception:
            ctotal, cunread = 0, 0

        # ASR status
        try:
            asrh = u.asr_health()
        except Exception:
            asrh = None
        try:
            asr_installed = os.path.isfile(os.path.join(u.asr_dir(cfg), "start-asr.cmd"))
        except Exception:
            asr_installed = False

        # Compat status
        compat = st.get("compat") or {}
        bad = compat.get("bad") or []
        unexempted = len([i for i in bad if not i.get("exempted")])
        exempted = len([i for i in bad if i.get("exempted")])

        # Purge status (optional plugin: gracefully no_plugin when not installed or DSH not found)
        purge_labels = (
            {"ok": "OK", "fake": "Invalid", "not_applied": "Not Applied", "no_plugin": "Not Installed", "broken": "Broken"}
            if lang == "en"
            else {"ok": "正常", "fake": "假成功", "not_applied": "未应用", "no_plugin": "未安装", "broken": "布局异常"}
        )
        if not (spec or app_dir):
            plevel = "no_plugin"
            pnote = "DSH directory not detected yet." if lang == "en" else "尚未检测到 DSH 安装目录。"
        else:
            try:
                layout = u._purge_layout(cfg)
                if not layout.get("plugin"):
                    plevel = "no_plugin"
                    pnote = "Optional patch plugin not installed." if lang == "en" else "未安装可选补丁插件。"
                else:
                    plevel, _prows, pnote = u._purge_probe(layout)
            except Exception as e:
                plevel, pnote = "no_plugin", str(e)

        # Runtime status
        try:
            rt_ok, rt_info = u.runtime_probe(cfg)
        except Exception as e:
            rt_ok, rt_info = False, str(e)

        # Pending installer (only report if newer than current version)
        pending_info = None
        try:
            installers = u._pending_installers()
            if installers:
                exe = installers[0]
                tver = u._installer_version(exe)
                is_newer = True
                if dsh_ver and tver:
                    try:
                        is_newer = u._ver_key(tver) > u._ver_key(dsh_ver)
                    except Exception:
                        is_newer = True
                if is_newer:
                    pending_info = {
                        "name": os.path.basename(exe),
                        "version": tver or "",
                        "sizeMb": int(round(os.path.getsize(exe) / 1048576.0)),
                    }
        except Exception:
            pending_info = None

        # Plugins list
        gh_cfg = cfg.get("githubRepos") or {}
        gh_builtin = getattr(u, "GITHUB_REPOS", None) or {}
        plugins = []
        for p in plugins_raw:
            c = cache.get(p["name"]) or {}
            gh = c.get("github") or ""
            npmv = c.get("best") or c.get("latest") or ""
            gh_newer = False
            if gh:
                try:
                    gh_newer = u._ver_tuple(gh) > u._ver_tuple(npmv or "0.0.0")
                except Exception:
                    gh_newer = False
            repo_slug = gh_cfg.get(p["name"]) or gh_builtin.get(p["name"]) or p.get("githubRepoAuto") or ""
            local_dir = p.get("linkPath") or p.get("dir") or ""
            plugins.append({
                "name": p["name"],
                "version": p.get("version") or "—",
                "latest": npmv or "—",
                "kind": p.get("kind") or "npm",
                "linked": bool(p.get("linked", True)),
                "isFileSpec": str(p.get("spec") or "").startswith("file:"),
                "status": c.get("status") or "未检查",
                "outdated": bool(c.get("outdated")),
                "github": gh,
                "githubNewer": gh_newer,
                "githubRepo": repo_slug,
                "dir": local_dir,
            })

        last_iso = st.get("lastCheckIso") or ""
        last_short = last_iso[5:16].replace("T", " ") if len(last_iso) >= 16 else (last_iso or "未检查")

        # 自动轻审查（纯本地毫秒级）+ 定期全面体检提醒
        health_bundle = self._build_health_summary(
            cfg=cfg,
            st=st,
            dsh_ver=dsh_ver,
            dsh_found=bool(spec or app_dir),
            dsh_running=dsh_run,
            ctotal=ctotal,
            cunread=cunread,
            plevel=plevel,
            plabel=purge_labels.get(plevel, plevel),
            pnote=pnote,
            rt_ok=bool(rt_ok),
            rt_info=rt_info,
            unexempted=unexempted,
            exempted=exempted,
            compat_rt=compat.get("runtime") or "",
            pending_info=pending_info,
            plugins=plugins,
            lang=lang,
        )

        # DSH 客户端官方更新缓存（并对照当前实测版本实时校准 hasUpdate）
        dsh_upd_raw = st.get("dshClientUpdate") if isinstance(st.get("dshClientUpdate"), dict) else None
        dsh_client_update = None
        if dsh_upd_raw and dsh_upd_raw.get("ok"):
            dcu = dict(dsh_upd_raw)
            lat = dcu.get("latestVersion") or ""
            if dsh_ver and lat:
                try:
                    dcu["hasUpdate"] = u._ver_key(lat) > u._ver_key(dsh_ver)
                except Exception:
                    dcu["hasUpdate"] = (lat != dsh_ver)
                dcu["currentVersion"] = dsh_ver
            dsh_client_update = dcu

        ignored_plugins = list(cfg.get("ignore") or [])
        all_plugin_names = sorted(set([p["name"] for p in plugins] + ignored_plugins))

        # Record boot count, perfect score & active holiday
        fun_newly = []
        try:
            def _on_dash(fun, _st):
                if not self._boot_counted:
                    self._boot_counted = True
                    fun["openCount"] = int(fun.get("openCount") or 0) + 1
                if int(health_bundle.get("score") or 0) >= 100:
                    fun["perfectHealth"] = True
                if st.get("fullHealth"):
                    fun["healthChecks"] = max(int(fun.get("healthChecks") or 0), 1)
            fun_obj, pats_now, fun_newly = self._mutate_fun(_on_dash, lang=lang)
            fun_payload = dsh_fun.build_fun_payload(fun_obj, current_pats=pats_now, lang=lang)
        except Exception:
            pats_now = int(st.get("jiminaiPats") or 0)
            fun_payload = dsh_fun.build_fun_payload(dsh_fun.normalize_fun({}, pats_now), current_pats=pats_now, lang=lang)

        return {
            "toolVersion": getattr(u, "TOOL_VERSION", "2.x"),
            "iconDataUrl": self._icon_b64 if include_assets else "",
            "ignoredPlugins": ignored_plugins,
            "allPluginNames": all_plugin_names,
            "jiminaiAvatarUrl": self._jiminai_b64 if include_assets else "",
            "jiminaiPats": pats_now,
            "patSound": bool(cfg.get("patSound", True)),
            "patSfx": self._pat_sfx if include_assets else None,
            "fun": fun_payload,
            "newlyUnlocked": fun_newly,
            "profile": cfg.get("profile") or "desktop",
            "uiTheme": cfg.get("uiTheme") or "dark",
            "uiLang": lang,
            "dshDir": cfg.get("dshDir") or app_dir or "",
            "dshFound": bool(spec or app_dir),
            "dshCli": spec[0] if spec else "",
            "dshVersion": dsh_ver,
            "dshRunning": dsh_run,
            "dshClientUpdate": dsh_client_update,
            "autoUpdate": bool(cfg.get("enabled")),
            "autostartInstalled": bool(u.autostart_installed()),
            "postUpdateHealth": bool(cfg.get("postUpdateHealth", True)),
            "autoStartDsh": bool(cfg.get("autoStartDsh", True)),
            "lastCheckIso": last_iso,
            "lastCheckShort": last_short,
            "cookie": {
                "total": ctotal,
                "unreadable": cunread,
                "warnLimit": getattr(u, "COOKIE_WARN_COUNT", 60),
            },
            "asr": {
                "running": bool(asrh),
                "model": (asrh or {}).get("model") or "whisper",
                "port": getattr(u, "ASR_PORT", 8124),
                "installed": asr_installed,
            },
            "compat": {
                "runtime": compat.get("runtime") or "",
                "unexempted": unexempted,
                "exempted": exempted,
            },
            "purge": {
                "level": plevel,
                "label": purge_labels.get(plevel, plevel),
                "note": pnote,
            },
            "runtime": {
                "ok": bool(rt_ok),
                "info": rt_info,
            },
            "pendingInstaller": pending_info,
            "plugins": plugins,
            "health": health_bundle,
        }

    def _detect_stale_lock_files(self, cfg):
        """只读检测 profile 目录下残留的 .lock 文件（不删除）。"""
        u = self._u
        locks = []
        try:
            prof = u.profile_dir(cfg)
            if os.path.isdir(prof):
                for name in os.listdir(prof):
                    if name.endswith(".lock"):
                        locks.append(name)
        except Exception:
            pass
        return locks

    def _check_pnpm_hoisted(self, cfg):
        """只读检查 pnpm-workspace.yaml 是否为 hoisted 布局。"""
        try:
            ws = os.path.join(self._u.profile_dir(cfg), "pnpm-workspace.yaml")
            if not os.path.isfile(ws):
                return True, "尚未生成 pnpm-workspace.yaml"
            txt = open(ws, "r", encoding="utf-8", errors="replace").read()
            if "hoisted" in txt:
                return True, "nodeLinker: hoisted 正常"
            return False, "pnpm-workspace.yaml 缺少 nodeLinker: hoisted"
        except Exception as e:
            return True, str(e)

    @staticmethod
    def _calc_score(items):
        score = 100
        ok_n = warn_n = bad_n = 0
        for it in items:
            s = it.get("status")
            if s == "bad":
                bad_n += 1
                score -= 18
            elif s == "warn":
                warn_n += 1
                score -= 6
            else:
                ok_n += 1
        return max(0, score), ok_n, warn_n, bad_n

    def _build_health_summary(self, *, cfg, st, dsh_ver, dsh_found, dsh_running,
                              ctotal, cunread, plevel, plabel, pnote,
                              rt_ok, rt_info, unexempted, exempted, compat_rt,
                              pending_info, plugins, lang="zh-CN"):
        """Lightweight auto-audit on startup + merge with last full report + reminder calculation."""
        u = self._u
        en = (lang == "en")
        warn_limit = getattr(u, "COOKIE_WARN_COUNT", 60)

        live_items = {}

        # 1. Host & Runtime
        if not dsh_found:
            live_items["runtime"] = {
                "id": "runtime", "name": "Host & Runtime" if en else "宿主与 Runtime", "status": "warn",
                "summary": "DSH not detected" if en else "未找到 DSH 安装目录",
                "detail": "Set dshDir in config.json or launch DeepSeek Harness first." if en else "请在 config.json 配置 dshDir，或先启动一次 DSH。",
                "fixAction": "", "fixLabel": "",
            }
        elif not rt_ok:
            live_items["runtime"] = {
                "id": "runtime", "name": "Host & Runtime" if en else "宿主与 Runtime", "status": "bad",
                "summary": "Built-in Runtime missing" if en else "内置 Runtime 缺失",
                "detail": "Built-in pnpm/python runtime files are missing." if en else rt_info,
                "fixAction": "runtime_check", "fixLabel": "Restore Runtime" if en else "恢复 Runtime",
            }
        else:
            live_items["runtime"] = {
                "id": "runtime", "name": "Host & Runtime" if en else "宿主与 Runtime", "status": "ok",
                "summary": ("v%s · Runtime OK" if en else "v%s · Runtime 正常") % (dsh_ver or "?"),
                "detail": "Built-in pnpm/python runtime intact." if en else rt_info,
                "fixAction": "", "fixLabel": "",
            }

        # 2. Startup Auth Cookies
        if ctotal >= warn_limit:
            live_items["cookie"] = {
                "id": "cookie", "name": "Auth Cookies" if en else "认证 Cookie", "status": "bad",
                "summary": ("%d cookies (limit %d)" if en else "已堆积 %d 条（阈值 %d）") % (ctotal, warn_limit),
                "detail": "Exceeding ~72 local cookies triggers HTTP 431 startup failures. Clean now." if en else "超过 ~72 条将导致 DSH 启动 431 认证失败，请立即清理。",
                "fixAction": "cookie_clean", "fixLabel": "Clean Now" if en else "一键清理",
            }
        elif ctotal >= int(warn_limit * 0.65):
            live_items["cookie"] = {
                "id": "cookie", "name": "Auth Cookies" if en else "认证 Cookie", "status": "warn",
                "summary": ("%d / %d cookies" if en else "已堆积 %d / %d 条") % (ctotal, warn_limit),
                "detail": "Moderately high — consider cleaning after closing DSH." if en else "略偏多，建议找空闲时间退出 DSH 清理一次。",
                "fixAction": "cookie_clean", "fixLabel": "Clean Cookies" if en else "清理 Cookie",
            }
        elif cunread and ctotal == 0:
            live_items["cookie"] = {
                "id": "cookie", "name": "Auth Cookies" if en else "认证 Cookie", "status": "ok",
                "summary": "DSH running (locked)" if en else "DSH 运行中（锁定）",
                "detail": "Cookie DB is locked while DSH runs; readable after exit." if en else "DSH 正在运行时 SQLite 数据库被独占锁住，退出后自动精确读取。",
                "fixAction": "", "fixLabel": "",
            }
        else:
            live_items["cookie"] = {
                "id": "cookie", "name": "Auth Cookies" if en else "认证 Cookie", "status": "ok",
                "summary": ("%d / %d · Healthy" if en else "%d / %d 条 · 健康") % (ctotal, warn_limit),
                "detail": "No HTTP 431 cookie accumulation risk." if en else "无启动认证 Cookie 堆积风险。",
                "fixAction": "", "fixLabel": "",
            }

        # 3. Optional Patch
        if plevel == "ok":
            live_items["purge"] = {
                "id": "purge", "name": "Optional Patch" if en else "可选补丁", "status": "ok",
                "summary": "Active" if en else "正常生效", "detail": pnote,
                "fixAction": "", "fixLabel": "",
            }
        elif plevel == "no_plugin":
            live_items["purge"] = {
                "id": "purge", "name": "Optional Patch" if en else "可选补丁", "status": "ok",
                "summary": "Not installed" if en else "未安装插件", "detail": pnote,
                "fixAction": "", "fixLabel": "",
            }
        else:
            live_items["purge"] = {
                "id": "purge", "name": "Optional Patch" if en else "可选补丁", "status": "bad",
                "summary": ("Issue (%s)" if en else "状态异常（%s）") % plabel, "detail": pnote,
                "fixAction": "purge_reinstall", "fixLabel": "Repair Patch" if en else "一键重装",
            }

        # 4. Plugin Version Compatibility
        if not dsh_found:
            live_items["compat"] = {
                "id": "compat", "name": "Compatibility" if en else "插件版本兼容", "status": "ok",
                "summary": "Skipped (no DSH)" if en else "未检测到 DSH",
                "detail": "Configure dshDir to scan plugin compatibility." if en else "检测到 DSH 后自动扫描插件版本兼容。",
                "fixAction": "", "fixLabel": "",
            }
        elif unexempted > 0:
            live_items["compat"] = {
                "id": "compat", "name": "Compatibility" if en else "插件版本兼容", "status": "warn",
                "summary": ("%d mismatch(es)" if en else "%d 个不兼容") % unexempted,
                "detail": ("%d plugin(s) exceed host engines.dsh range; grant exemptions." if en else "有 %d 个插件超出宿主版本范围，可能被跳过，建议授予精确豁免。") % unexempted,
                "fixAction": "compat_fix", "fixLabel": "Grant Exemptions" if en else "检查并豁免",
            }
        elif compat_rt:
            live_items["compat"] = {
                "id": "compat", "name": "Compatibility" if en else "插件版本兼容", "status": "ok",
                "summary": (("All compatible" if not exempted else "%d exempted" % exempted) if en else ("全部兼容" if not exempted else "%d 个已豁免" % exempted)),
                "detail": ("Host %s compatibility declarations OK." if en else "当前宿主 %s 兼容声明正常。") % compat_rt,
                "fixAction": "", "fixLabel": "",
            }
        else:
            live_items["compat"] = {
                "id": "compat", "name": "Compatibility" if en else "插件版本兼容", "status": "warn",
                "summary": "Not checked" if en else "尚未检查",
                "detail": "Run Health Check to scan plugin engines.dsh compatibility." if en else "尚未做过宿主版本兼容扫描，点「一键体检」即可自动刷新。",
                "fixAction": "compat_fix", "fixLabel": "Scan Now" if en else "立即检查",
            }

        # 5. Profile layout, local link junctions & stale lock files
        broken_links = [p["name"] for p in plugins if p.get("kind") == "link" and not p.get("linked", True)]
        hoisted_ok, hoisted_msg = self._check_pnpm_hoisted(cfg)
        locks = self._detect_stale_lock_files(cfg)
        if broken_links or not hoisted_ok:
            reasons = []
            if broken_links:
                reasons.append("链接失效：%s" % "、".join(broken_links))
            if not hoisted_ok:
                reasons.append(hoisted_msg)
            live_items["profile"] = {
                "id": "profile", "name": "Profile 与链接", "status": "bad",
                "summary": "发现 %d 处异常" % (len(broken_links) + (0 if hoisted_ok else 1)),
                "detail": "；".join(reasons),
                "fixAction": "repair_profile", "fixLabel": "修复 Profile",
            }
        elif locks:
            live_items["profile"] = {
                "id": "profile", "name": "Profile 与链接", "status": "warn",
                "summary": "检测到 %d 个锁文件" % len(locks),
                "detail": "发现锁文件：%s（若无更新任务在跑可能为残留僵尸锁）。" % "、".join(locks),
                "fixAction": "repair_profile", "fixLabel": "修复 Profile",
            }
        else:
            live_items["profile"] = {
                "id": "profile", "name": "Profile 与链接", "status": "ok",
                "summary": "布局与链接完整",
                "detail": "%s，全部本地插件链接正常。" % hoisted_msg,
                "fixAction": "", "fixLabel": "",
            }

        # 6. 待安装更新包冲突
        if pending_info:
            live_items["pending"] = {
                "id": "pending", "name": "待装更新包", "status": "warn",
                "summary": "有待装新版 %s" % (pending_info.get("version") or ""),
                "detail": "发现已下载的 %s（%s MB）%s。" % (
                    pending_info["name"], pending_info["sizeMb"],
                    "，DSH 运行中可能导致官方升级目录占用失败" if dsh_running else "，可随时一键接管安装"
                ),
                "fixAction": "fix_dsh_update", "fixLabel": "接管安装",
            }
        else:
            live_items["pending"] = {
                "id": "pending", "name": "待装更新包", "status": "ok",
                "summary": "无堆积更新包", "detail": "没有未完成的客户端安装包残留。",
                "fixAction": "", "fixLabel": "",
            }

        # 合并上次深度全面体检的重型项（会话坏消息）
        last_full = st.get("fullHealth") if isinstance(st.get("fullHealth"), dict) else None
        prev_by_id = {}
        if last_full and isinstance(last_full.get("items"), list):
            for it in last_full["items"]:
                if isinstance(it, dict) and it.get("id"):
                    prev_by_id[it["id"]] = it

        session_item = prev_by_id.get("session") or {
            "id": "session", "name": "会话坏消息", "status": "ok",
            "summary": "待全面体检", "detail": "点「一键全面体检」扫描所有会话中是否含缺 id 坏消息。",
            "fixAction": "session_health", "fixLabel": "扫描会话",
        }

        merged_items = [
            live_items["runtime"],
            live_items["cookie"],
            live_items["purge"],
            live_items["compat"],
            live_items["profile"],
            live_items["pending"],
            session_item,
        ]
        score, ok_n, warn_n, bad_n = self._calc_score(merged_items)

        # 定期体检提醒计算
        try:
            remind_days = int(cfg.get("healthRemindDays", 7))
        except Exception:
            remind_days = 7
        snooze_until = float(cfg.get("healthRemindSnoozeUntil") or 0)
        now = time.time()
        last_ts = float(last_full.get("checkedAt") or 0) if last_full else 0.0
        last_full_iso = (last_full.get("checkedIso") or "") if last_full else ""

        if last_ts > 0:
            days_since = max(0, int((now - last_ts) // 86400))
            hours_since = max(0.0, (now - last_ts) / 3600.0)
        else:
            days_since = None
            hours_since = None

        due = False
        if remind_days > 0 and now >= snooze_until:
            if last_ts <= 0 or (now - last_ts) >= remind_days * 86400:
                due = True

        if remind_days <= 0:
            next_text = "定期提醒已关闭"
        elif last_ts <= 0:
            next_text = "尚未做过全面体检"
        elif due:
            next_text = "已距上次 %d 天，建议立即体检" % days_since
        elif snooze_until > now and (last_ts <= 0 or (now - last_ts) >= remind_days * 86400):
            left_h = max(1, int((snooze_until - now) // 3600))
            next_text = "已延后提醒（约 %d 小时后）" % left_h
        else:
            left_d = max(1, remind_days - (days_since or 0))
            next_text = "距下次提醒约 %d 天" % left_d

        return {
            "score": score,
            "okCount": ok_n,
            "warnCount": warn_n,
            "badCount": bad_n,
            "items": merged_items,
            "lastFullIso": last_full_iso,
            "hasFullReport": bool(last_full),
            "reminder": {
                "remindDays": remind_days,
                "daysSince": days_since,
                "hoursSince": round(hours_since, 1) if hours_since is not None else None,
                "due": due,
                "nextDueText": next_text,
            },
        }

    def _run_full_health_check(self):
        """一键 7 项只读深度全面体检：实时输出进度、保存报告并推送前端弹窗。"""
        u = self._u
        cfg = u.load_config()
        items = []

        print("")
        print("  " + "=" * 62)
        print("  DSH 工具箱 · 一键全面深度体检（7 项只读审查）")
        print("  " + "=" * 62)

        # [1/7] 宿主与 Runtime
        print("  [1/7] 检查 DSH 宿主与内置 Runtime ...")
        spec = u.find_dsh_spec(cfg)
        cfg_dir = (cfg.get("dshDir") or "").strip()
        app_dir = cfg_dir if (cfg_dir and os.path.isdir(cfg_dir)) else u._dsh_install_dir(cfg)
        dsh_ver = u._app_version(app_dir) if app_dir else ""
        rt_ok, rt_info = u.runtime_probe(cfg)
        if not (spec or app_dir):
            it1 = {"id": "runtime", "name": "宿主与 Runtime", "status": "bad",
                   "summary": "未找到 DSH 目录", "detail": "请检查 config.json 里的 dshDir。",
                   "fixAction": "", "fixLabel": ""}
        elif not rt_ok:
            it1 = {"id": "runtime", "name": "宿主与 Runtime", "status": "bad",
                   "summary": "Runtime 缺失", "detail": rt_info,
                   "fixAction": "runtime_check", "fixLabel": "恢复 Runtime"}
        else:
            it1 = {"id": "runtime", "name": "宿主与 Runtime", "status": "ok",
                   "summary": "v%s · Runtime 完整" % (dsh_ver or "?"), "detail": rt_info,
                   "fixAction": "", "fixLabel": ""}
        items.append(it1)
        print("        %s %s — %s" % ("✔" if it1["status"] == "ok" else "✘", it1["summary"], it1["detail"]))

        # [2/8] 启动认证 Cookie
        print("  [2/8] 检查启动认证 Cookie 堆积 ...")
        warn_limit = getattr(u, "COOKIE_WARN_COUNT", 60)
        try:
            crows, ctotal = u.auth_cookie_stats()
            cunread = sum(1 for _db, _n in crows if _n is None)
        except Exception:
            ctotal, cunread = 0, 0
        if ctotal >= warn_limit:
            it2 = {"id": "cookie", "name": "认证 Cookie", "status": "bad",
                   "summary": "堆积 %d 条（≥%d）" % (ctotal, warn_limit),
                   "detail": "再增长到 ~72 条将触发 431 认证失败导致无法启动，建议立即清理。",
                   "fixAction": "cookie_clean", "fixLabel": "一键清理"}
        elif ctotal >= int(warn_limit * 0.65):
            it2 = {"id": "cookie", "name": "认证 Cookie", "status": "warn",
                   "summary": "堆积 %d / %d 条" % (ctotal, warn_limit),
                   "detail": "数量偏多，建议在退出 DSH 后清理一次。",
                   "fixAction": "cookie_clean", "fixLabel": "清理 Cookie"}
        elif cunread and ctotal == 0:
            it2 = {"id": "cookie", "name": "认证 Cookie", "status": "ok",
                   "summary": "DSH 运行中（锁定）",
                   "detail": "DSH 占用数据库文件，退出 DSH 后可精确计数与清理。",
                   "fixAction": "", "fixLabel": ""}
        else:
            it2 = {"id": "cookie", "name": "认证 Cookie", "status": "ok",
                   "summary": "%d / %d 条 · 健康" % (ctotal, warn_limit),
                   "detail": "当前无堆积风险。", "fixAction": "", "fixLabel": ""}
        items.append(it2)
        print("        %s %s" % ("✔" if it2["status"] == "ok" else ("⚠" if it2["status"] == "warn" else "✘"), it2["summary"]))

        # [3/8] 破甲补丁状态
        print("  [3/8] 探测 dsh-purge 破甲补丁状态 ...")
        purge_labels = {"ok": "正常", "fake": "假成功", "not_applied": "未应用",
                        "no_plugin": "未安装", "broken": "布局异常"}
        try:
            layout = u._purge_layout(cfg)
            plevel, _prows, pnote = u._purge_probe(layout)
        except Exception as e:
            plevel, pnote = "broken", str(e)
        plabel = purge_labels.get(plevel, plevel)
        if plevel in ("ok", "no_plugin"):
            it3 = {"id": "purge", "name": "破甲补丁", "status": "ok",
                   "summary": plabel, "detail": pnote, "fixAction": "", "fixLabel": ""}
        else:
            it3 = {"id": "purge", "name": "破甲补丁", "status": "bad",
                   "summary": "异常（%s）" % plabel, "detail": pnote,
                   "fixAction": "purge_reinstall", "fixLabel": "一键重装破甲"}
        items.append(it3)
        print("        %s %s — %s" % ("✔" if it3["status"] == "ok" else "✘", it3["summary"], pnote))

        # [4/7] 宿主版本兼容性（实时重扫）
        print("  [4/7] 实时扫描宿主版本与插件兼容性 ...")
        try:
            r = u.scan_compat(cfg, save=True)
            bad_c = r.get("bad") or []
            unex = [i for i in bad_c if not i.get("exempted")]
            ex = [i for i in bad_c if i.get("exempted")]
            if unex:
                names = "、".join(i["name"] for i in unex[:4])
                it4 = {"id": "compat", "name": "插件版本兼容", "status": "warn",
                       "summary": "%d 个不兼容" % len(unex),
                       "detail": "宿主 %s 下未豁免插件：%s" % (r.get("runtime") or "?", names),
                       "fixAction": "compat_fix", "fixLabel": "授予版本豁免"}
            else:
                it4 = {"id": "compat", "name": "插件版本兼容", "status": "ok",
                       "summary": ("全部兼容" if not ex else "兼容正常（%d 已豁免）" % len(ex)),
                       "detail": "共检查 %d 个声明 engines.dsh 的插件（宿主 %s）。" % (
                           r.get("count", 0), r.get("runtime") or "?"),
                       "fixAction": "", "fixLabel": ""}
        except Exception as e:
            it4 = {"id": "compat", "name": "插件版本兼容", "status": "warn",
                   "summary": "扫描异常", "detail": str(e),
                   "fixAction": "compat_fix", "fixLabel": "重新检查"}
        items.append(it4)
        print("        %s %s — %s" % ("✔" if it4["status"] == "ok" else "⚠", it4["summary"], it4["detail"]))

        # [5/7] Profile 布局、本地 Junction 链接与僵尸锁
        print("  [5/7] 审查 Profile 布局、本地链接与锁文件 ...")
        plugins = u.discover_plugins(cfg)
        broken_links = [p["name"] for p in plugins if p.get("kind") == "link" and not p.get("linked", True)]
        hoisted_ok, hoisted_msg = self._check_pnpm_hoisted(cfg)
        locks = self._detect_stale_lock_files(cfg)
        if broken_links or not hoisted_ok:
            reasons = []
            if broken_links:
                reasons.append("失效链接：%s" % "、".join(broken_links))
            if not hoisted_ok:
                reasons.append(hoisted_msg)
            it5 = {"id": "profile", "name": "Profile 与链接", "status": "bad",
                   "summary": "布局或链接损坏", "detail": "；".join(reasons),
                   "fixAction": "repair_profile", "fixLabel": "修复 Profile"}
        elif locks:
            it5 = {"id": "profile", "name": "Profile 与链接", "status": "warn",
                   "summary": "残留 %d 个锁文件" % len(locks),
                   "detail": "检测到锁文件：%s。" % "、".join(locks),
                   "fixAction": "repair_profile", "fixLabel": "修复 Profile"}
        else:
            it5 = {"id": "profile", "name": "Profile 与链接", "status": "ok",
                   "summary": "全部完整",
                   "detail": "%s，共 %d 个插件链接无断链、无锁文件。" % (hoisted_msg, len(plugins)),
                   "fixAction": "", "fixLabel": ""}
        items.append(it5)
        print("        %s %s" % ("✔" if it5["status"] == "ok" else ("⚠" if it5["status"] == "warn" else "✘"), it5["detail"]))

        # [6/7] 待安装更新包与破甲拦截
        print("  [6/7] 检查待安装 DSH 更新包与冲突 ...")
        installers = u._pending_installers()
        pend_newer = None
        if installers:
            exe = installers[0]
            tver = u._installer_version(exe)
            is_newer = True
            if dsh_ver and tver:
                try:
                    is_newer = u._ver_key(tver) > u._ver_key(dsh_ver)
                except Exception:
                    is_newer = True
            if is_newer:
                pend_newer = (exe, tver)
        if pend_newer:
            exe, tver = pend_newer
            purge_info = u._purge_info()
            blocked, why = u._purge_blocks(purge_info, tver) if purge_info.get("version") else (False, "")
            if blocked:
                it6 = {"id": "pending", "name": "待装更新包", "status": "warn",
                       "summary": "新版 %s 被破甲上限拦截" % (tver or ""),
                       "detail": why, "fixAction": "", "fixLabel": ""}
            else:
                it6 = {"id": "pending", "name": "待装更新包", "status": "warn",
                       "summary": "待安装 %s" % os.path.basename(exe),
                       "detail": "检测到新版安装包（%.0f MB），建议一键接管安装避免目录占用失败。" % (
                           os.path.getsize(exe) / 1048576.0),
                       "fixAction": "fix_dsh_update", "fixLabel": "接管安装"}
        else:
            it6 = {"id": "pending", "name": "待装更新包", "status": "ok",
                   "summary": "无待装包", "detail": "没有遗留待安装的 DSH 更新包。",
                   "fixAction": "", "fixLabel": ""}
        items.append(it6)
        print("        %s %s" % ("✔" if it6["status"] == "ok" else "⚠", it6["summary"]))

        # [7/7] 会话坏消息扫描（缺 id 检测）
        print("  [7/7] 扫描历史会话是否存在缺 id 坏消息 ...")
        node = u._find_node()
        script = u._session_repair_script()
        sess_root = os.path.join(u.dsh_home(cfg), "sessions")
        if not node or not script:
            it8 = {"id": "session", "name": "会话坏消息", "status": "warn",
                   "summary": "缺少 Node / 扫描脚本",
                   "detail": "未找到 node.exe 或 session_repair.mjs，跳过多帧 zstd 会话扫描。",
                   "fixAction": "", "fixLabel": ""}
        elif not os.path.isdir(sess_root):
            it8 = {"id": "session", "name": "会话坏消息", "status": "ok",
                   "summary": "暂无会话目录", "detail": "尚未产生会话记录。",
                   "fixAction": "", "fixLabel": ""}
        else:
            try:
                rows = u._run_session_repair(node, script, "scan", sess_root, timeout=180)
                bad_s = [r for r in rows if r.get("bad")]
                err_s = [r for r in rows if r.get("error")]
                if bad_s:
                    it8 = {"id": "session", "name": "会话坏消息", "status": "bad",
                           "summary": "发现 %d 个坏会话" % len(bad_s),
                           "detail": "共扫描 %d 个会话，其中 %d 个含缺 id 坏消息（打开会报历史加载失败），可一键备份并修复。" % (
                               len(rows), len(bad_s)),
                           "fixAction": "session_health", "fixLabel": "备份并修复会话"}
                elif err_s:
                    it8 = {"id": "session", "name": "会话坏消息", "status": "warn",
                           "summary": "%d 个会话读失败" % len(err_s),
                           "detail": "共扫描 %d 个会话，无缺 id 问题，但有 %d 个文件无法读取。" % (len(rows), len(err_s)),
                           "fixAction": "session_health", "fixLabel": "查看详情"}
                else:
                    it8 = {"id": "session", "name": "会话坏消息", "status": "ok",
                           "summary": "%d 个会话全部健康" % len(rows),
                           "detail": "未发现任何缺 id 损坏消息，历史回放安全。",
                           "fixAction": "", "fixLabel": ""}
            except Exception as e:
                it8 = {"id": "session", "name": "会话坏消息", "status": "warn",
                       "summary": "扫描失败/超时", "detail": str(e),
                       "fixAction": "session_health", "fixLabel": "单独扫描"}
        items.append(it8)
        print("        %s %s — %s" % ("✔" if it8["status"] == "ok" else ("⚠" if it8["status"] == "warn" else "✘"), it8["summary"], it8["detail"]))

        score, ok_n, warn_n, bad_n = self._calc_score(items)
        now_iso = time.strftime("%Y-%m-%d %H:%M:%S")
        report = {
            "checkedAt": time.time(),
            "checkedIso": now_iso,
            "score": score,
            "okCount": ok_n,
            "warnCount": warn_n,
            "badCount": bad_n,
            "items": items,
        }
        try:
            u.save_state({"fullHealth": report})
            if cfg.get("healthRemindSnoozeUntil"):
                cfg["healthRemindSnoozeUntil"] = 0
                u.save_config(cfg)
        except Exception:
            pass

        print("  " + "-" * 62)
        print("  ✔ 全面体检完成：健康评分 %d/100（正常 %d · 提醒 %d · 异常 %d）"
              % (score, ok_n, warn_n, bad_n))
        print("  " + "=" * 62)

        self._mgr.emit_health_report(report)
        return 0 if bad_n == 0 else 1

    def set_health_remind_days(self, days):
        try:
            d = max(0, int(days))
            cfg = self._u.load_config()
            cfg["healthRemindDays"] = d
            cfg["healthRemindSnoozeUntil"] = 0
            self._u.save_config(cfg)
            msg = "已关闭定期体检提醒" if d == 0 else ("已设置为每 %d 天提醒一次体检" % d)
            return {"ok": True, "msg": msg}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def snooze_health_reminder(self, hours=24):
        try:
            h = max(1, int(hours))
            cfg = self._u.load_config()
            cfg["healthRemindSnoozeUntil"] = time.time() + h * 3600
            self._u.save_config(cfg)
            return {"ok": True, "msg": "好的，将在 %d 小时后再提醒你体检" % h}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_lang(self, lang):
        """Switch and persist UI language ('zh-CN' or 'en')."""
        try:
            lk = "en" if str(lang or "").lower().startswith("en") else "zh-CN"
            cfg = self._u.load_config()
            cfg["uiLang"] = lk
            self._u.save_config(cfg)
            fun, cnt, newly = self._mutate_fun(lambda _f, _s: None, lang=lk)
            return {
                "ok": True,
                "uiLang": lk,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lk),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_theme(self, theme):
        try:
            t = "light" if theme == "light" else "dark"
            cfg = self._u.load_config()
            changed = (cfg.get("uiTheme") or "dark") != t
            cfg["uiTheme"] = t
            self._u.save_config(cfg)
            title = getattr(self._u, "APP_TITLE", "DSH 工具箱")
            _set_win_titlebar_dark(title, dark=(t == "dark"))
            newly = []
            if changed:
                _, _, newly = self._mutate_fun(lambda fun, _st: fun.__setitem__("themeSwitches", int(fun.get("themeSwitches") or 0) + 1))
            return {"ok": True, "newlyUnlocked": newly}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def record_pat(self, muted=False):
        try:
            is_muted = bool(muted)
            def _inc(fun, st):
                cnt = int(st.get("jiminaiPats") or 0) + 1
                fun["maxPats"] = max(int(fun.get("maxPats") or 0), cnt)
                if is_muted:
                    fun["quietPat"] = True
                return {"pats": cnt}
            fun, cnt, newly = self._mutate_fun(_inc)
            return {"ok": True, "count": cnt, "newlyUnlocked": newly}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def beg_reduce_pats(self, delta=1):
        """向基米奈撒娇乞求减少摸头次数（1~100，最低归 0）。"""
        try:
            req = max(1, min(100, int(delta or 1)))
            info = {"deducted": 0, "begCount": 0}
            def _dec(fun, st):
                cur = int(st.get("jiminaiPats") or 0)
                d = min(cur, req)
                nxt = max(0, cur - d)
                bc = int(fun.get("begCount") or 0) + 1
                fun["begCount"] = bc
                if cur == 0:
                    fun["zeroBeg"] = True
                info["deducted"] = d
                info["begCount"] = bc
                return {"pats": nxt}
            lang = self._lang()
            fun, cnt, newly = self._mutate_fun(_dec, lang=lang)
            if info["deducted"] == 0:
                reply = (
                    "Hey! The counter is already 0 — any lower and I'd owe you headpats!"
                    if lang == "en"
                    else "喂！次数已经是 0 啦，再减本喵就要倒欠你摸头了喵！(｀・ω・´)"
                )
            else:
                reply = dsh_fun.pick_beg_reply(info["begCount"], info["deducted"], lang=lang)
            return {
                "ok": True,
                "count": cnt,
                "deducted": info["deducted"],
                "reply": reply,
                "newlyUnlocked": newly,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def reset_pats(self):
        """Reset headpat counter to 0 while preserving achievements & historical max."""
        try:
            lang = self._lang()
            def _rst(fun, _st):
                fun["patResets"] = int(fun.get("patResets") or 0) + 1
                return {"pats": 0}
            fun, cnt, newly = self._mutate_fun(_rst, lang=lang)
            reply = (
                "Time rewound! Counter reset to 0, though I still secretly remember every pat ♥"
                if lang == "en"
                else "时光倒流完成！计数已清零，不过本喵偷偷记着你以前有多爱撸猫哦 ♥"
            )
            return {
                "ok": True,
                "count": cnt,
                "reply": reply,
                "newlyUnlocked": newly,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def daily_checkin(self):
        """Daily check-in with streak tracking and fortune draw."""
        try:
            lang = self._lang()
            today = dsh_fun._today_str()
            already = {"val": False}
            def _chk(fun, _st):
                days = list(fun.get("checkinDays") or [])
                if today in days:
                    already["val"] = True
                else:
                    days.append(today)
                    fun["checkinDays"] = sorted(set(days))[-400:]
                    fun["checkinTotal"] = max(int(fun.get("checkinTotal") or 0) + 1, len(fun["checkinDays"]))
                if dsh_fun.get_today_fortune(today, lang=lang).get("isTop"):
                    fun["gotTopFortune"] = True
            fun, cnt, newly = self._mutate_fun(_chk, lang=lang)
            payload = dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang)
            return {
                "ok": True,
                "alreadyChecked": already["val"],
                "fortune": payload["fortune"],
                "fun": payload,
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def record_fun_event(self, event_name):
        """Record lightweight frontend achievement triggers."""
        try:
            lang = self._lang()
            ev = str(event_name or "").strip()
            def _ev(fun, _st):
                if ev == "egg_modal":
                    fun["eggOpens"] = int(fun.get("eggOpens") or 0) + 1
                elif ev == "log_read":
                    fun["logReads"] = int(fun.get("logReads") or 0) + 1
            fun, cnt, newly = self._mutate_fun(_ev, lang=lang)
            return {
                "ok": True,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def get_fun_center(self):
        """Return localized Achievement Hall, check-in, and holiday collection payload."""
        try:
            lang = self._lang()
            fun, cnt, newly = self._mutate_fun(lambda _f, _s: None, lang=lang)
            return {
                "ok": True,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_affection_tier(self, tier=0):
        """Switch affection tier override (0=auto, 1~5=locked tier) once maxPats >= 1000."""
        try:
            lang = self._lang()
            t = int(tier or 0)
            if t < 0 or t > 5:
                return {"ok": False, "msg": "Invalid tier" if lang == "en" else "无效的好感挡位"}
            denied = {"val": False, "maxPats": 0}
            def _set(fun, st):
                mp = max(int(fun.get("maxPats") or 0), int(st.get("jiminaiPats") or 0))
                denied["maxPats"] = mp
                if t != 0 and mp < 1000:
                    denied["val"] = True
                    return
                fun["affectionOverride"] = t
                if t != 0:
                    fun["affectionSwitched"] = True
            fun, cnt, newly = self._mutate_fun(_set, lang=lang)
            if denied["val"]:
                msg = (
                    "Reach 1,000 lifetime headpats to unlock tier switching (%d/1000)" % denied["maxPats"]
                    if lang == "en"
                    else "历史最高摸头达 1000 次解锁全挡位切换（当前最高 %d/1000）" % denied["maxPats"]
                )
                return {"ok": False, "msg": msg}
            return {
                "ok": True,
                "tier": t,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_pat_sound(self, enabled):
        try:
            cfg = self._u.load_config()
            cfg["patSound"] = bool(enabled)
            self._u.save_config(cfg)
            return {"ok": True, "enabled": cfg["patSound"]}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_autoupdate(self, enabled):
        u = self._u
        try:
            if enabled:
                u.action_enable()
            else:
                u.action_disable()
            return {"ok": True, "msg": "已开启开机自动更新" if enabled else "已关闭开机自动更新"}
        except Exception as e:
            return {"ok": False, "msg": "切换失败：%s" % e}

    def set_post_update(self, post_health, auto_start):
        u = self._u
        try:
            cfg = u.load_config()
            cfg["postUpdateHealth"] = bool(post_health)
            cfg["autoStartDsh"] = bool(auto_start)
            u.save_config(cfg)
            return {
                "ok": True,
                "msg": "已保存：自动体检 %s · 自动开 DSH %s"
                % ("开" if cfg["postUpdateHealth"] else "关",
                   "开" if cfg["autoStartDsh"] else "关"),
            }
        except Exception as e:
            return {"ok": False, "msg": "保存失败：%s" % e}

    def toggle_asr(self, want_on):
        u = self._u
        try:
            if not want_on:
                pids = u.asr_stop()
                return {
                    "ok": True,
                    "msg": "本地语音识别已停止%s"
                    % ("（结束进程 %s）" % ", ".join(map(str, pids)) if pids else ""),
                }
            if u.asr_health():
                return {"ok": True, "msg": "本地语音识别已在运行"}
            # 未运行时调用 action_asr_toggle 不会触发 input()，会直接修复配置并启动 start-asr.cmd
            # 注意不覆写全局 sys.stdout，避免与正在运行的后台任务流式输出冲突
            u.action_asr_toggle()
            return {"ok": True, "msg": "已拉起本地语音识别服务（首次加载模型约需数十秒）"}
        except Exception as e:
            return {"ok": False, "msg": "语音识别切换失败：%s" % e}

    def start_dsh(self):
        u = self._u
        try:
            cfg = u.load_config()
            ok, msg = u.start_dsh(cfg)
            return {"ok": bool(ok), "msg": msg}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def open_path(self, kind):
        u = self._u
        cfg = u.load_config()
        mapping = {
            "portable": u.PORTABLE,
            "startup": u.STARTUP_DIR,
            "dsh_dir": u._dsh_install_dir(cfg) or cfg.get("dshDir") or "",
            "config": u.CONFIG_PATH,
        }
        target = mapping.get(kind, "")
        if not target or not os.path.exists(target):
            return {"ok": False, "msg": "目标路径不存在：%s" % target}
        try:
            os.startfile(target)
            return {"ok": True, "path": target}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def open_plugin_dir(self, plugin_name):
        """安全打开指定插件的本地源码目录（link 插件优先直达源目录）。"""
        u = self._u
        name = str(plugin_name or "").strip()
        if not name:
            return {"ok": False, "msg": "未指定插件名"}
        cfg = u.load_config()
        target = ""
        for p in u.discover_plugins(cfg):
            if p.get("name") == name:
                target = p.get("linkPath") or p.get("dir") or ""
                break
        if not target:
            cand = os.path.join(u.profile_dir(cfg), "node_modules", name)
            if os.path.isdir(cand):
                target = cand
        if not target or not os.path.isdir(target):
            return {"ok": False, "msg": "找不到插件目录：%s" % (target or name)}
        try:
            lang = self._lang()
            os.startfile(target)
            fun, cnt, newly = self._mutate_fun(lambda f, _s: f.__setitem__("dirOpens", int(f.get("dirOpens") or 0) + 1), lang=lang)
            return {
                "ok": True,
                "path": target,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def open_github_repo(self, repo_slug):
        """Open a plugin's GitHub repository in the default browser."""
        slug = str(repo_slug or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
            return {"ok": False, "msg": "Invalid GitHub repository slug"}
        url = "https://github.com/" + slug
        try:
            lang = self._lang()
            webbrowser.open(url)
            fun, cnt, newly = self._mutate_fun(lambda f, _s: f.__setitem__("githubOpens", int(f.get("githubOpens") or 0) + 1), lang=lang)
            return {
                "ok": True,
                "url": url,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_ignored_plugins(self, names):
        """Save ignored plugin list to config.json -> ignore."""
        try:
            lang = self._lang()
            cleaned = []
            seen = set()
            for n in (names or []):
                s = str(n or "").strip()
                if s and s not in seen:
                    seen.add(s)
                    cleaned.append(s)
            cfg = self._u.load_config()
            cfg["ignore"] = cleaned
            self._u.save_config(cfg)
            if lang == "en":
                msg = "Cleared ignore list" if not cleaned else ("Saved ignore list (%d plugin(s))" % len(cleaned))
            else:
                msg = "已清空忽略列表" if not cleaned else ("已保存忽略列表（共 %d 个插件）" % len(cleaned))
            fun, cnt, newly = self._mutate_fun(lambda f, _s: f.__setitem__("configEdits", int(f.get("configEdits") or 0) + 1), lang=lang)
            return {
                "ok": True,
                "msg": msg,
                "fun": dsh_fun.build_fun_payload(fun, current_pats=cnt, lang=lang),
                "newlyUnlocked": newly,
            }
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    @staticmethod
    def _read_tail_smart(path, max_lines=100):
        """逐行智能解码日志文件：优先 UTF-8，遇到 cmd/bat 写入的 GBK/GB18030 自动回退，彻底杜绝乱码。"""
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "rb") as f:
                raw_lines = f.read().splitlines()
        except Exception:
            return []
        out = []
        for b in raw_lines[-max_lines:]:
            try:
                out.append(b.decode("utf-8"))
            except UnicodeDecodeError:
                try:
                    out.append(b.decode("gb18030"))
                except Exception:
                    out.append(b.decode("utf-8", errors="replace"))
        return out

    def get_logs(self):
        u = self._u
        en = (self._lang() == "en")
        startup_log = os.path.join(u.PORTABLE, "dsh-startup.log")
        return {
            "auto": "\n".join(self._read_tail_smart(u.AUTO_LOG, 100)) or ("(No auto-update log yet)" if en else "（暂无自动更新日志）"),
            "manual": "\n".join(self._read_tail_smart(u.MANUAL_LOG, 100)) or ("(No manual update log yet)" if en else "（暂无手动更新日志）"),
            "startup": "\n".join(self._read_tail_smart(startup_log, 80)) or ("(No startup log yet)" if en else "（暂无开机启动日志）"),
        }

    def preview_update_prompt(self):
        en = (self._lang() == "en")
        try:
            self._u.spawn_detached(["--preview-update-prompt"])
            return {"ok": True, "msg": "Opened update prompt preview (safe mode)" if en else "已弹出开机更新确认小窗（安全预览模式）"}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def answer_prompt(self, value):
        self._mgr.answer_prompt(value)
        return {"ok": True}

    def run_action(self, action_id, label="", payload=None):
        u = self._u
        payload = payload or {}

        actions = {
            "full_health_check": lambda: self._run_full_health_check(),
            "check_everything": lambda: u.action_check_everything(),
            "update_everything": lambda: u.action_update_everything(
                assume_yes=False, force=bool(payload.get("force", False))
            ),
            "check_dsh_update": lambda: u.action_check_dsh_client_update(),
            "upgrade_dsh_client": lambda: u.action_upgrade_dsh_client(
                assume_yes=False, force=bool(payload.get("force", False))
            ),
            "check_all": lambda: u.action_check(update=False),
            "update_all": lambda: u.action_check(update=True),
            "update_one": lambda: u.action_update_one(str(payload.get("name") or "")),
            "repair_profile": lambda: u.action_repair(quiet=False),
            "cookie_clean": lambda: u.action_cookie_clean(),
            "compat_fix": lambda: u.action_compat_fix(),
            "runtime_check": lambda: u.action_runtime_check(),
            "session_health": lambda: u.action_session_health(),
            "purge_health": lambda: u.action_purge_health(),
            "purge_reinstall": lambda: u.action_purge_reinstall(assume_yes=False),
            "fix_dsh_update": lambda: u.action_fix_dsh_update(
                assume_yes=False, force=bool(payload.get("force", False))
            ),
        }
        fn = actions.get(action_id)
        if fn is None:
            return {"started": False, "error": "未知操作：" + str(action_id)}
        return self._mgr.start_task(label or action_id, fn, action_id=action_id)


def _load_html(updater, name="index.html"):
    candidates = [
        os.path.join(updater.RES, "ui", name),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", name),
    ]
    for p in candidates:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    raise FileNotFoundError("找不到界面文件 ui/" + name)


def launch_update_prompt(updater, outdated_items, timeout_sec=90, preview=False):
    """开机发现可更新插件时的现代置顶确认弹窗 → True=立即关闭 DSH 并更新，False=跳过/超时。"""
    _enable_dpi_awareness()
    _install_no_console_patch()
    import webview

    html = _load_html(updater, "update_prompt.html")
    cfg = updater.load_config()
    theme = cfg.get("uiTheme") or "dark"
    lang = _detect_default_lang(cfg)
    bg = "#f1f5fb" if theme == "light" else "#0b1120"
    title = "DSH Toolbox · Plugin Updates" if lang == "en" else "DSH 工具箱 · 发现插件更新"

    icon_b64 = ""
    for p in (os.path.join(updater.RES, "icon.png"),
              os.path.join(updater.PORTABLE, "src", "icon.png")):
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    icon_b64 = "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
                break
            except Exception:
                pass

    items = []
    if isinstance(outdated_items, int):
        count = outdated_items
    else:
        for r in (outdated_items or []):
            items.append({
                "name": r.get("name") or "",
                "version": r.get("version") or "—",
                "best": r.get("best") or r.get("latest") or "?",
                "source": r.get("source") or "npm",
                "kind": r.get("kind") or "npm",
            })
        count = len(items)

    result = {"yes": False}
    win_ref = {"win": None}

    class _PromptApi:
        def get_info(self):
            return {
                "uiTheme": theme,
                "uiLang": _detect_default_lang(cfg),
                "iconDataUrl": icon_b64,
                "count": count,
                "items": items,
                "timeoutSec": int(timeout_sec),
                "autoStartDsh": bool(cfg.get("autoStartDsh", True)),
                "preview": bool(preview),
            }

        def choose(self, yes):
            result["yes"] = bool(yes)
            w = win_ref["win"]
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
            return {"ok": True}

    win_w = 540
    win_h = min(520, max(370, 295 + len(items) * 48))
    pos_x = None
    pos_y = None
    if os.name == "nt":
        try:
            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
            wa = _RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0):
                # 计算工作区中心（兼容常见 100%~150% DPI）
                scr_w = wa.right - wa.left
                scr_h = wa.bottom - wa.top
                pos_x = max(20, int(wa.left + (scr_w - win_w) // 2))
                pos_y = max(20, int(wa.top + (scr_h - win_h) // 2))
        except Exception:
            pos_x = pos_y = None

    win = webview.create_window(
        title=title,
        html=html,
        js_api=_PromptApi(),
        width=win_w,
        height=win_h,
        x=pos_x,
        y=pos_y,
        resizable=False,
        on_top=True,
        background_color=bg,
        text_select=False,
    )
    win_ref["win"] = win

    def _on_shown():
        _set_win_titlebar_dark(title, dark=(theme == "dark"))

    win.events.shown += _on_shown

    # Python 侧超时强关守护，确保绝不会卡死开机后台流程
    guard = threading.Timer(float(timeout_sec) + 3.0, lambda: win.destroy())
    guard.daemon = True
    guard.start()

    icon_ico = os.path.join(updater.RES, "icon.ico")
    if not os.path.isfile(icon_ico):
        icon_ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
    start_kwargs = {
        "gui": "edgechromium",
        "private_mode": True,
        "debug": False,
    }
    if os.path.isfile(icon_ico):
        start_kwargs["icon"] = icon_ico

    try:
        webview.start(**start_kwargs)
    except TypeError:
        start_kwargs.pop("icon", None)
        webview.start(**start_kwargs)
    finally:
        guard.cancel()

    return bool(result["yes"])


def launch_gui(updater):
    """启动 DSH 工具箱现代桌面窗口。成功返回 0。"""
    _enable_dpi_awareness()
    app_title = getattr(updater, "APP_TITLE", "DSH 工具箱")
    if _focus_existing_window(app_title):
        return 0
    _install_no_console_patch()
    import webview

    html = _load_html(updater)
    mgr = _TaskManager()
    api = ToolboxApi(updater, mgr)

    cfg = updater.load_config()
    theme = cfg.get("uiTheme") or "dark"
    lang = _detect_default_lang(cfg)
    bg = "#f1f5fb" if theme == "light" else "#0b1120"

    # Inline icons, theme & language into initial HTML for 0ms first-paint
    html = html.replace('<html lang="zh-CN">', '<html lang="%s" data-theme="%s">' % (lang, theme), 1)
    if api._icon_b64:
        html = html.replace('<img id="brandIcon" alt="DSH" />',
                            '<img id="brandIcon" src="%s" alt="DSH" />' % api._icon_b64, 1)
    if api._jiminai_b64:
        html = html.replace(
            '<img id="sideJiminaiAva" class="jiminai-mini-ava" alt="基米奈" title="点我直接摸摸头~" />',
            '<img id="sideJiminaiAva" class="jiminai-mini-ava" src="%s" alt="Jiminai" title="Pat me~" />' % api._jiminai_b64,
            1,
        )
    preload_js = "<script>window.__PRELOADED_ASSETS__=%s;</script>" % json.dumps({
        "iconDataUrl": api._icon_b64,
        "jiminaiAvatarUrl": api._jiminai_b64,
        "uiTheme": theme,
        "uiLang": lang,
    }, ensure_ascii=False)
    html = html.replace("</head>", preload_js + "\n</head>", 1)

    win = webview.create_window(
        title=app_title,
        html=html,
        js_api=api,
        width=1160,
        height=760,
        min_size=(920, 620),
        background_color=bg,
        text_select=False,
    )

    mgr.attach(win)

    def _on_shown():
        _set_win_titlebar_dark(app_title, dark=(theme == "dark"))

    def _on_closed():
        mgr.detach()

    win.events.shown += _on_shown
    win.events.closed += _on_closed

    icon_ico = os.path.join(updater.RES, "icon.ico")
    if not os.path.isfile(icon_ico):
        icon_ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
    start_kwargs = {
        "gui": "edgechromium",
        "private_mode": True,
        "debug": False,
    }
    if os.path.isfile(icon_ico):
        start_kwargs["icon"] = icon_ico

    try:
        webview.start(**start_kwargs)
    except TypeError:
        # 兼容旧版 pywebview 不接受 icon 参数的情况
        start_kwargs.pop("icon", None)
        webview.start(**start_kwargs)
    finally:
        mgr.detach()
    return 0
