# -*- mode: python ; coding: utf-8 -*-
"""声鼠 VoxMouse · 标准图形化安装向导 Setup.exe 打包配置。"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "dist" / "声鼠_VoxMouse_v1.0.0_win64.zip"), "payload"),
    (str(ROOT / "assets" / "icons" / "app.ico"), "assets/icons"),
]
binaries = []
hiddenimports = []

for pkg in ("webview", "clr_loader", "pythonnet"):
    try:
        p_datas, p_bins, p_hidden = collect_all(pkg)
        datas += p_datas
        binaries += p_bins
        hiddenimports += p_hidden
    except Exception:
        pass

a = Analysis(
    [str(ROOT / "installer" / "setup_gui.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "numpy", "PIL", "sounddevice", "winrt", "pystray", "matplotlib", "scipy", "pandas"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="声鼠_VoxMouse_v1.0.0_安装版Setup",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "icons" / "app.ico"),
)
