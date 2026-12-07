"""声鼠 VoxMouse 桌面 UI、零焦点浮窗 HUD 与设置界面模块。"""

from __future__ import annotations

from typing import Any

from .hud_overlay import HudOverlay, format_hotkey_caps
from .tray import TrayController, load_tray_icons

_LAZY_SETTINGS_EXPORTS = {
    "SettingsBridge",
    "build_settings_html",
    "open_settings_window",
    "run_settings_app",
}

__all__ = [
    "TrayController",
    "load_tray_icons",
    "HudOverlay",
    "format_hotkey_caps",
    "SettingsBridge",
    "build_settings_html",
    "open_settings_window",
    "run_settings_app",
]


def __getattr__(name: str) -> Any:
    """按需延迟导入 settings_app，避免 `python -m mouse_voice.ui.settings_app` 产生 runpy RuntimeWarning。"""
    if name in _LAZY_SETTINGS_EXPORTS:
        from . import settings_app

        return getattr(settings_app, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
