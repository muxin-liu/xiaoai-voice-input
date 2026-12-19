"""声鼠 VoxMouse 极简低透明度毛玻璃桌面悬浮 HUD（纯 Win32 分层窗口 + Pillow/NumPy 渲染）。

核心保证：
1. 彻底移除语音输入 HUD：`VOICE_ACTIVE` 时绝不显示悬浮窗，仅在四向手势（`GESTURE_ARMED` / `GESTURE_DIR` / 命中确认）与严重异常（`ERROR`）时呈现；
2. 零焦点抢占：窗口样式固定为 `WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT`，
   严格以 `SWP_NOACTIVATE` 显示，拦截 `WM_MOUSEACTIVATE -> MA_NOACTIVATE` 与 `WM_NCHITTEST -> HTTRANSPARENT`；
3. 待机零 CPU：独立 Win32 消息循环线程，隐藏时立刻关闭 `WM_TIMER`；
4. 极简低透明度真毛玻璃（HyperOS 45% 通透方案）：四枚独立圆角卡片环绕中心微细圆点，卡片之间 100% 透明无遮挡；
   通过 Win32 `BitBlt` 极速采样桌面背景并施加柔和 `GaussianBlur(radius=7)` 与 45% 低透明度中性底色，
   自动适配深/浅桌面；抓屏不可用时优雅回退轻盈半透明毛玻璃；
5. 丝滑驻留确认反馈：响应 `gesture.preview` 的 `progress`（0.0~1.0），在聚焦卡片底部内缘绘制 `2.5px` Miuix 澎湃蓝（`#3482FF`）圆角进度条，
   拉回中心重置为 `0.0` 并以微弱中心圆环提示已安全取消锁定。
"""

from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
import logging
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from mouse_voice.core.config import get_project_root
from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState, GestureDir

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Win32 API 常量与 64 位安全绑定
# ---------------------------------------------------------------------------

WS_POPUP = 0x80000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

HUD_EX_STYLE = (
    WS_EX_LAYERED
    | WS_EX_TOPMOST
    | WS_EX_TOOLWINDOW
    | WS_EX_NOACTIVATE
    | WS_EX_TRANSPARENT
)

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOOWNERZORDER = 0x0200

WM_DESTROY = 0x0002
WM_NCHITTEST = 0x0084
WM_MOUSEACTIVATE = 0x0021
WM_TIMER = 0x0113
WM_APP_SYNC = 0x8001
WM_APP_QUIT = 0x8002

MA_NOACTIVATE = 3
HTTRANSPARENT = -1

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01

DIB_RGB_COLORS = 0
BI_RGB = 0
SRCCOPY = 0x00CC0020
LOGPIXELSX = 88
MONITOR_DEFAULTTONEAREST = 2
ERROR_CLASS_ALREADY_EXISTS = 1410

TIMER_ANIM_ID = 1
ANIM_INTERVAL_MS = 16  # ~60 FPS 丝滑跟手（隐藏时关闭定时器，待机 0% CPU）

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE

_user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM

_user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_user32.UnregisterClassW.restype = wintypes.BOOL

_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND

_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL

_user32.DefWindowProcW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
_user32.DefWindowProcW.restype = LRESULT

_user32.GetMessageW.argtypes = [
    ctypes.POINTER(MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
_user32.GetMessageW.restype = wintypes.BOOL

_user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL

_user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
_user32.DispatchMessageW.restype = LRESULT

_user32.PostMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
_user32.PostMessageW.restype = wintypes.BOOL

_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None

_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL

_user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL

_user32.SetTimer.argtypes = [
    wintypes.HWND,
    ctypes.c_size_t,
    wintypes.UINT,
    ctypes.c_void_p,
]
_user32.SetTimer.restype = ctypes.c_size_t

_user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
_user32.KillTimer.restype = wintypes.BOOL

_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC

_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int

_user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND,
    wintypes.HDC,
    ctypes.POINTER(POINT),
    ctypes.POINTER(SIZE),
    wintypes.HDC,
    ctypes.POINTER(POINT),
    wintypes.COLORREF,
    ctypes.POINTER(BLENDFUNCTION),
    wintypes.DWORD,
]
_user32.UpdateLayeredWindow.restype = wintypes.BOOL

_user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL

_user32.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
_user32.MonitorFromPoint.restype = wintypes.HMONITOR

_user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
_user32.GetMonitorInfoW.restype = wintypes.BOOL

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int

if hasattr(_user32, "GetDpiForWindow"):
    _user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    _user32.GetDpiForWindow.restype = wintypes.UINT

_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC

_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL

_gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(BITMAPINFO),
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP

_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ

_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL

_gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
_gdi32.BitBlt.restype = wintypes.BOOL

_gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
_gdi32.GetDeviceCaps.restype = ctypes.c_int


# ---------------------------------------------------------------------------
# 辅助函数：枚举、Win32 屏幕采样、DPI、热键友好格式化与字体缓存
# ---------------------------------------------------------------------------


def _coerce_state(raw: Any) -> AppState:
    if isinstance(raw, AppState):
        return raw
    if isinstance(raw, str):
        try:
            return AppState(raw)
        except ValueError:
            pass
    return AppState.DISCONNECTED


def _coerce_dir(raw: Any) -> GestureDir:
    if isinstance(raw, GestureDir):
        return raw
    if isinstance(raw, str):
        try:
            return GestureDir(raw.lower())
        except ValueError:
            pass
    return GestureDir.NONE


def _get_cursor_pos() -> tuple[int, int]:
    pt = POINT()
    if _user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 960, 540


def _get_work_area(anchor_x: int, anchor_y: int) -> tuple[int, int, int, int]:
    """获取指定坐标所在显示器的工作区 (left, top, right, bottom)。"""
    pt = POINT(anchor_x, anchor_y)
    hmon = _user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
    if hmon:
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcWork
            return int(r.left), int(r.top), int(r.right), int(r.bottom)
    w = int(_user32.GetSystemMetrics(0) or 1920)
    h = int(_user32.GetSystemMetrics(1) or 1080)
    return 0, 0, w, h - 48


def _get_dpi_scale(hwnd: int = 0) -> float:
    """获取当前窗口/进程有效 DPI 缩放系数，自动对齐当前进程的 DPI 感知模式。"""
    dpi = 96
    try:
        if hwnd and hasattr(_user32, "GetDpiForWindow"):
            val = int(_user32.GetDpiForWindow(hwnd))
            if val >= 72:
                dpi = val
        else:
            hdc = _user32.GetDC(None)
            if hdc:
                try:
                    val = int(_gdi32.GetDeviceCaps(hdc, LOGPIXELSX))
                    if val >= 72:
                        dpi = val
                finally:
                    _user32.ReleaseDC(None, hdc)
    except Exception:
        dpi = 96
    return max(1.0, min(2.5, dpi / 96.0))


def _is_system_dark_theme() -> bool:
    """回退读取 Windows 应用主题（仅在无桌面截图且未显式指定深浅时使用）。"""
    if sys.platform != "win32":
        return True
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except Exception:
        return True


def _capture_screen_region(x: int, y: int, w: int, h: int) -> Image.Image | None:
    """使用 Win32 GDI BitBlt 极速抓取指定屏幕区域 RGB 背景图（< 2ms，零第三方依赖）。"""
    if w <= 0 or h <= 0:
        return None
    hdc_screen = _user32.GetDC(None)
    if not hdc_screen:
        return None
    hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
    if not hdc_mem:
        _user32.ReleaseDC(None, hdc_screen)
        return None

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # Top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    bmi.bmiHeader.biSizeImage = w * h * 4

    bits_ptr = ctypes.c_void_p()
    hbitmap = _gdi32.CreateDIBSection(
        hdc_mem,
        ctypes.byref(bmi),
        DIB_RGB_COLORS,
        ctypes.byref(bits_ptr),
        None,
        0,
    )
    if not hbitmap or not bits_ptr.value:
        _gdi32.DeleteDC(hdc_mem)
        _user32.ReleaseDC(None, hdc_screen)
        return None

    old_obj = _gdi32.SelectObject(hdc_mem, hbitmap)
    try:
        ok = _gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, SRCCOPY)
        if not ok:
            return None
        raw = ctypes.string_at(bits_ptr.value, w * h * 4)
        img = Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1).convert("RGB")
        return img
    except Exception:
        logger.debug("BitBlt 屏幕背景采样失败", exc_info=True)
        return None
    finally:
        _gdi32.SelectObject(hdc_mem, old_obj)
        _gdi32.DeleteObject(hbitmap)
        _gdi32.DeleteDC(hdc_mem)
        _user32.ReleaseDC(None, hdc_screen)


def _rgba_to_premultiplied_bgra(img: Image.Image) -> bytes:
    """使用 NumPy 将 Pillow RGBA 图像高速转为 Win32 UpdateLayeredWindow 所需的预乘 BGRA。"""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    arr = np.asarray(img, dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    rgb_pm = (arr[:, :, :3] * alpha + 127) // 255
    bgra = np.empty((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
    bgra[:, :, 0] = rgb_pm[:, :, 2]
    bgra[:, :, 1] = rgb_pm[:, :, 1]
    bgra[:, :, 2] = rgb_pm[:, :, 0]
    bgra[:, :, 3] = arr[:, :, 3]
    return bgra.tobytes()


_KEY_CAP_MAP: dict[str, str] = {
    "ctrl": "Ctrl",
    "lctrl": "Ctrl",
    "control": "Ctrl",
    "lcontrol": "Ctrl",
    "rctrl": "RCtrl",
    "rcontrol": "RCtrl",
    "alt": "Alt",
    "lalt": "Alt",
    "lmenu": "Alt",
    "ralt": "RAlt",
    "rmenu": "RAlt",
    "shift": "Shift",
    "lshift": "Shift",
    "rshift": "RShift",
    "win": "Win",
    "lwin": "Win",
    "meta": "Win",
    "super": "Win",
    "rwin": "RWin",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "bs": "Backspace",
    "enter": "Enter",
    "return": "Enter",
    "tab": "Tab",
    "esc": "Esc",
    "escape": "Esc",
    "delete": "Del",
    "del": "Del",
    "insert": "Ins",
    "ins": "Ins",
    "pgup": "PgUp",
    "pageup": "PgUp",
    "page_up": "PgUp",
    "pgdn": "PgDn",
    "pagedown": "PgDn",
    "page_down": "PgDn",
    "home": "Home",
    "end": "End",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "prtsc": "PrtSc",
    "printscreen": "PrtSc",
}


def format_hotkey_caps(hotkey: str) -> list[str]:
    """将热键字符串解析为规范友好的键帽列表（如 `lctrl+lwin` -> `['Ctrl', 'Win']`）。"""
    raw = (hotkey or "").strip()
    if not raw:
        return []
    caps: list[str] = []
    for part in raw.split("+"):
        token = part.strip().lower()
        if not token:
            continue
        mapped = _KEY_CAP_MAP.get(token)
        if mapped:
            caps.append(mapped)
        elif len(token) == 1:
            caps.append(token.upper())
        elif token.startswith("f") and token[1:].isdigit():
            caps.append(token.upper())
        else:
            caps.append(token.capitalize())
    return caps[:3]


def format_hotkey_display(hotkey: str) -> str:
    """将热键字符串格式化为单行简洁快捷键文本（如 `Ctrl + C`、`Shift + Enter`）。"""
    caps = format_hotkey_caps(hotkey)
    return " + ".join(caps)


def _truncate_text(text: str, max_chars: int) -> str:
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "…"


def _get_font_search_dirs() -> list[Path]:
    """返回字体搜索目录：优先 PyInstaller _MEIPASS -> 项目根目录 assets/fonts -> 系统字体目录。"""
    dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "assets" / "fonts")
    dirs.append(get_project_root() / "assets" / "fonts")
    dirs.append(Path("C:/Windows/Fonts"))
    return dirs


def _find_font_path(candidates: list[str]) -> Path | None:
    """按候选列表顺序优先从本地 bundled assets/fonts 查找正版字体，再回退系统字体。"""
    search_dirs = _get_font_search_dirs()
    for name in candidates:
        for fonts_dir in search_dirs:
            p = fonts_dir / name
            if p.exists():
                return p
    return None


def _load_font(
    size: int, *, bold: bool = False, latin: bool = False
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """加载指定字号字体，优先正版小米 MiSans（兼容源码与 PyInstaller 打包）。"""
    sz = max(6, int(round(size)))
    if bold and not latin:
        candidates = [
            "MiSans-Demibold.ttf",
            "MiSans-Medium.ttf",
            "msyhbd.ttc",
            "msyh.ttc",
            "segoeuib.ttf",
            "simhei.ttf",
        ]
    elif latin:
        candidates = [
            "MiSans-Regular.ttf",
            "msyh.ttc",
            "seguisb.ttf",
            "segoeui.ttf",
            "consola.ttf",
            "msyhbd.ttc",
        ]
    else:
        candidates = [
            "MiSans-Regular.ttf",
            "msyh.ttc",
            "msyhl.ttc",
            "simhei.ttf",
            "segoeui.ttf",
        ]
    path = _find_font_path(candidates)
    if path is not None:
        try:
            return ImageFont.truetype(str(path), size=sz)
        except Exception:
            logger.debug("加载字体失败: %s", path, exc_info=True)
    return ImageFont.load_default()


class _FontCache:
    """高精度中英文字体缓存（优先正版小米 MiSans，回退微软雅黑 / Segoe UI）。"""

    def __init__(self) -> None:
        self._cn_bold = _find_font_path(
            [
                "MiSans-Demibold.ttf",
                "MiSans-Medium.ttf",
                "msyhbd.ttc",
                "msyh.ttc",
                "segoeuib.ttf",
                "simhei.ttf",
            ]
        )
        self._cn_regular = _find_font_path(
            [
                "MiSans-Regular.ttf",
                "msyh.ttc",
                "msyhl.ttc",
                "simhei.ttf",
                "segoeui.ttf",
            ]
        )
        self._latin_semibold = _find_font_path(
            [
                "MiSans-Regular.ttf",
                "msyh.ttc",
                "seguisb.ttf",
                "segoeui.ttf",
                "consola.ttf",
                "msyhbd.ttc",
            ]
        )
        self._cache: dict[
            tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont
        ] = {}

    @staticmethod
    def _find_font(candidates: list[str]) -> Path | None:
        return _find_font_path(candidates)

    def get(
        self, size: int, *, bold: bool = False, latin: bool = False
    ) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        sz = max(6, int(round(size)))
        family = "latin" if latin else ("cn_bold" if bold else "cn_reg")
        key = (family, sz)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if latin:
            path = self._latin_semibold or self._cn_regular or self._cn_bold
        else:
            path = self._cn_bold if bold else self._cn_regular
        if path is not None:
            try:
                font = ImageFont.truetype(str(path), size=sz)
                self._cache[key] = font
                return font
            except Exception:
                pass
        fallback = _load_font(sz, bold=bold, latin=latin)
        self._cache[key] = fallback
        return fallback


# ---------------------------------------------------------------------------
# 极简低透明度毛玻璃四向卡片几何与 NumPy/Pillow 渲染内核
# ---------------------------------------------------------------------------

# 紧凑克制逻辑画布尺寸：280 × 240，中心点 (140, 120)
CANVAS_W_LOGICAL = 280
CANVAS_H_LOGICAL = 240
CANVAS_LOGICAL = CANVAS_W_LOGICAL  # 向后兼容别名
CENTER_X_LOGICAL = 140.0
CENTER_Y_LOGICAL = 120.0

CARD_W_LOGICAL = 92.0
CARD_H_LOGICAL = 50.0
CARD_RADIUS_LOGICAL = 12.0
FROST_BLUR_RADIUS = 7.0

# 四枚独立圆角毛玻璃卡片坐标 (x, y, w, h)，卡片之间 100% 透明留白
_CARD_RECTS: dict[str, tuple[float, float, float, float]] = {
    "up": (94.0, 32.0, CARD_W_LOGICAL, CARD_H_LOGICAL),
    "down": (94.0, 158.0, CARD_W_LOGICAL, CARD_H_LOGICAL),
    "left": (18.0, 95.0, CARD_W_LOGICAL, CARD_H_LOGICAL),
    "right": (170.0, 95.0, CARD_W_LOGICAL, CARD_H_LOGICAL),
}

_DEFAULT_GESTURE_ACTIONS: dict[str, dict[str, str]] = {
    "left": {"label": "复制", "hotkey": "ctrl+c"},
    "right": {"label": "粘贴", "hotkey": "ctrl+v"},
    "up": {"label": "撤销", "hotkey": "ctrl+z"},
    "down": {"label": "换行", "hotkey": "shift+enter"},
}


def _rasterize_rounded_rect_mask(
    w: int,
    h: int,
    rect: tuple[float, float, float, float],
    radius: float,
) -> np.ndarray:
    """2× 超采样抗锯齿圆角矩形蒙版，返回 float32 [H, W] ∈ [0, 1]。"""
    hi = Image.new("L", (w * 2, h * 2), 0)
    d = ImageDraw.Draw(hi)
    x0, y0, x1, y1 = rect
    d.rounded_rectangle(
        (x0 * 2.0, y0 * 2.0, x1 * 2.0, y1 * 2.0),
        radius=max(1.0, radius * 2.0),
        fill=255,
    )
    lo = hi.resize((w, h), Image.Resampling.LANCZOS)
    return np.asarray(lo, dtype=np.float32) / 255.0


def _alpha_over_np(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    """Porter-Duff Source-Over 混合（输入输出均为 float32 [H, W, 4]，值域 0..1）。"""
    sa = src[:, :, 3:4]
    da = dst[:, :, 3:4]
    inv_sa = 1.0 - sa
    out_a = sa + da * inv_sa
    safe_a = np.maximum(out_a, 1e-6)
    out_rgb = (src[:, :, :3] * sa + dst[:, :, :3] * da * inv_sa) / safe_a
    out_rgb = np.where(out_a > 1e-6, out_rgb, 0.0)
    return np.concatenate(
        [np.clip(out_rgb, 0.0, 1.0), np.clip(out_a, 0.0, 1.0)], axis=2
    )


def _np_rgba_to_pil(arr: np.ndarray) -> Image.Image:
    u8 = np.clip(np.rint(arr * 255.0), 0.0, 255.0).astype(np.uint8)
    return Image.fromarray(u8, mode="RGBA")


class _FrostedGlassRenderer:
    """极简低透明度毛玻璃四向手势 HUD 渲染内核。"""

    def __init__(self, fonts: _FontCache) -> None:
        self._fonts = fonts
        self._backdrop_cache_key: tuple[int, int, int, str] | None = None
        self._backdrop_cache_val: tuple[np.ndarray | None, bool] | None = None
        self._card_cache: dict[tuple[Any, ...], tuple[Image.Image, int, int]] = {}

    def invalidate_session_caches(self) -> None:
        self._backdrop_cache_key = None
        self._backdrop_cache_val = None
        self._card_cache.clear()

    def _prepare_frosted_backdrop(
        self,
        *,
        w: int,
        h: int,
        scale: float,
        backdrop: Image.Image | None,
        theme: str,
        session_tag: int,
    ) -> tuple[np.ndarray | None, bool]:
        """按手势会话缓存柔和模糊后的桌面背景与深浅主题判定。"""
        cache_key = (session_tag, w, h, theme)
        if (
            self._backdrop_cache_key == cache_key
            and self._backdrop_cache_val is not None
        ):
            return self._backdrop_cache_val

        # 清理旧会话卡片缓存
        self._card_cache.clear()

        if backdrop is None:
            if theme == "dark":
                is_dark = True
            elif theme == "light":
                is_dark = False
            else:
                is_dark = _is_system_dark_theme()
            self._backdrop_cache_key = cache_key
            self._backdrop_cache_val = (None, is_dark)
            return None, is_dark

        rgb = backdrop.convert("RGB")
        if rgb.size != (w, h):
            rgb = rgb.resize((w, h), Image.Resampling.BILINEAR)

        # 自动判定深浅背景（以四张卡片区域感知亮度为准）
        if theme == "dark":
            is_dark = True
        elif theme == "light":
            is_dark = False
        else:
            raw_arr = np.asarray(rgb, dtype=np.float32)
            luma = (
                0.2126 * raw_arr[:, :, 0]
                + 0.7152 * raw_arr[:, :, 1]
                + 0.0722 * raw_arr[:, :, 2]
            )
            is_dark = float(luma.mean()) < 128.0

        # 真毛玻璃柔和模糊（radius=7 * scale），边缘镜像延展防止暗边渗入
        blur_r = max(2.0, FROST_BLUR_RADIUS * scale)
        pad = int(math.ceil(blur_r * 2.0))
        if pad > 0:
            raw_np = np.asarray(rgb, dtype=np.uint8)
            padded_np = np.pad(raw_np, ((pad, pad), (pad, pad), (0, 0)), mode="edge")
            blurred_pad = Image.fromarray(padded_np, mode="RGB").filter(
                ImageFilter.GaussianBlur(radius=blur_r)
            )
            blurred = blurred_pad.crop((pad, pad, pad + w, pad + h))
        else:
            blurred = rgb.filter(ImageFilter.GaussianBlur(radius=blur_r))

        frosted_np = np.asarray(blurred, dtype=np.float32) / 255.0
        self._backdrop_cache_key = cache_key
        self._backdrop_cache_val = (frosted_np, is_dark)
        return frosted_np, is_dark

    def _get_card_sprite(
        self,
        *,
        d_key: str,
        state: str,  # "idle" | "active" | "dimmed"
        label: str,
        shortcut: str,
        w: int,
        h: int,
        scale: float,
        is_dark: bool,
        frosted_bg: np.ndarray | None,
        session_tag: int,
    ) -> tuple[Image.Image, int, int]:
        """渲染并缓存单枚独立毛玻璃圆角卡片（含轻柔外投影、真毛玻璃底色、1px 细边框与锐利文字）。"""
        cache_key = (
            session_tag,
            d_key,
            state,
            label,
            shortcut,
            w,
            h,
            round(scale, 3),
            is_dark,
            frosted_bg is not None,
        )
        cached = self._card_cache.get(cache_key)
        if cached is not None:
            return cached

        rx, ry, rw, rh = _CARD_RECTS[d_key]
        is_active = state == "active"
        is_dimmed = state == "dimmed"

        # 轻柔投影边距（严格裁剪在画布内，绝不溢出）
        shadow_pad = int(math.ceil(16.0 * scale))
        abs_l = rx * scale
        abs_t = ry * scale
        abs_w = rw * scale
        abs_h = rh * scale

        ox = max(0, int(math.floor(abs_l)) - shadow_pad)
        oy = max(0, int(math.floor(abs_t)) - shadow_pad)
        ex = min(w, int(math.ceil(abs_l + abs_w)) + shadow_pad)
        ey = min(h, int(math.ceil(abs_t + abs_h)) + shadow_pad)
        bw = max(4, ex - ox)
        bh = max(4, ey - oy)

        lx = abs_l - ox
        ly = abs_t - oy
        radius = CARD_RADIUS_LOGICAL * scale

        card_mask = _rasterize_rounded_rect_mask(
            bw, bh, (lx, ly, lx + abs_w, ly + abs_h), radius
        )

        # 1. 轻柔外投影（严格限定在卡片外部，绝不压暗低透明度毛玻璃内部）
        if is_active:
            sh_dy = 4.5 * scale
            sh_blur = max(2.0, 8.5 * scale)
            sh_rgb = (0, 0, 0) if is_dark else (15, 23, 42)
            sh_alpha = 86 if is_dark else 52
        elif is_dimmed:
            sh_dy = 2.0 * scale
            sh_blur = max(1.5, 4.5 * scale)
            sh_rgb = (0, 0, 0) if is_dark else (15, 23, 42)
            sh_alpha = 36 if is_dark else 16
        else:
            sh_dy = 3.0 * scale
            sh_blur = max(1.8, 6.0 * scale)
            sh_rgb = (0, 0, 0) if is_dark else (15, 23, 42)
            sh_alpha = 64 if is_dark else 26

        sh_img = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        ImageDraw.Draw(sh_img, "RGBA").rounded_rectangle(
            (lx, ly + sh_dy, lx + abs_w, ly + abs_h + sh_dy),
            radius=radius,
            fill=(sh_rgb[0], sh_rgb[1], sh_rgb[2], sh_alpha),
        )
        sh_img = sh_img.filter(ImageFilter.GaussianBlur(radius=sh_blur))
        canvas = np.asarray(sh_img, dtype=np.float32) / 255.0
        canvas[:, :, 3] *= 1.0 - card_mask

        # 2. 卡片毛玻璃主体（真模糊背景 + HyperOS 45% 低透明度中性底色，或无抓屏时纯 45% 轻盈半透底）
        if is_dark:
            if is_active:
                tint_rgb = np.array([245.0, 248.0, 255.0], dtype=np.float32) / 255.0
                tint_a = 185.0 / 255.0
                fallback_a = 190.0 / 255.0
                border_rgb = (1.0, 1.0, 1.0)
                border_a = 110.0 / 255.0
                lbl_rgba = (25, 28, 32, 255)
                sc_rgba = (82, 90, 104, 240)
            else:
                tint_rgb = np.array([28.0, 32.0, 40.0], dtype=np.float32) / 255.0
                tint_a = 115.0 / 255.0
                fallback_a = 118.0 / 255.0
                border_rgb = (1.0, 1.0, 1.0)
                border_a = 34.0 / 255.0
                lbl_rgba = (245, 247, 250, 255)
                sc_rgba = (180, 190, 205, 242)
        else:
            if is_active:
                tint_rgb = np.array([25.0, 28.0, 32.0], dtype=np.float32) / 255.0
                tint_a = 160.0 / 255.0
                fallback_a = 168.0 / 255.0
                border_rgb = (1.0, 1.0, 1.0)
                border_a = 36.0 / 255.0
                lbl_rgba = (255, 255, 255, 255)
                sc_rgba = (255, 255, 255, 209)
            else:
                tint_rgb = np.array([255.0, 255.0, 255.0], dtype=np.float32) / 255.0
                tint_a = 115.0 / 255.0
                fallback_a = 118.0 / 255.0
                border_rgb = (25.0 / 255.0, 28.0 / 255.0, 32.0 / 255.0)
                border_a = 23.0 / 255.0
                lbl_rgba = (25, 28, 32, 255)
                sc_rgba = (82, 90, 104, 242)

        dim_surface = 0.80 if is_dimmed else 1.0
        body = np.zeros((bh, bw, 4), dtype=np.float32)
        if frosted_bg is not None:
            bg_patch = frosted_bg[oy:ey, ox:ex, :]
            # 真毛玻璃合成：非聚焦态轻度退居幕后，同时保持 45% 清澈透视与完整磨砂
            eff_tint_a = tint_a * dim_surface
            body[:, :, :3] = bg_patch * (1.0 - eff_tint_a) + tint_rgb * eff_tint_a
            body[:, :, 3] = card_mask
        else:
            body[:, :, :3] = tint_rgb
            body[:, :, 3] = card_mask * fallback_a * dim_surface

        canvas = _alpha_over_np(canvas, body)

        # 3. 极细 1px 抗锯齿内缘描边（绝无厚重白边或双层轮廓）
        inset = max(0.9, 1.0 * scale)
        inner_mask = _rasterize_rounded_rect_mask(
            bw,
            bh,
            (lx + inset, ly + inset, lx + abs_w - inset, ly + abs_h - inset),
            max(1.5, radius - inset),
        )
        border_ring = np.clip(card_mask - inner_mask, 0.0, 1.0)
        border_layer = np.zeros((bh, bw, 4), dtype=np.float32)
        border_layer[:, :, 0] = border_rgb[0]
        border_layer[:, :, 1] = border_rgb[1]
        border_layer[:, :, 2] = border_rgb[2]
        border_layer[:, :, 3] = border_ring * border_a * dim_surface
        canvas = _alpha_over_np(canvas, border_layer)

        # 4. 2× 超采样极致简洁排版（无任何嵌套胶囊框！）
        txt_hi = Image.new("RGBA", (bw * 2, bh * 2), (0, 0, 0, 0))
        td = ImageDraw.Draw(txt_hi, "RGBA")
        s2 = scale * 2.0
        cx_2x = (lx + abs_w * 0.5) * 2.0

        dim_factor = 0.82 if is_dimmed else 1.0
        eff_lbl_col = (
            lbl_rgba[0],
            lbl_rgba[1],
            lbl_rgba[2],
            int(round(lbl_rgba[3] * dim_factor)),
        )
        eff_sc_col = (
            sc_rgba[0],
            sc_rgba[1],
            sc_rgba[2],
            int(round(sc_rgba[3] * dim_factor)),
        )

        safe_label = _truncate_text(label, 4)
        lbl_pt = (
            14.0
            if len(safe_label) <= 2
            else (12.6 if len(safe_label) == 3 else 11.4)
        )
        font_lbl = self._fonts.get(int(round(lbl_pt * s2)), bold=True, latin=False)
        lb = td.textbbox((0, 0), safe_label, font=font_lbl)

        has_shortcut = bool(shortcut.strip())
        if has_shortcut:
            # 上行 14px 中文动作名，下行 11px 清晰紧凑快捷键（单行居中，自动防溢出）
            max_sc_w = (abs_w - 12.0 * scale) * 2.0
            sc_pt = 11.0
            font_sc = self._fonts.get(int(round(sc_pt * s2)), latin=True)
            sb = td.textbbox((0, 0), shortcut, font=font_sc)
            while (sb[2] - sb[0]) > max_sc_w and sc_pt > 8.6:
                sc_pt -= 0.4
                font_sc = self._fonts.get(int(round(sc_pt * s2)), latin=True)
                sb = td.textbbox((0, 0), shortcut, font=font_sc)

            lbl_cy = (ly + 17.6 * scale) * 2.0
            sc_cy = (ly + 33.8 * scale) * 2.0

            lx_draw = cx_2x - (lb[0] + lb[2]) * 0.5
            ly_draw = lbl_cy - (lb[1] + lb[3]) * 0.5
            td.text((lx_draw, ly_draw), safe_label, font=font_lbl, fill=eff_lbl_col)

            sx_draw = cx_2x - (sb[0] + sb[2]) * 0.5
            sy_draw = sc_cy - (sb[1] + sb[3]) * 0.5
            td.text((sx_draw, sy_draw), shortcut, font=font_sc, fill=eff_sc_col)
        else:
            cy_2x = (ly + abs_h * 0.5) * 2.0
            lx_draw = cx_2x - (lb[0] + lb[2]) * 0.5
            ly_draw = cy_2x - (lb[1] + lb[3]) * 0.5
            td.text((lx_draw, ly_draw), safe_label, font=font_lbl, fill=eff_lbl_col)

        txt_lo = txt_hi.resize((bw, bh), Image.Resampling.LANCZOS)
        sprite = _np_rgba_to_pil(canvas)
        sprite.alpha_composite(txt_lo)

        if len(self._card_cache) > 64:
            self._card_cache.clear()
        self._card_cache[cache_key] = (sprite, ox, oy)
        return sprite, ox, oy

    @staticmethod
    def _draw_dwell_progress_bar(
        frame: Image.Image,
        *,
        d_key: str,
        progress: float,
        scale: float,
        is_dark: bool,
    ) -> None:
        """在被指向卡片的底部内缘绘制 2.5px 精致圆角驻留进度条（2× 超采样抗锯齿）。"""
        rx, ry, rw, rh = _CARD_RECTS[d_key]
        p = max(0.0, min(1.0, float(progress)))

        inset_x = 11.0 * scale
        bar_h = 2.5 * scale
        bottom_margin = 4.6 * scale

        bar_l = (rx + 11.0) * scale
        bar_w = max(4.0, (rw - 22.0) * scale)
        bar_b = (ry + rh) * scale - bottom_margin
        bar_t = bar_b - bar_h

        # 局部小块 2× 超采样渲染（耗时 < 0.2ms）
        pad = int(math.ceil(4.0 * scale))
        ox = max(0, int(math.floor(bar_l)) - pad)
        oy = max(0, int(math.floor(bar_t)) - pad)
        ex = min(frame.width, int(math.ceil(bar_l + bar_w)) + pad)
        ey = min(frame.height, int(math.ceil(bar_b)) + pad)
        bw = max(2, ex - ox)
        bh = max(2, ey - oy)

        hi = Image.new("RGBA", (bw * 2, bh * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(hi, "RGBA")

        ll = (bar_l - ox) * 2.0
        lt = (bar_t - oy) * 2.0
        lr = (bar_l + bar_w - ox) * 2.0
        lb = (bar_b - oy) * 2.0
        rad = max(1.0, (lb - lt) * 0.5)

        # 统一采用官方 Miuix 澎湃蓝 #3482FF 驻留进度条（浅底/深底均清晰锐利）+ 微透轨道
        fill_col = (52, 130, 255, 250)
        if is_dark:
            # 深色桌面 -> 聚焦卡片为半透冰白 -> 深色微透轨道
            track_col = (25, 28, 32, 34)
        else:
            # 浅色桌面 -> 聚焦卡片为半透深炭灰 -> 白色微透轨道
            track_col = (255, 255, 255, 46)

        d.rounded_rectangle((ll, lt, lr, lb), radius=rad, fill=track_col)

        if p > 0.005:
            fill_w = max(lb - lt, (lr - ll) * p)
            d.rounded_rectangle(
                (ll, lt, min(lr, ll + fill_w), lb), radius=rad, fill=fill_col
            )

        lo = hi.resize((bw, bh), Image.Resampling.LANCZOS)
        frame.alpha_composite(lo, dest=(ox, oy))

    @staticmethod
    def _draw_center_indicator(
        frame: Image.Image,
        *,
        gdir: GestureDir,
        dx: int,
        dy: int,
        deadzone_px: int,
        progress: float,
        returned_to_center: bool,
        scale: float,
        is_dark: bool,
    ) -> None:
        """在画布中心绘制极克制的 8px~10px 半透圆点；回到中心重置时显示微弱取消提示环。"""
        # 计算微细偏移（极克制，最大 5px）
        shift_x, shift_y = 0.0, 0.0
        dist = math.hypot(dx, dy)
        if gdir != GestureDir.NONE:
            if dist >= 1.0:
                dz = max(12.0, float(deadzone_px))
                mag = 5.0 * min(1.0, dist / dz)
                shift_x = (dx / dist) * mag
                shift_y = (dy / dist) * mag
            else:
                dir_vec = {
                    GestureDir.LEFT: (-4.5, 0.0),
                    GestureDir.RIGHT: (4.5, 0.0),
                    GestureDir.UP: (0.0, -4.5),
                    GestureDir.DOWN: (0.0, 4.5),
                }[gdir]
                shift_x, shift_y = dir_vec
        elif dist >= 1.0:
            dz = max(12.0, float(deadzone_px))
            mag = 3.2 * min(1.0, dist / dz)
            shift_x = (dx / dist) * mag
            shift_y = (dy / dist) * mag

        cx = (CENTER_X_LOGICAL + shift_x) * scale
        cy = (CENTER_Y_LOGICAL + shift_y) * scale

        box_r = int(math.ceil(16.0 * scale))
        ox = max(0, int(round(cx)) - box_r)
        oy = max(0, int(round(cy)) - box_r)
        ex = min(frame.width, int(round(cx)) + box_r)
        ey = min(frame.height, int(round(cy)) + box_r)
        bw = max(4, ex - ox)
        bh = max(4, ey - oy)

        hi = Image.new("RGBA", (bw * 2, bh * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(hi, "RGBA")
        lcx = (cx - ox) * 2.0
        lcy = (cy - oy) * 2.0

        # 当 progress == 0 且光标回到中心附近时，显示轻柔微弱小环，暗示已安全取消锁定
        show_cancel_ring = (
            gdir == GestureDir.NONE
            and progress <= 0.001
            and (returned_to_center or dist >= 1.0)
        )
        if show_cancel_ring:
            ring_r = 8.5 * scale * 2.0
            ring_col = (255, 255, 255, 78) if is_dark else (20, 23, 31, 64)
            d.ellipse(
                (lcx - ring_r, lcy - ring_r, lcx + ring_r, lcy + ring_r),
                outline=ring_col,
                width=max(2, int(round(1.15 * scale * 2.0))),
            )

        # 安静的 8px~9px 半透中心圆点
        dot_r = (4.0 if gdir == GestureDir.NONE else 4.4) * scale * 2.0
        if is_dark:
            dot_fill = (
                (245, 248, 255, 196)
                if gdir != GestureDir.NONE
                else (245, 248, 255, 118)
            )
            dot_outline = (255, 255, 255, 68)
        else:
            dot_fill = (
                (24, 28, 36, 178) if gdir != GestureDir.NONE else (24, 28, 36, 86)
            )
            dot_outline = (255, 255, 255, 138)

        d.ellipse(
            (lcx - dot_r, lcy - dot_r, lcx + dot_r, lcy + dot_r),
            fill=dot_fill,
            outline=dot_outline,
            width=max(1, int(round(0.8 * scale * 2.0))),
        )

        lo = hi.resize((bw, bh), Image.Resampling.LANCZOS)
        frame.alpha_composite(lo, dest=(ox, oy))

    # ------------------------------------------------------------------
    # 主渲染入口：合成单帧极简低透明度毛玻璃 HUD（热路径 < 2ms）
    # ------------------------------------------------------------------

    def render(
        self,
        *,
        gdir: GestureDir,
        dx: int,
        dy: int,
        deadzone_px: int,
        actions: dict[str, Any],
        backdrop: Image.Image | None,
        theme: str,
        scale: float,
        session_tag: int,
        progress: float = 0.0,
        returned_to_center: bool = False,
        is_confirming: bool = False,
        confirm_progress: float = 0.0,
        confirmed_label: str = "",
    ) -> Image.Image:
        del confirm_progress  # 确认态保持干净满格高亮，不做花哨光波动画
        w = max(64, int(round(CANVAS_W_LOGICAL * scale)))
        h = max(64, int(round(CANVAS_H_LOGICAL * scale)))
        actual_scale = w / float(CANVAS_W_LOGICAL)

        frosted_bg, is_dark = self._prepare_frosted_backdrop(
            w=w,
            h=h,
            scale=actual_scale,
            backdrop=backdrop,
            theme=theme,
            session_tag=session_tag,
        )

        # 全透明画布：卡片之间 100% 透视背后页面，零外壳遮挡
        frame = Image.new("RGBA", (w, h), (0, 0, 0, 0))

        # 1. 中心极克制微细圆点（或安全取消微环）
        eff_progress = 1.0 if is_confirming else max(0.0, min(1.0, float(progress)))
        self._draw_center_indicator(
            frame,
            gdir=gdir,
            dx=dx,
            dy=dy,
            deadzone_px=deadzone_px,
            progress=eff_progress,
            returned_to_center=returned_to_center,
            scale=actual_scale,
            is_dark=is_dark,
        )

        # 2. 四枚独立毛玻璃圆角卡片（聚焦卡最后绘制确保最高层级）
        draw_order = ["up", "down", "left", "right"]
        if gdir != GestureDir.NONE and gdir.value in draw_order:
            draw_order.remove(gdir.value)
            draw_order.append(gdir.value)

        for d_key in draw_order:
            item = actions.get(d_key) if isinstance(actions, dict) else None
            default_item = _DEFAULT_GESTURE_ACTIONS[d_key]
            label = str((item or {}).get("label") or default_item["label"])
            hotkey = str((item or {}).get("hotkey") or default_item["hotkey"])
            if gdir.value == d_key and confirmed_label:
                label = confirmed_label
            shortcut = format_hotkey_display(hotkey)

            if gdir == GestureDir.NONE:
                c_state = "idle"
            elif gdir.value == d_key:
                c_state = "active"
            else:
                c_state = "dimmed"

            sprite, kx, ky = self._get_card_sprite(
                d_key=d_key,
                state=c_state,
                label=label,
                shortcut=shortcut,
                w=w,
                h=h,
                scale=actual_scale,
                is_dark=is_dark,
                frosted_bg=frosted_bg,
                session_tag=session_tag,
            )
            frame.alpha_composite(sprite, dest=(kx, ky))

            # 3. 聚焦卡片底部内缘 2.5px 纤细圆角驻留进度条
            if c_state == "active":
                self._draw_dwell_progress_bar(
                    frame,
                    d_key=d_key,
                    progress=eff_progress,
                    scale=actual_scale,
                    is_dark=is_dark,
                )

        return frame


# ---------------------------------------------------------------------------
# HUD 主类（纯 Win32 零焦点分层窗口 + 极简毛玻璃渲染调度）
# ---------------------------------------------------------------------------


class HudOverlay:
    """基于 Win32 分层窗口的零焦点抢占极简毛玻璃桌面悬浮 HUD。"""

    _class_seq = 0
    _class_seq_lock = threading.Lock()

    GESTURE_W, GESTURE_H = CANVAS_W_LOGICAL, CANVAS_H_LOGICAL
    ERROR_W, ERROR_H = 388, 62

    CONFIRM_FLASH_SEC = 0.18
    FADE_OUT_SEC = 0.14
    ERROR_DURATION_SEC = 3.0

    def __init__(self, event_bus: EventBus, config: dict[str, Any]) -> None:
        self._bus = event_bus
        self._config: dict[str, Any] = copy.deepcopy(config)
        self._lock = threading.RLock()
        self._fonts = _FontCache()
        self._renderer = _FrostedGlassRenderer(self._fonts)

        # 当前视图状态：仅 "hidden" | "gesture" | "error"（彻底移除语音 HUD）
        self._mode: str = "hidden"
        self._visible: bool = False
        self._timer_active: bool = False
        self._mode_started_at: float = 0.0

        # 手势会话状态与实时桌面采样缓存
        self._gesture_session_id: int = 0
        self._captured_session_id: int = -1
        self._session_backdrop: Image.Image | None = None
        self._session_pos: tuple[int, int] | None = None
        self._session_scale: float = 1.0
        self._offscreen_session_seq: int = 0
        self._offscreen_last_backdrop: Image.Image | None = None

        self._gesture_anchor: tuple[int, int] = (960, 540)
        self._gesture_dir: GestureDir = GestureDir.NONE
        self._gesture_dx: int = 0
        self._gesture_dy: int = 0
        self._gesture_progress: float = 0.0
        self._gesture_had_dir: bool = False
        self._gesture_returned_to_center: bool = False
        self._gesture_confirm_until: float = 0.0
        self._gesture_fade_until: float = 0.0
        self._gesture_confirmed_label: str = ""

        # 错误提示状态（克制半透毛玻璃提示胶囊）
        self._error_message: str = "鼠标通道被占用，请检查 SayAll 设备绑定"
        self._error_until: float = 0.0
        self._error_fade_until: float = 0.0

        # Win32 线程与句柄
        self._thread: threading.Thread | None = None
        self._ready_event = threading.Event()
        self._hwnd: int = 0
        self._hinstance: int = 0
        self._class_name: str = ""
        self._wndproc_ref: WNDPROC | None = None
        self._running: bool = False

        self._unsubscribers: list[Callable[[], None]] = []

    # ------------------------------------------------------------------
    # 公共生命周期与状态属性
    # ------------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._running and self._hwnd != 0

    @property
    def is_visible(self) -> bool:
        with self._lock:
            return self._visible

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def current_mode(self) -> str:
        with self._lock:
            return self._mode

    def start(self, timeout: float = 3.0) -> bool:
        """启动独立 Win32 HUD 线程并订阅事件总线。"""
        with self._lock:
            if self._running:
                return True
            self._running = True
            self._ready_event.clear()

        self._subscribe_events()
        self._thread = threading.Thread(
            target=self._win32_thread_main,
            name="HudOverlayThread",
            daemon=True,
        )
        self._thread.start()
        ready = self._ready_event.wait(timeout=timeout)
        if not ready or self._hwnd == 0:
            logger.error("HudOverlay 窗口初始化超时或失败")
            return False
        return True

    def stop(self, timeout: float = 3.0) -> None:
        """停止 HUD 窗口并释放全部资源。"""
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._visible = False
            unsubs = list(self._unsubscribers)
            self._unsubscribers.clear()
            hwnd = self._hwnd

        for unsub in unsubs:
            try:
                unsub()
            except Exception:
                pass

        if hwnd:
            try:
                _user32.PostMessageW(hwnd, WM_APP_QUIT, 0, 0)
            except Exception:
                pass

        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        self._hwnd = 0

    # ------------------------------------------------------------------
    # 事件总线订阅与处理
    # ------------------------------------------------------------------

    def _subscribe_events(self) -> None:
        self._unsubscribers.extend(
            [
                self._bus.subscribe("state.changed", self._on_state_changed),
                self._bus.subscribe("gesture.preview", self._on_gesture_preview),
                self._bus.subscribe("gesture.triggered", self._on_gesture_triggered),
                self._bus.subscribe("config.updated", self._on_config_updated),
            ]
        )

    def _notify_ui_sync(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                _user32.PostMessageW(hwnd, WM_APP_SYNC, 0, 0)
            except Exception:
                pass

    def _begin_gesture_session_locked(
        self, now: float, anchor: tuple[int, int]
    ) -> None:
        self._gesture_session_id += 1
        self._captured_session_id = -1
        self._session_backdrop = None
        self._session_pos = None
        self._gesture_anchor = anchor
        self._gesture_dir = GestureDir.NONE
        self._gesture_dx = 0
        self._gesture_dy = 0
        self._gesture_progress = 0.0
        self._gesture_had_dir = False
        self._gesture_returned_to_center = False
        self._gesture_confirm_until = 0.0
        self._gesture_fade_until = 0.0
        self._gesture_confirmed_label = ""
        self._mode_started_at = now
        self._mode = "gesture"

    @staticmethod
    def _extract_anchor(detail: dict[str, Any]) -> tuple[int, int]:
        origin = detail.get("origin")
        if isinstance(origin, (tuple, list)) and len(origin) >= 2:
            try:
                return int(origin[0]), int(origin[1])
            except (TypeError, ValueError):
                pass
        ox = detail.get("origin_x")
        oy = detail.get("origin_y")
        if ox is not None and oy is not None:
            try:
                return int(ox), int(oy)
            except (TypeError, ValueError):
                pass
        return _get_cursor_pos()

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        new_cfg = payload.get("config")
        if not isinstance(new_cfg, dict):
            return
        with self._lock:
            self._config = copy.deepcopy(new_cfg)
            ui_cfg = self._config.get("ui", {})
            if self._mode == "gesture" and not ui_cfg.get("show_gesture_hud", True):
                self._mode = "hidden"
            self._renderer.invalidate_session_caches()
        self._notify_ui_sync()

    def _on_state_changed(self, _topic: str, payload: dict[str, Any]) -> None:
        state = _coerce_state(payload.get("state"))
        detail = payload.get("detail") or {}
        now = time.monotonic()

        with self._lock:
            ui_cfg = self._config.get("ui", {})

            if state == AppState.VOICE_ACTIVE:
                # 语音输入期间绝不显示 HUD（由输入法原生浮窗负责）
                self._mode = "hidden"
                self._gesture_progress = 0.0
                self._gesture_confirm_until = 0.0
                self._gesture_fade_until = 0.0

            elif state in (AppState.GESTURE_ARMED, AppState.GESTURE_DIR):
                if ui_cfg.get("show_gesture_hud", True):
                    # 仅在刚进入手势态时开启新会话并记录起点，避免 ARMED -> DIR 跳动
                    if self._mode != "gesture" or self._gesture_confirm_until > 0.0:
                        anchor = self._extract_anchor(detail)
                        self._begin_gesture_session_locked(now, anchor)

                    self._mode = "gesture"
                    if state == AppState.GESTURE_ARMED:
                        self._gesture_dir = GestureDir.NONE
                        self._gesture_progress = 0.0
                    else:
                        if "dir" in detail:
                            self._gesture_dir = _coerce_dir(detail.get("dir"))
                        if "dx" in detail:
                            try:
                                self._gesture_dx = int(detail["dx"])
                            except (TypeError, ValueError):
                                pass
                        if "dy" in detail:
                            try:
                                self._gesture_dy = int(detail["dy"])
                            except (TypeError, ValueError):
                                pass
                        self._gesture_progress = 1.0
                        self._gesture_returned_to_center = False
                else:
                    self._mode = "hidden"

            elif state == AppState.ERROR:
                msg = str(
                    detail.get("message")
                    or detail.get("reason")
                    or "鼠标通道被占用，请检查 SayAll 设备绑定"
                )
                self._error_message = msg
                self._mode = "error"
                self._mode_started_at = now
                self._error_until = now + self.ERROR_DURATION_SEC
                self._error_fade_until = self._error_until + self.FADE_OUT_SEC

            else:
                # IDLE 或 DISCONNECTED：若处于命中确认动画或错误提示期内允许播完再淡出
                if self._mode == "gesture" and now < self._gesture_fade_until:
                    pass
                elif self._mode == "error" and now < self._error_fade_until:
                    pass
                else:
                    self._mode = "hidden"

        self._notify_ui_sync()

    def _on_gesture_preview(self, _topic: str, payload: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._config.get("ui", {}).get("show_gesture_hud", True):
                return
            if self._mode != "gesture":
                self._begin_gesture_session_locked(now, _get_cursor_pos())

            prev_dir = self._gesture_dir
            new_dir = _coerce_dir(payload.get("dir"))
            self._gesture_dir = new_dir

            try:
                self._gesture_dx = int(payload.get("dx", self._gesture_dx))
                self._gesture_dy = int(payload.get("dy", self._gesture_dy))
            except (TypeError, ValueError):
                pass

            raw_progress = payload.get("progress")
            if new_dir == GestureDir.NONE:
                self._gesture_progress = 0.0
                if prev_dir != GestureDir.NONE or self._gesture_had_dir:
                    self._gesture_returned_to_center = True
            else:
                self._gesture_had_dir = True
                self._gesture_returned_to_center = False
                if raw_progress is not None:
                    try:
                        self._gesture_progress = max(
                            0.0, min(1.0, float(raw_progress))
                        )
                    except (TypeError, ValueError):
                        self._gesture_progress = 0.0
                elif new_dir != prev_dir:
                    self._gesture_progress = 0.0

        self._notify_ui_sync()

    def _on_gesture_triggered(self, _topic: str, payload: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._config.get("ui", {}).get("show_gesture_hud", True):
                return
            gdir = _coerce_dir(payload.get("dir"))
            if self._mode != "gesture":
                self._begin_gesture_session_locked(now, _get_cursor_pos())
            if gdir != GestureDir.NONE:
                self._gesture_dir = gdir
            self._gesture_progress = 1.0
            self._gesture_returned_to_center = False
            self._gesture_confirmed_label = str(payload.get("label") or "")
            self._gesture_confirm_until = now + self.CONFIRM_FLASH_SEC
            self._gesture_fade_until = self._gesture_confirm_until + self.FADE_OUT_SEC
        self._notify_ui_sync()

    # ------------------------------------------------------------------
    # Win32 独立窗口线程与消息循环（零焦点基石）
    # ------------------------------------------------------------------

    def _win32_thread_main(self) -> None:
        with HudOverlay._class_seq_lock:
            HudOverlay._class_seq += 1
            self._class_name = f"MouseVoiceFrostedHud_{HudOverlay._class_seq}"

        self._hinstance = int(_kernel32.GetModuleHandleW(None) or 0)
        self._wndproc_ref = WNDPROC(self._wnd_proc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self._hinstance
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = self._class_name
        wc.hIconSm = None

        atom = _user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            if err != ERROR_CLASS_ALREADY_EXISTS:
                logger.error("RegisterClassExW 失败 err=%s", err)
                self._ready_event.set()
                return

        hwnd = _user32.CreateWindowExW(
            HUD_EX_STYLE,
            self._class_name,
            "VoxMouseFrostedHUD",
            WS_POPUP,
            0,
            0,
            self.GESTURE_W,
            self.GESTURE_H,
            None,
            None,
            self._hinstance,
            None,
        )
        if not hwnd:
            logger.error("CreateWindowExW 失败 err=%s", ctypes.get_last_error())
            self._ready_event.set()
            return

        self._hwnd = int(hwnd)
        self._ready_event.set()

        msg = MSG()
        while True:
            ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

        if self._hwnd:
            try:
                _user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = 0
        try:
            _user32.UnregisterClassW(self._class_name, self._hinstance)
        except Exception:
            pass

    def _wnd_proc(
        self, hwnd: int, message: int, wparam: int, lparam: int
    ) -> int:
        if message == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if message == WM_NCHITTEST:
            return HTTRANSPARENT
        if message == WM_APP_SYNC:
            self._sync_and_render(hwnd)
            return 0
        if message == WM_TIMER and wparam == TIMER_ANIM_ID:
            self._sync_and_render(hwnd)
            return 0
        if message == WM_APP_QUIT:
            if self._timer_active:
                _user32.KillTimer(hwnd, TIMER_ANIM_ID)
                self._timer_active = False
            _user32.DestroyWindow(hwnd)
            return 0
        if message == WM_DESTROY:
            if self._timer_active:
                _user32.KillTimer(hwnd, TIMER_ANIM_ID)
                self._timer_active = False
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, message, wparam, lparam)

    # ------------------------------------------------------------------
    # 渲染调度、桌面实时采样与 UpdateLayeredWindow 推送
    # ------------------------------------------------------------------

    def _prepare_gesture_backdrop_if_needed(self, hwnd: int) -> None:
        """进入新手势会话且显示浮窗前，极速抓取光标正下方桌面背景用于真毛玻璃模糊。"""
        with self._lock:
            if self._mode != "gesture":
                return
            sid = self._gesture_session_id
            if self._captured_session_id == sid:
                return
            anchor = self._gesture_anchor

        # 若窗口之前可见，先隐藏再采样，避免把自己拍进玻璃背景中
        if self._visible:
            _user32.ShowWindow(hwnd, SW_HIDE)
            with self._lock:
                self._visible = False

        dpi_scale = _get_dpi_scale(hwnd)
        w = max(64, int(round(CANVAS_W_LOGICAL * dpi_scale)))
        h = max(64, int(round(CANVAS_H_LOGICAL * dpi_scale)))
        x, y = self._calc_gesture_pos(anchor[0], anchor[1], w, h)
        backdrop = _capture_screen_region(x, y, w, h)

        with self._lock:
            if self._gesture_session_id == sid:
                self._captured_session_id = sid
                self._session_backdrop = backdrop
                self._session_pos = (x, y)
                self._session_scale = dpi_scale

    def _sync_and_render(self, hwnd: int) -> None:
        self._prepare_gesture_backdrop_if_needed(hwnd)
        now = time.monotonic()
        frame = self.render_frame(now=now)
        if frame is None:
            if self._visible:
                _user32.ShowWindow(hwnd, SW_HIDE)
                with self._lock:
                    self._visible = False
            if self._timer_active:
                _user32.KillTimer(hwnd, TIMER_ANIM_ID)
                self._timer_active = False
            return

        img, x, y, master_alpha = frame
        self._present_layered_image(hwnd, img, x, y, master_alpha)

        if not self._visible:
            # 严格使用 SWP_NOACTIVATE 显示并置顶，绝不抢占前台键盘焦点
            _user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                x,
                y,
                img.width,
                img.height,
                SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOOWNERZORDER,
            )
            with self._lock:
                self._visible = True

        if not self._timer_active:
            _user32.SetTimer(hwnd, TIMER_ANIM_ID, ANIM_INTERVAL_MS, None)
            self._timer_active = True

    def _present_layered_image(
        self, hwnd: int, img: Image.Image, x: int, y: int, master_alpha: int = 255
    ) -> None:
        w, h = img.size
        bgra = _rgba_to_premultiplied_bgra(img)

        hdc_screen = _user32.GetDC(None)
        if not hdc_screen:
            return
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            _user32.ReleaseDC(None, hdc_screen)
            return

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # Top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bmi.bmiHeader.biSizeImage = w * h * 4

        bits_ptr = ctypes.c_void_p()
        hbitmap = _gdi32.CreateDIBSection(
            hdc_mem,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbitmap or not bits_ptr.value:
            _gdi32.DeleteDC(hdc_mem)
            _user32.ReleaseDC(None, hdc_screen)
            return

        old_obj = _gdi32.SelectObject(hdc_mem, hbitmap)
        try:
            ctypes.memmove(bits_ptr.value, bgra, len(bgra))

            pt_dst = POINT(x, y)
            sz = SIZE(w, h)
            pt_src = POINT(0, 0)
            blend = BLENDFUNCTION(
                AC_SRC_OVER,
                0,
                max(0, min(255, int(master_alpha))),
                AC_SRC_ALPHA,
            )
            _user32.UpdateLayeredWindow(
                hwnd,
                hdc_screen,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                hdc_mem,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        finally:
            _gdi32.SelectObject(hdc_mem, old_obj)
            _gdi32.DeleteObject(hbitmap)
            _gdi32.DeleteDC(hdc_mem)
            _user32.ReleaseDC(None, hdc_screen)

    # ------------------------------------------------------------------
    # 公共渲染接口（在线帧生成 + 离屏渲染验收接口）
    # ------------------------------------------------------------------

    def render_gesture_frame(
        self,
        *,
        gdir: GestureDir | str = GestureDir.NONE,
        dx: int = 0,
        dy: int = 0,
        progress: float = 0.0,
        actions: dict[str, Any] | None = None,
        backdrop: Image.Image | None = None,
        theme: str = "auto",
        scale: float = 1.0,
        elapsed: float = 0.25,
        is_confirming: bool = False,
        confirm_progress: float = 0.0,
        confirmed_label: str = "",
        deadzone_px: int | None = None,
        returned_to_center: bool = False,
    ) -> Image.Image:
        """离屏渲染单帧极简低透明度毛玻璃四向手势 HUD（供单元测试与视觉验收使用）。"""
        del elapsed  # 保持接口参数向后兼容
        resolved_dir = _coerce_dir(gdir)
        with self._lock:
            eff_actions = (
                copy.deepcopy(actions)
                if actions is not None
                else copy.deepcopy(self._config.get("gesture", {}).get("actions", {}))
            )
            eff_deadzone = (
                int(deadzone_px)
                if deadzone_px is not None
                else int(self._config.get("gesture", {}).get("deadzone_px", 50))
            )
            if backdrop is None:
                session_tag = 0
            else:
                if backdrop is not self._offscreen_last_backdrop:
                    self._offscreen_session_seq += 1
                    self._offscreen_last_backdrop = backdrop
                session_tag = -self._offscreen_session_seq
            return self._renderer.render(
                gdir=resolved_dir,
                dx=int(dx),
                dy=int(dy),
                deadzone_px=eff_deadzone,
                actions=eff_actions,
                backdrop=backdrop,
                theme=theme,
                scale=max(0.5, float(scale)),
                session_tag=session_tag,
                progress=max(0.0, min(1.0, float(progress))),
                returned_to_center=bool(returned_to_center),
                is_confirming=bool(is_confirming),
                confirm_progress=float(confirm_progress),
                confirmed_label=str(confirmed_label or ""),
            )

    def render_frame(
        self, now: float | None = None
    ) -> tuple[Image.Image, int, int, int] | None:
        """生成当前时刻的 (RGBA图像, 屏幕x, 屏幕y, 全局alpha)，隐藏态返回 None。"""
        t = time.monotonic() if now is None else now
        with self._lock:
            mode = self._mode
            if mode == "hidden":
                return None

            if mode == "gesture":
                confirm_until = self._gesture_confirm_until
                fade_until = self._gesture_fade_until
                if fade_until > 0.0 and t >= fade_until:
                    self._mode = "hidden"
                    self._gesture_confirm_until = 0.0
                    self._gesture_fade_until = 0.0
                    return None

                elapsed = max(0.0, t - self._mode_started_at)
                is_confirming = confirm_until > 0.0
                confirm_progress = 0.0
                if is_confirming:
                    confirm_start = confirm_until - self.CONFIRM_FLASH_SEC
                    confirm_progress = max(
                        0.0, min(1.0, (t - confirm_start) / self.CONFIRM_FLASH_SEC)
                    )

                if fade_until > 0.0 and t > confirm_until:
                    fade_ratio = max(0.0, (fade_until - t) / self.FADE_OUT_SEC)
                    master_alpha = int(fade_ratio * 255)
                else:
                    master_alpha = int(min(1.0, elapsed / 0.08) * 255)

                actions = copy.deepcopy(
                    self._config.get("gesture", {}).get("actions", {})
                )
                deadzone = int(self._config.get("gesture", {}).get("deadzone_px", 50))
                anchor = self._gesture_anchor
                gdir = self._gesture_dir
                dx, dy = self._gesture_dx, self._gesture_dy
                progress = self._gesture_progress
                returned_to_center = self._gesture_returned_to_center
                confirmed_label = self._gesture_confirmed_label
                backdrop = self._session_backdrop
                scale = (
                    self._session_scale
                    if self._session_pos is not None
                    else _get_dpi_scale(self._hwnd)
                )
                sid = self._gesture_session_id
                fixed_pos = self._session_pos

                img = self._renderer.render(
                    gdir=gdir,
                    dx=dx,
                    dy=dy,
                    deadzone_px=deadzone,
                    actions=actions,
                    backdrop=backdrop,
                    theme="auto",
                    scale=scale,
                    session_tag=sid,
                    progress=progress,
                    returned_to_center=returned_to_center,
                    is_confirming=is_confirming,
                    confirm_progress=confirm_progress,
                    confirmed_label=confirmed_label,
                )
                if fixed_pos is not None:
                    x, y = fixed_pos
                else:
                    x, y = self._calc_gesture_pos(
                        anchor[0], anchor[1], img.width, img.height
                    )
                return img, x, y, master_alpha

            if mode == "error":
                if self._error_fade_until > 0.0 and t >= self._error_fade_until:
                    self._mode = "hidden"
                    return None
                elapsed = max(0.0, t - self._mode_started_at)
                if self._error_until > 0.0 and t > self._error_until:
                    fade_ratio = max(
                        0.0, (self._error_fade_until - t) / self.FADE_OUT_SEC
                    )
                    master_alpha = int(fade_ratio * 255)
                else:
                    master_alpha = int(min(1.0, elapsed / 0.10) * 255)
                msg = self._error_message
                img = self._render_error_capsule(elapsed, msg)
                x, y = self._calc_bottom_center_pos(img.width, img.height)
                return img, x, y, master_alpha

        return None

    def _calc_bottom_center_pos(self, w: int, h: int) -> tuple[int, int]:
        mx, my = _get_cursor_pos()
        left, top, right, bottom = _get_work_area(mx, my)
        x = left + (right - left - w) // 2
        y = bottom - h - 28
        return int(x), int(max(top + 12, y))

    def _calc_gesture_pos(
        self, anchor_x: int, anchor_y: int, w: int, h: int
    ) -> tuple[int, int]:
        left, top, right, bottom = _get_work_area(anchor_x, anchor_y)
        margin = 8
        x = anchor_x - w // 2
        y = anchor_y - h // 2
        x = max(left + margin, min(right - w - margin, x))
        y = max(top + margin, min(bottom - h - margin, y))
        return int(x), int(y)

    # ------------------------------------------------------------------
    # 严重异常克制半透毛玻璃提示胶囊（3 秒后自动淡出）
    # ------------------------------------------------------------------

    def _render_error_capsule(self, elapsed: float, message: str) -> Image.Image:
        del elapsed
        scale = 2
        w, h = self.ERROR_W * scale, self.ERROR_H * scale
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")

        pad_x, pad_y = 10 * scale, 10 * scale
        cl, ct, cr, cb = pad_x, pad_y, w - pad_x, h - pad_y
        radius = 12 * scale

        # 柔和投影
        sh = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle(
            (cl, ct + 3 * scale, cr, cb + 4 * scale),
            radius=radius,
            fill=(10, 12, 18, 72),
        )
        sh = sh.filter(ImageFilter.GaussianBlur(radius=4 * scale))
        img.alpha_composite(sh)

        # 低透明度深炭灰毛玻璃提示条 + 1px 细边框
        body = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        bd = ImageDraw.Draw(body, "RGBA")
        bd.rounded_rectangle(
            (cl, ct, cr, cb),
            radius=radius,
            fill=(28, 32, 40, 208),
            outline=(255, 255, 255, 36),
            width=scale,
        )
        img.alpha_composite(body)

        cy = (ct + cb) // 2
        dot_cx = cl + 22 * scale
        core_r = int(4.5 * scale)
        draw.ellipse(
            (dot_cx - core_r, cy - core_r, dot_cx + core_r, cy + core_r),
            fill=(239, 68, 68, 245),
        )

        font_msg = self._fonts.get(12 * scale, bold=True, latin=False)
        safe_msg = _truncate_text(
            message or "鼠标通道被占用，请检查 SayAll 设备绑定", 26
        )
        mb = draw.textbbox((0, 0), safe_msg, font=font_msg)
        mh = mb[3] - mb[1]
        draw.text(
            (cl + 38 * scale, cy - mh // 2 - mb[1]),
            safe_msg,
            font=font_msg,
            fill=(245, 247, 250, 248),
        )

        return img.resize((self.ERROR_W, self.ERROR_H), Image.Resampling.LANCZOS)
