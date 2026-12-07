"""系统工具集：快捷键友好格式化、Windows 开机自启、UIPI 权限检测、管理员重启、脱敏诊断、剪贴板与配置导入校验。"""

from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
from typing import Any

from .config import (
    DEFAULT_CONFIG,
    _deep_merge,
    get_project_root,
    resolve_voice_binding,
)

logger = logging.getLogger(__name__)

_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_REG_VALUE_NAME = "VoxMouse"

# 内部键名 -> 中文/友好键帽标签映射
_HOTKEY_DISPLAY_MAP: dict[str, str] = {
    "lctrl": "左 Ctrl",
    "lcontrol": "左 Ctrl",
    "rctrl": "右 Ctrl",
    "rcontrol": "右 Ctrl",
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "lwin": "左 Win",
    "lmeta": "左 Win",
    "rwin": "右 Win",
    "rmeta": "右 Win",
    "win": "Win",
    "windows": "Win",
    "meta": "Win",
    "super": "Win",
    "lalt": "左 Alt",
    "lmenu": "左 Alt",
    "ralt": "右 Alt",
    "rmenu": "右 Alt",
    "altgr": "右 Alt",
    "alt": "Alt",
    "menu": "Alt",
    "lshift": "Shift",
    "shift": "Shift",
    "rshift": "右 Shift",
    "enter": "Enter",
    "return": "Enter",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "bs": "Backspace",
    "tab": "Tab",
    "esc": "Esc",
    "escape": "Esc",
    "del": "Delete",
    "delete": "Delete",
    "ins": "Insert",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pgup": "PgUp",
    "pageup": "PgUp",
    "page_up": "PgUp",
    "pgdn": "PgDn",
    "pagedown": "PgDn",
    "page_down": "PgDn",
    "prtsc": "PrtSc",
    "printscreen": "PrtSc",
    "print_screen": "PrtSc",
    "up": "↑",
    "down": "↓",
    "left": "←",
    "right": "→",
    "capslock": "CapsLock",
    "caps": "CapsLock",
    "mute": "Mute",
    "volume_mute": "Mute",
    "volup": "Vol+",
    "volume_up": "Vol+",
    "voldown": "Vol-",
    "volume_down": "Vol-",
    "play_pause": "Play/Pause",
}

_MAC_PATTERN = re.compile(r"\b([0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5})\b")
_WIN_USERS_PATH_PATTERN = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\r\n\"'<>|]+)", re.IGNORECASE)
_LONG_HEX_PATTERN = re.compile(r"\b[0-9A-Fa-f]{40,}\b")

# Win32 Clipboard 常量
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_ALLOWED_TOP_SECTIONS = frozenset(
    {"app", "device", "audio", "voice", "translate_click", "gesture", "ui"}
)
_ALLOWED_SAMPLE_RATES = (8000, 16000, 24000, 44100, 48000)
_ALLOWED_THEMES = ("system", "light", "dark")
_VALID_KEY_NAMES = frozenset({"voice_click", "voice_long", "trans_click", "trans_long"})
_GESTURE_DIRECTIONS = ("left", "right", "up", "down")


def split_hotkey_chips(hotkey: str) -> list[str]:
    """将内部快捷键字符串拆分为友好展示的键帽列表。

    例如：
    - `"lctrl+lwin"` -> `["左 Ctrl", "左 Win"]`
    - `"shift+enter"` -> `["Shift", "Enter"]`
    - `"ctrl+c"` -> `["Ctrl", "C"]`
    """
    if not isinstance(hotkey, str) or not hotkey.strip():
        return []

    chips: list[str] = []
    for raw_tok in hotkey.split("+"):
        tok = raw_tok.strip()
        if not tok:
            continue
        low = tok.lower()
        if low in _HOTKEY_DISPLAY_MAP:
            chips.append(_HOTKEY_DISPLAY_MAP[low])
        elif re.fullmatch(r"f([1-9]|1\d|2[0-4])", low):
            chips.append(low.upper())
        elif len(low) == 1 and low.isalpha():
            chips.append(low.upper())
        elif len(low) == 1:
            chips.append(low)
        else:
            chips.append(tok.capitalize())
    return chips


def format_hotkey_display(hotkey: str) -> str:
    """将内部快捷键字符串格式化为友好可读文本，如 `"左 Ctrl + 左 Win"`。"""
    return " + ".join(split_hotkey_chips(hotkey))


def _build_autostart_command() -> str:
    """构造写入 Windows 启动项注册表的命令行。"""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'

    exe_path = Path(sys.executable).resolve()
    pythonw = exe_path.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else exe_path
    entry_script = (get_project_root() / "run_voxmouse.py").resolve()
    return f'"{runner}" "{entry_script}"'


def get_autostart() -> bool:
    """读取 HKCU Run 启动项，返回声鼠 VoxMouse 是否已启用开机自启。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _reg_type = winreg.QueryValueEx(key, _RUN_REG_VALUE_NAME)
            return bool(isinstance(val, str) and val.strip())
    except FileNotFoundError:
        return False
    except OSError:
        return False
    except Exception:
        logger.debug("读取开机自启注册表失败", exc_info=True)
        return False


def set_autostart(enabled: bool) -> bool:
    """开启或关闭 HKCU Run 启动项 `"VoxMouse"`，异常安全不抛出崩溃。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            _RUN_REG_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                cmd = _build_autostart_command()
                winreg.SetValueEx(key, _RUN_REG_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, _RUN_REG_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        logger.warning("更新开机自启注册表失败 enabled=%s", enabled, exc_info=True)
        return False


def mask_mac(mac: str) -> str:
    """将蓝牙 MAC 地址脱敏为仅保留尾 4 位十六进制（如 `**:**:**:**:40:3c`）。"""
    if not isinstance(mac, str):
        return "**:**:**:**:**:**"
    text = mac.strip()
    if not text:
        return "未配置"
    sep = "-" if ("-" in text and ":" not in text) else ":"
    parts = re.split(r"[:-]", text)
    if len(parts) == 6 and all(len(p) == 2 for p in parts):
        return f"**{sep}**{sep}**{sep}**{sep}{parts[4].lower()}{sep}{parts[5].lower()}"
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", text).lower()
    if len(cleaned) >= 4:
        tail = cleaned[-4:]
        return f"**:**:**:**:{tail[:2]}:{tail[2:]}"
    return "**:**:**:**:**:**"


def sanitize_log_text(text: str) -> str:
    """脱敏日志/路径文本：屏蔽用户名路径、MAC 前 4 字节与长十六进制字节流。"""
    if not text:
        return ""

    out = text

    # 1. 屏蔽当前用户主目录完整路径
    try:
        home_str = str(Path.home())
        if home_str and len(home_str) > 3:
            home_fwd = home_str.replace("\\", "/")
            home_bwd = home_str.replace("/", "\\")
            out = out.replace(home_bwd, r"C:\Users\<USER>")
            out = out.replace(home_fwd, "C:/Users/<USER>")
    except Exception:
        pass

    # 2. 正则屏蔽任意 X:\Users\<username> 片段
    out = _WIN_USERS_PATH_PATTERN.sub(r"\1<USER>", out)

    # 3. 屏蔽 MAC 地址，仅保留尾 4 位
    out = _MAC_PATTERN.sub(lambda m: mask_mac(m.group(1)), out)

    # 4. 屏蔽疑似音频/原始包长十六进制串，确保不含录音数据
    out = _LONG_HEX_PATTERN.sub("<REDACTED_HEX>", out)

    return out


def build_sanitized_diagnostics(
    config: dict[str, Any],
    runtime: dict[str, Any] | None = None,
    log_path: Path | None = None,
) -> str:
    """生成脱敏诊断摘要（屏蔽用户名路径、MAC 仅保留尾 4 位、绝不含录音内容）。"""
    cfg = _deep_merge(DEFAULT_CONFIG, config if isinstance(config, dict) else {})
    rt = runtime if isinstance(runtime, dict) else {}

    app_cfg = cfg.get("app", {})
    device_cfg = cfg.get("device", {})
    audio_cfg = cfg.get("audio", {})
    tc_cfg = cfg.get("translate_click", {})
    gesture_cfg = cfg.get("gesture", {})
    ui_cfg = cfg.get("ui", {})

    version = str(app_cfg.get("version", "1.0.0"))
    engine, hotkey, style = resolve_voice_binding(cfg)
    engine_profiles = cfg.get("voice", {}).get("engine_profiles", {})
    engine_label = (
        str(engine_profiles.get(engine, {}).get("label", engine))
        if isinstance(engine_profiles, dict)
        else engine
    )

    raw_mac = str(rt.get("mac") or device_cfg.get("mac") or "")
    masked_mac = mask_mac(raw_mac)

    ble_connected = rt.get("ble_connected", rt.get("connected"))
    ble_state = rt.get("state", "unknown")
    if hasattr(ble_state, "value"):
        ble_state = ble_state.value
    battery = rt.get("battery_percent", rt.get("battery"))
    battery_str = f"{battery}%" if isinstance(battery, (int, float)) else "未知"
    conn_str = (
        "已连接"
        if ble_connected is True
        else ("未连接" if ble_connected is False else str(ble_state))
    )

    vbcable_info = rt.get("vbcable") if isinstance(rt.get("vbcable"), dict) else {}
    vbcable_installed = vbcable_info.get("installed")
    active_endpoint = (
        vbcable_info.get("active_endpoint_name")
        or rt.get("active_endpoint_name")
        or str(audio_cfg.get("output_device_keyword", "CABLE Input"))
    )
    default_input = (
        vbcable_info.get("default_input_name")
        or rt.get("default_input_name")
        or "未采集"
    )
    is_fallback_16ch = vbcable_info.get("is_fallback_16ch", False)

    lines: list[str] = [
        "=== 声鼠 VoxMouse 脱敏诊断摘要 ===",
        f"版本: v{version}",
        f"操作系统: {platform.platform()} ({platform.machine()})",
        f"Python: {sys.version.split()[0]}",
        f"开机自启(配置/系统): {bool(app_cfg.get('autostart', False))} / {get_autostart()}",
        "",
        "[蓝牙鼠标]",
        f"MAC(脱敏): {masked_mac}",
        f"连接状态: {conn_str} (state={ble_state})",
        f"电量: {battery_str}",
        "",
        "[音频通路 / VB-Cable]",
        f"目标关键字: {audio_cfg.get('output_device_keyword', 'CABLE Input')}",
        f"VB-Cable 检测: {'已安装' if vbcable_installed is True else ('未检测到' if vbcable_installed is False else '未探测')}",
        f"活动输出端点: {active_endpoint} (16ch回退={bool(is_fallback_16ch)})",
        f"系统默认录音设备: {default_input}",
        (
            f"采样率/声道/增益: {audio_cfg.get('sample_rate', 16000)}Hz / "
            f"{audio_cfg.get('channels', 1)}ch / gain={audio_cfg.get('gain', 1.5)}"
        ),
        (
            f"音频增强: 80Hz高通={bool(audio_cfg.get('highpass_enabled', True))}, "
            f"SoftAGC={bool(audio_cfg.get('agc_enabled', True))}, "
            f"空闲释放={bool(audio_cfg.get('release_stream_when_idle', True))}"
        ),
        "",
        "[语音与键控配置]",
        f"输入法引擎: {engine_label} ({engine})",
        f"语音快捷键: {format_hotkey_display(hotkey)} ({hotkey}, style={style})",
        (
            f"侧键短按(翻译键): {'开启' if tc_cfg.get('enabled', True) else '关闭'} -> "
            f"{tc_cfg.get('label', '回车')} ({format_hotkey_display(str(tc_cfg.get('hotkey', 'enter')))})"
        ),
        (
            f"四向手势: {'开启' if gesture_cfg.get('enabled', True) else '关闭'} "
            f"trigger={gesture_cfg.get('trigger_keys', ['trans_long'])} "
            f"deadzone={gesture_cfg.get('deadzone_px', 50)}px "
            f"dwell={gesture_cfg.get('confirm_dwell_ms', 420)}ms"
        ),
        (
            f"UI 偏好: theme={ui_cfg.get('theme', 'system')}, "
            f"gesture_hud={bool(ui_cfg.get('show_gesture_hud', True))}, "
            f"beep={bool(ui_cfg.get('beep_feedback', True))}"
        ),
        "",
        "[最近日志 (最多 40 行，已脱敏)]",
    ]

    target_log = (
        Path(log_path)
        if log_path is not None
        else (get_project_root() / "_workflow" / "logs" / "voxmouse.log")
    )
    if target_log.is_file():
        try:
            raw_lines = target_log.read_text(encoding="utf-8", errors="replace").splitlines()
            tail_lines = raw_lines[-40:]
            if tail_lines:
                lines.extend(sanitize_log_text(line) for line in tail_lines)
            else:
                lines.append("(日志文件为空)")
        except Exception as exc:
            lines.append(f"(读取日志失败: {type(exc).__name__})")
    else:
        lines.append("(未找到日志文件)")

    return sanitize_log_text("\n".join(lines))


def copy_text_to_clipboard(text: str) -> bool:
    """纯 Win32 user32/kernel32 ctypes 写入剪贴板（UTF-16LE，零第三方依赖）。"""
    if sys.platform != "win32":
        return False

    payload = ("" if text is None else str(text)) + "\x00"
    raw_bytes = payload.encode("utf-16-le")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    opened = False
    for _ in range(3):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)

    if not opened:
        logger.warning("OpenClipboard 失败 last_error=%d", ctypes.get_last_error())
        return False

    hglobal = None
    try:
        if not user32.EmptyClipboard():
            return False

        hglobal = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(raw_bytes))
        if not hglobal:
            return False

        ptr = kernel32.GlobalLock(hglobal)
        if not ptr:
            kernel32.GlobalFree(hglobal)
            hglobal = None
            return False

        try:
            ctypes.memmove(ptr, raw_bytes, len(raw_bytes))
        finally:
            kernel32.GlobalUnlock(hglobal)

        if not user32.SetClipboardData(_CF_UNICODETEXT, hglobal):
            kernel32.GlobalFree(hglobal)
            hglobal = None
            return False

        # SetClipboardData 成功后内存所有权转移给系统，不可 GlobalFree
        hglobal = None
        return True
    except Exception:
        logger.warning("写入系统剪贴板失败", exc_info=True)
        if hglobal:
            try:
                kernel32.GlobalFree(hglobal)
            except Exception:
                pass
        return False
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def open_log_directory(log_dir: Path | None = None) -> bool:
    """在系统文件资源管理器中打开日志目录。"""
    target = (
        Path(log_dir)
        if log_dir is not None
        else (get_project_root() / "_workflow" / "logs")
    )
    try:
        target.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True
        return False
    except Exception:
        logger.warning("打开日志目录失败 path=%s", target, exc_info=True)
        return False


def _clamp_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    return max(low, min(high, num))


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def validate_and_normalize_import_config(raw: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化外部导入的配置字典，过滤非法字段并安全合并至 DEFAULT_CONFIG。"""
    if not isinstance(raw, dict):
        raise ValueError("导入的配置必须为 JSON 对象（dict）")

    # 仅白名单接收已知顶层配置节
    filtered: dict[str, Any] = {}
    for section in _ALLOWED_TOP_SECTIONS:
        val = raw.get(section)
        if isinstance(val, dict):
            filtered[section] = copy.deepcopy(val)

    merged = _deep_merge(DEFAULT_CONFIG, filtered)

    # 1. app
    app = merged["app"]
    app["version"] = str(app.get("version") or DEFAULT_CONFIG["app"]["version"]).strip()
    app["onboarding_completed"] = bool(app.get("onboarding_completed", False))
    app["autostart"] = bool(app.get("autostart", False))

    # 2. device
    dev = merged["device"]
    dev["mac"] = str(dev.get("mac") or DEFAULT_CONFIG["device"]["mac"]).strip().lower()
    dev["vid"] = str(dev.get("vid") or DEFAULT_CONFIG["device"]["vid"]).strip()
    dev["pid"] = str(dev.get("pid") or DEFAULT_CONFIG["device"]["pid"]).strip()
    dev["auto_reconnect_sec"] = _clamp_float(dev.get("auto_reconnect_sec"), 3.0, 0.5, 60.0)

    # 3. audio
    audio = merged["audio"]
    kw = str(audio.get("output_device_keyword") or "CABLE Input").strip()
    audio["output_device_keyword"] = kw or "CABLE Input"
    sr = _clamp_int(audio.get("sample_rate"), 16000, 8000, 48000)
    audio["sample_rate"] = sr if sr in _ALLOWED_SAMPLE_RATES else 16000
    ch = _clamp_int(audio.get("channels"), 1, 1, 2)
    audio["channels"] = ch if ch in (1, 2) else 1
    audio["gain"] = round(_clamp_float(audio.get("gain"), 1.5, 0.1, 5.0), 3)
    audio["highpass_enabled"] = bool(audio.get("highpass_enabled", True))
    audio["agc_enabled"] = bool(audio.get("agc_enabled", True))
    audio["release_stream_when_idle"] = bool(audio.get("release_stream_when_idle", True))

    # 4. voice
    voice = merged["voice"]
    voice["mode"] = "toggle"
    raw_vkeys = voice.get("trigger_keys")
    if isinstance(raw_vkeys, list):
        clean_vkeys = [k for k in raw_vkeys if isinstance(k, str) and k in _VALID_KEY_NAMES]
        voice["trigger_keys"] = clean_vkeys or ["voice_click", "voice_long"]
    else:
        voice["trigger_keys"] = ["voice_click", "voice_long"]

    raw_profiles = voice.get("engine_profiles")
    wetype_override = (
        raw_profiles.get("wetype")
        if isinstance(raw_profiles, dict) and isinstance(raw_profiles.get("wetype"), dict)
        else {}
    )
    profiles = {
        "wetype": _deep_merge(DEFAULT_CONFIG["voice"]["engine_profiles"]["wetype"], wetype_override)
    }
    voice["engine_profiles"] = profiles
    voice["engine"] = "wetype"

    resolved_engine, resolved_hotkey, resolved_style = resolve_voice_binding({"voice": voice})
    voice["engine"] = resolved_engine
    voice["ime_trigger_hotkey"] = resolved_hotkey
    voice["ime_stop_hotkey"] = resolved_hotkey
    voice["ime_hotkey_style"] = resolved_style
    voice["start_delay_ms"] = _clamp_int(voice.get("start_delay_ms"), 120, 0, 2000)
    voice["stop_tail_ms"] = _clamp_int(voice.get("stop_tail_ms"), 250, 0, 2000)
    voice["max_duration_sec"] = _clamp_float(voice.get("max_duration_sec"), 60.0, 0.0, 600.0)
    voice["auto_stop_silence_sec"] = _clamp_float(voice.get("auto_stop_silence_sec"), 0.0, 0.0, 60.0)

    # 5. translate_click
    tc = merged["translate_click"]
    tc["enabled"] = bool(tc.get("enabled", True))
    tc["label"] = str(tc.get("label") or "回车").strip() or "回车"
    tc["hotkey"] = str(tc.get("hotkey") or "enter").strip().lower() or "enter"

    # 6. gesture
    gesture = merged["gesture"]
    gesture["enabled"] = bool(gesture.get("enabled", True))
    raw_gkeys = gesture.get("trigger_keys")
    if isinstance(raw_gkeys, list):
        clean_gkeys = [k for k in raw_gkeys if isinstance(k, str) and k in _VALID_KEY_NAMES]
        gesture["trigger_keys"] = clean_gkeys or ["trans_long"]
    else:
        gesture["trigger_keys"] = ["trans_long"]
    gesture["deadzone_px"] = _clamp_int(gesture.get("deadzone_px"), 50, 10, 400)
    gesture["confirm_dwell_ms"] = _clamp_int(gesture.get("confirm_dwell_ms"), 420, 0, 1200)
    gesture["timeout_sec"] = _clamp_float(gesture.get("timeout_sec"), 4.0, 0.3, 15.0)
    gesture["cancel_on_click"] = bool(gesture.get("cancel_on_click", True))

    default_actions = DEFAULT_CONFIG["gesture"]["actions"]
    raw_actions = gesture.get("actions") if isinstance(gesture.get("actions"), dict) else {}
    clean_actions: dict[str, dict[str, str]] = {}
    for d in _GESTURE_DIRECTIONS:
        item = raw_actions.get(d) if isinstance(raw_actions.get(d), dict) else {}
        def_item = default_actions[d]
        clean_actions[d] = {
            "label": str(item.get("label") or def_item["label"]).strip() or def_item["label"],
            "hotkey": str(item.get("hotkey") or def_item["hotkey"]).strip().lower() or def_item["hotkey"],
        }
    gesture["actions"] = clean_actions

    # 7. ui（移除旧版冗余 show_voice_hud 字段）
    ui = merged["ui"]
    ui.pop("show_voice_hud", None)
    theme = str(ui.get("theme") or "system").strip().lower()
    ui["theme"] = theme if theme in _ALLOWED_THEMES else "system"
    ui["show_gesture_hud"] = bool(ui.get("show_gesture_hud", True))
    ui["beep_feedback"] = bool(ui.get("beep_feedback", True))

    return merged


# --- Win32 UIPI 权限检测与管理员重启 ---

_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION_CLASS = 20
_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_SW_SHOWNORMAL = 1
_ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", _ULONG_PTR),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _query_process_token_elevated(
    advapi32: ctypes.WinDLL,
    kernel32: ctypes.WinDLL,
    process_handle: int,
) -> bool | None:
    """查询指定进程句柄是否已提权。

    返回：
    - `True` / `False`: 成功获取 TokenElevation；
    - `None`: 无法打开令牌（例如 `ERROR_ACCESS_DENIED` 或其他失败）。
    """
    token_handle = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, _TOKEN_QUERY, ctypes.byref(token_handle)):
        return None
    try:
        elevation = _TOKEN_ELEVATION()
        ret_len = wintypes.DWORD(0)
        ok = advapi32.GetTokenInformation(
            token_handle,
            _TOKEN_ELEVATION_CLASS,
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(ret_len),
        )
        if not ok:
            return None
        return bool(elevation.TokenIsElevated != 0)
    finally:
        try:
            kernel32.CloseHandle(token_handle)
        except Exception:
            pass


def is_current_process_elevated() -> bool:
    """调用 Win32 OpenProcessToken + GetTokenInformation(TokenElevation) 检测当前进程是否管理员权限。"""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL

        hproc = kernel32.GetCurrentProcess()
        result = _query_process_token_elevated(advapi32, kernel32, hproc)
        return bool(result is True)
    except Exception:
        logger.debug("检测当前进程管理员权限失败", exc_info=True)
        return False


def check_chatterfly_uipi_status() -> dict[str, Any]:
    """检测本机 Chatterfly 的 `voiceinput.exe` 是否以高权限运行并可能触发 Windows UIPI 拦截。

    返回字典：
    `{"running": bool, "elevated": bool, "self_elevated": bool, "uipi_blocked": bool}`
    全程异常安全，在沙盒、无权限或非 Windows 环境下优雅返回 False。
    """
    self_elevated = is_current_process_elevated()
    result: dict[str, Any] = {
        "running": False,
        "elevated": False,
        "self_elevated": self_elevated,
        "uipi_blocked": False,
    }
    if sys.platform != "win32":
        return result

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL

        snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
            return result

        running = False
        elevated = False
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            has_item = bool(kernel32.Process32FirstW(snapshot, ctypes.byref(entry)))
            while has_item:
                exe_name = str(entry.szExeFile or "").strip().lower()
                if exe_name == "voiceinput.exe":
                    pid = int(entry.th32ProcessID)
                    hproc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                    if hproc:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            buf_len = wintypes.DWORD(len(buf))
                            img_path = ""
                            if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(buf_len)):
                                img_path = buf.value
                            if "chatterfly" in img_path.lower():
                                running = True
                                token_elev = _query_process_token_elevated(advapi32, kernel32, hproc)
                                if token_elev is True:
                                    elevated = True
                                elif token_elev is None:
                                    # 普通权限进程对高权限同用户进程调用 OpenProcessToken 会返回 ERROR_ACCESS_DENIED(5)
                                    last_err = ctypes.get_last_error()
                                    if not self_elevated and last_err == _ERROR_ACCESS_DENIED:
                                        elevated = True
                        finally:
                            try:
                                kernel32.CloseHandle(hproc)
                            except Exception:
                                pass
                has_item = bool(kernel32.Process32NextW(snapshot, ctypes.byref(entry)))
        finally:
            try:
                kernel32.CloseHandle(snapshot)
            except Exception:
                pass

        result["running"] = running
        result["elevated"] = elevated
        result["uipi_blocked"] = bool(running and elevated and not self_elevated)
        return result
    except Exception:
        logger.debug("检测 Chatterfly UIPI 状态失败", exc_info=True)
        return result


def relaunch_as_admin(args: list[str] | None = None) -> bool:
    """调用 Win32 ShellExecuteW('runas') 以管理员权限重启声鼠 VoxMouse 主程序。"""
    if sys.platform != "win32":
        return False
    try:
        if getattr(sys, "frozen", False):
            executable = str(Path(sys.executable).resolve())
            cmd_args = list(args) if args is not None else list(sys.argv[1:])
        else:
            exe_path = Path(sys.executable).resolve()
            pythonw = exe_path.with_name("pythonw.exe")
            executable = str(pythonw if pythonw.exists() else exe_path)
            entry_script = str((get_project_root() / "run_voxmouse.py").resolve())
            extra_args = list(args) if args is not None else list(sys.argv[1:])
            cmd_args = [entry_script, *extra_args]

        params = subprocess.list2cmdline(cmd_args) if cmd_args else ""
        cwd = str(get_project_root())

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p

        ret = shell32.ShellExecuteW(None, "runas", executable, params, cwd, _SW_SHOWNORMAL)
        ret_code = int(ret or 0)
        if ret_code <= 32:
            logger.warning("ShellExecuteW(runas) 未能提权启动 ret=%d", ret_code)
            return False
        return True
    except Exception:
        logger.warning("管理员权限重启声鼠主程序失败", exc_info=True)
        return False
