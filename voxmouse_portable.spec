# -*- mode: python ; coding: utf-8 -*-
"""声鼠 VoxMouse · 免安装单文件版 PyInstaller 配置。"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "config.default.json"), "."),
    (str(ROOT / "assets" / "fonts" / "MiSans-Regular.ttf"), "assets/fonts"),
    (str(ROOT / "assets" / "fonts" / "MiSans-Medium.ttf"), "assets/fonts"),
    (str(ROOT / "assets" / "fonts" / "MiSans-Demibold.ttf"), "assets/fonts"),
    (str(ROOT / "assets" / "images" / "mi_mouse_angled.png"), "assets/images"),
    (str(ROOT / "assets" / "icons" / "app.ico"), "assets/icons"),
    (str(ROOT / "assets" / "icons" / "tray_idle.png"), "assets/icons"),
    (str(ROOT / "assets" / "icons" / "tray_voice.png"), "assets/icons"),
    (str(ROOT / "assets" / "icons" / "tray_gesture.png"), "assets/icons"),
    (str(ROOT / "assets" / "icons" / "tray_offline.png"), "assets/icons"),
]

binaries = [
    (str(ROOT / "src" / "mouse_voice" / "protocol" / "bin" / "libopus-0.dll"), "mouse_voice/protocol/bin"),
]

hiddenimports = ["pystray._win32", "PIL._tkinter_finder"]

for pkg in ("webview", "sounddevice", "winrt", "clr_loader", "pythonnet"):
    try:
        p_datas, p_bins, p_hidden = collect_all(pkg)
        datas += p_datas
        binaries += p_bins
        hiddenimports += p_hidden
    except Exception:
        pass

hiddenimports += collect_submodules("mouse_voice")

a = Analysis(
    [str(ROOT / "run_voxmouse.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "scipy", "pandas", "pytest", "IPython"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="声鼠_VoxMouse_v1.0.0_免安装版",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "icons" / "app.ico"),
)
