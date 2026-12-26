# -*- coding: utf-8 -*-
"""打包成 Windows 单文件 exe（PyInstaller onefile）。

用法（在已装好 pyinstaller + pywebview + pillow 的环境中运行）：
    python src/build.py                 # 打包「DSH Toolbox」至 dist/dsh-toolbox.exe
    python src/build.py --icon-only     # 只重新生成 icon.ico
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIST = os.path.join(ROOT, "dist")
BUILD = os.path.join(ROOT, "build")
ICON_PNG = os.path.join(HERE, "icon.png")
ICON_ICO = os.path.join(HERE, "icon.ico")

TARGETS = {
    "plugins": ("dsh_plugins_updater.py", "dsh-toolbox"),
}


def make_icon():
    """PNG -> 多尺寸 ICO。三步都不能省，否则某些尺寸会出现绿边/变形。"""
    from PIL import Image

    src = Image.open(ICON_PNG).convert("RGBA")
    alpha = src.getchannel("A")

    # 1) 去色键：把全透明像素的 RGB 刷成白色，
    #    否则缩放插值会把残留的键色（绿幕）混进描边，深色任务栏上泛绿边。
    zero = alpha.point(lambda a: 255 if a == 0 else 0)
    white = Image.new("RGB", src.size, (255, 255, 255))
    rgb = Image.composite(white, src.convert("RGB"), zero)
    clean = rgb.convert("RGBA")
    clean.putalpha(alpha)

    # 2) 裁边 + 方形化 + 四周留白（居中贴到正方形透明画布，不拉伸变形）
    bbox = alpha.getbbox()
    if bbox:
        clean = clean.crop(bbox)
    w, h = clean.size
    side = max(w, h)
    pad = max(2, int(round(side * 0.07)))      # 留 7% 边距，小尺寸不贴边
    canvas = Image.new("RGBA", (side + 2 * pad, side + 2 * pad), (0, 0, 0, 0))
    canvas.paste(clean, (pad + (side - w) // 2, pad + (side - h) // 2), clean)

    # 3) 先升采样到 256 作母版，再让 Pillow 逐级下采样
    master = canvas.resize((256, 256), Image.LANCZOS)
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    master.save(ICON_ICO, format="ICO", sizes=sizes)
    print("[icon] %s -> %s" % (ICON_PNG, ICON_ICO))


def build_one(target):
    entry_name, exe_name = TARGETS[target]
    entry = os.path.join(HERE, entry_name)
    os.makedirs(DIST, exist_ok=True)
    os.makedirs(BUILD, exist_ok=True)

    is_gui = (target == "plugins")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--onefile",
        "--windowed" if is_gui else "--console",
        "--name", exe_name,
        "--icon", ICON_ICO,
        "--distpath", DIST,
        "--workpath", BUILD,
        "--specpath", BUILD,
        # 内置一份 icon.png / icon.ico，作为 GUI 图标与「修复插件图标」的兜底素材
        "--add-data", "%s%s." % (ICON_PNG, os.pathsep),
        "--add-data", "%s%s." % (ICON_ICO, os.pathsep),
        # 会话体检/修复用的 Node 脚本（Python 没有 zstd，解压多帧要靠 node）
        "--add-data", "%s%s." % (os.path.join(HERE, "session_repair.mjs"), os.pathsep),
        # 保守排除：只用得到 urllib/subprocess/ctypes 等标准库。
        # 注意：绝不能排 email —— urllib 依赖它。
        "--exclude-module", "tkinter",
    ]
    if is_gui:
        ui_html = os.path.join(HERE, "ui", "index.html")
        prompt_html = os.path.join(HERE, "ui", "update_prompt.html")
        jiminai_png = os.path.join(HERE, "jiminai_avatar.png")
        sfx_dir = os.path.join(HERE, "sfx")
        cmd += [
            "--add-data", "%s%sui" % (ui_html, os.pathsep),
            "--add-data", "%s%sui" % (prompt_html, os.pathsep),
            "--add-data", "%s%s." % (jiminai_png, os.pathsep),
            "--add-data", "%s%ssfx" % (sfx_dir, os.pathsep),
            "--hidden-import", "dsh_gui",
            "--hidden-import", "dsh_fun",
            "--hidden-import", "webview",
            "--hidden-import", "webview.platforms.winforms",
            "--hidden-import", "webview.platforms.edgechromium",
            "--hidden-import", "clr",
            "--hidden-import", "pythonnet",
            "--exclude-module", "PyQt5",
            "--exclude-module", "PyQt6",
            "--exclude-module", "PySide2",
            "--exclude-module", "PySide6",
            "--exclude-module", "gi",
        ]
    cmd.append(entry)
    print("[build] " + " ".join(cmd))
    rc = subprocess.call(cmd)
    if rc != 0:
        print("[build] %s 失败，返回码 %s" % (target, rc))
        return rc

    exe = os.path.join(DIST, exe_name + ".exe")
    if os.path.isfile(exe):
        print("[build] 产物: %s (%.1f MB)" % (exe, os.path.getsize(exe) / 1048576.0))
    else:
        print("[build] 没找到产物 exe: %s" % exe)
        return 1
    return 0


if __name__ == "__main__":
    if "--icon-only" in sys.argv:
        make_icon()
        sys.exit(0)

    target = "plugins"
    if "--target" in sys.argv:
        target = sys.argv[sys.argv.index("--target") + 1]
    names = list(TARGETS) if target == "all" else [target]
    for t in names:
        if t not in TARGETS:
            print("未知目标：%s（可选：%s / all）" % (t, " / ".join(TARGETS)))
            sys.exit(2)

    # 图标已生成过就别再重造：重造要 Pillow，而打包用的 pylibs 里那份
    # Pillow 与当前解释器版本不一定对得上（2026-12-14 实测报 'Img' 无 getchannel）。
    if ("--icon-only" in sys.argv) or not os.path.isfile(ICON_ICO):
        make_icon()
    else:
        print("[build] 复用已有图标：%s" % ICON_ICO)
    rc = 0
    for t in names:
        rc = build_one(t) or rc
    sys.exit(rc)
