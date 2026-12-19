"""声鼠 VoxMouse 小米澎湃 OS（Xiaomi HyperOS + 正版 MiSans）主设置界面与六步首次设置向导。

架构说明：
- 在 Windows 上，pywebview (WebView2/WinForms) 必须在独立进程的主线程运行消息循环，
  与 pystray 系统托盘主线程彻底隔离，避免消息泵冲突。
- `open_settings_window()` 通过独立子进程拉起本模块 (`python -m mouse_voice.ui.settings_app`)，
  并在父进程轻量监听 `config.json` 变更实现保存即生效的热重载。
- 与主程序的实时硬件状态同步通过 `_workflow/logs/runtime_status.json` 与
  `_workflow/logs/ui_command.json` 原子交换，零锁阻塞。
- 启动 pywebview 时通过本地 `127.0.0.1` 随机端口轻量静态服务提供 `index.html` 与正版
  `MiSans` 离线字体，彻底规避 WebView2 的 `file://` 跨源字体拦截，同时兼容源码与 PyInstaller 打包。
"""

from __future__ import annotations

import argparse
import base64
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable

from mouse_voice.audio.cable_sink import CableAudioSink
from mouse_voice.core.config import (
    DEFAULT_CONFIG,
    apply_voice_engine,
    get_config_path,
    get_project_root,
    load_config,
    resolve_voice_binding,
    save_config,
)
from mouse_voice.core.system_utils import (
    build_sanitized_diagnostics,
    copy_text_to_clipboard,
    get_autostart,
    open_log_directory,
    set_autostart,
    validate_and_normalize_import_config,
)

logger = logging.getLogger(__name__)

WINDOW_TITLE = "声鼠 VoxMouse"
_VBCABLE_DOWNLOAD_URL = "https://vb-audio.com/Cable/"

# 2×4 四向手势快捷预设（第 8 项为“+ 自定义”直接激活键盘录制）
GESTURE_QUICK_PRESETS: list[dict[str, str]] = [
    {"label": "复制", "hotkey": "ctrl+c"},
    {"label": "粘贴", "hotkey": "ctrl+v"},
    {"label": "撤销", "hotkey": "ctrl+z"},
    {"label": "换行", "hotkey": "shift+enter"},
    {"label": "空格", "hotkey": "space"},
    {"label": "删除", "hotkey": "backspace"},
    {"label": "全选", "hotkey": "ctrl+a"},
]

# ---------------------------------------------------------------------------
# 子进程管理与热重载监听（父进程调用）
# ---------------------------------------------------------------------------

_proc_lock = threading.Lock()
_active_process: subprocess.Popen[Any] | None = None
_cached_mouse_data_uri: str | None = None


def _logs_dir() -> Path:
    return get_project_root() / "_workflow" / "logs"


def _runtime_status_path() -> Path:
    return _logs_dir() / "runtime_status.json"


def _ui_command_path() -> Path:
    return _logs_dir() / "ui_command.json"


def _ui_nav_path() -> Path:
    return _logs_dir() / "ui_nav.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _extract_mac_tail(mac: str) -> str:
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(mac or "")).upper()
    if len(cleaned) >= 4:
        tail = cleaned[-4:]
        return f"{tail[:2]}:{tail[2:]}"
    return "--:--"


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _watch_config_while_open(
    proc: subprocess.Popen[Any],
    cfg_path: Path,
    on_config_changed: Callable[[dict[str, Any]], None],
) -> None:
    """在设置子进程存活期间轻量检测 config.json 写入并触发热重载回调。"""
    last_sig = _file_signature(cfg_path)
    last_content = ""
    if cfg_path.exists():
        try:
            last_content = cfg_path.read_text(encoding="utf-8")
        except OSError:
            pass

    def _check_once() -> None:
        nonlocal last_sig, last_content
        sig = _file_signature(cfg_path)
        if sig is None or sig == last_sig:
            return
        try:
            content = cfg_path.read_text(encoding="utf-8")
        except OSError:
            return
        last_sig = sig
        if content == last_content:
            return
        last_content = content
        try:
            cfg = load_config(cfg_path)
            on_config_changed(cfg)
        except Exception:
            logger.exception("热重载 config.json 回调执行异常")

    while proc.poll() is None:
        time.sleep(0.35)
        _check_once()

    time.sleep(0.1)
    _check_once()


def _try_focus_existing_settings_window() -> None:
    """若设置窗口已打开，尝试将其带到前台。"""
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.FindWindowW(None, WINDOW_TITLE)
        if hwnd:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def open_settings_window(
    config_path: Path | str | None = None,
    on_config_changed: Callable[[dict[str, Any]], None] | None = None,
    *,
    start_wizard: bool = False,
    initial_page: str | None = None,
) -> subprocess.Popen[Any]:
    """以独立子进程启动设置/向导窗口，避免与托盘主线程冲突。"""
    global _active_process

    cfg_path = get_config_path(config_path)

    with _proc_lock:
        if _active_process is not None and _active_process.poll() is None:
            # 窗口已在运行：写入导航信号以支持直接切换至向导或指定页面，再聚焦窗口
            try:
                _atomic_write_json(
                    _ui_nav_path(),
                    {
                        "mode": "wizard" if start_wizard else "main",
                        "page": initial_page or "keys",
                        "ts": time.time(),
                    },
                )
            except Exception:
                pass
            _try_focus_existing_settings_window()
            return _active_process

        env = os.environ.copy()
        src_dir = str(get_project_root() / "src")
        existing_pp = env.get("PYTHONPATH", "")
        if src_dir not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = (
                f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
            )

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--settings", "--config", str(cfg_path)]
        else:
            cmd = [
                sys.executable,
                "-m",
                "mouse_voice.ui.settings_app",
                "--config",
                str(cfg_path),
            ]
        if start_wizard:
            cmd.append("--wizard")
        if initial_page in ("keys", "conn", "settings"):
            cmd.extend(["--page", initial_page])

        creation_flags = 0
        if os.name == "nt":
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = subprocess.Popen(
            cmd,
            cwd=str(get_project_root()),
            env=env,
            creationflags=creation_flags,
        )
        _active_process = proc

    if on_config_changed is not None:
        watcher = threading.Thread(
            target=_watch_config_while_open,
            args=(proc, cfg_path, on_config_changed),
            name="SettingsConfigWatcher",
            daemon=True,
        )
        watcher.start()

    return proc


# ---------------------------------------------------------------------------
# 配置清洗与 pywebview JS <-> Python 桥接 API
# ---------------------------------------------------------------------------


def sanitize_config(raw: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    """对来自界面的配置字典做严格类型清洗、范围约束与字段同步。"""
    merged = copy.deepcopy(base if base is not None else DEFAULT_CONFIG)

    def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
        try:
            f = float(val)
            if f != f:
                return default
            return round(max(lo, min(hi, f)), 2)
        except (TypeError, ValueError):
            return default

    def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
        try:
            return max(lo, min(hi, int(round(float(val)))))
        except (TypeError, ValueError):
            return default

    if isinstance(raw.get("app"), dict):
        ap = raw["app"]
        merged.setdefault("app", copy.deepcopy(DEFAULT_CONFIG["app"]))
        if "onboarding_completed" in ap:
            merged["app"]["onboarding_completed"] = bool(ap["onboarding_completed"])
        if "autostart" in ap:
            merged["app"]["autostart"] = bool(ap["autostart"])

    if isinstance(raw.get("device"), dict):
        d = raw["device"]
        if isinstance(d.get("mac"), str) and d["mac"].strip():
            merged["device"]["mac"] = d["mac"].strip().lower()
        merged["device"]["auto_reconnect_sec"] = _clamp_float(
            d.get("auto_reconnect_sec"), 1.0, 30.0, merged["device"]["auto_reconnect_sec"]
        )

    if isinstance(raw.get("audio"), dict):
        a = raw["audio"]
        if isinstance(a.get("output_device_keyword"), str) and a["output_device_keyword"].strip():
            merged["audio"]["output_device_keyword"] = a["output_device_keyword"].strip()
        merged["audio"]["gain"] = _clamp_float(
            a.get("gain"), 0.5, 5.0, merged["audio"]["gain"]
        )
        if "highpass_enabled" in a:
            merged["audio"]["highpass_enabled"] = bool(a["highpass_enabled"])
        if "agc_enabled" in a:
            merged["audio"]["agc_enabled"] = bool(a["agc_enabled"])
        if "release_stream_when_idle" in a:
            merged["audio"]["release_stream_when_idle"] = bool(a["release_stream_when_idle"])

    if isinstance(raw.get("voice"), dict):
        v = raw["voice"]
        if isinstance(v.get("engine_profiles"), dict):
            profiles = merged["voice"].setdefault(
                "engine_profiles", copy.deepcopy(DEFAULT_CONFIG["voice"]["engine_profiles"])
            )
            for eng_key, p_val in v["engine_profiles"].items():
                if eng_key in profiles and isinstance(p_val, dict):
                    if isinstance(p_val.get("label"), str) and p_val["label"].strip():
                        profiles[eng_key]["label"] = p_val["label"].strip()[:24]
                    if isinstance(p_val.get("hotkey"), str) and p_val["hotkey"].strip():
                        profiles[eng_key]["hotkey"] = p_val["hotkey"].strip().lower()[:40]
                    if str(p_val.get("style", "")).strip().lower() in ("hold", "tap"):
                        profiles[eng_key]["style"] = str(p_val["style"]).strip().lower()

        if isinstance(v.get("engine"), str) and v["engine"].strip().lower() in merged["voice"].get("engine_profiles", {}):
            eng = v["engine"].strip().lower()
            custom_hk = v.get("ime_trigger_hotkey") if isinstance(v.get("ime_trigger_hotkey"), str) else None
            custom_st = v.get("ime_hotkey_style") if isinstance(v.get("ime_hotkey_style"), str) else None
            apply_voice_engine(merged, eng, custom_hotkey=custom_hk, custom_style=custom_st)
        else:
            if isinstance(v.get("ime_trigger_hotkey"), str) and v["ime_trigger_hotkey"].strip():
                merged["voice"]["ime_trigger_hotkey"] = v["ime_trigger_hotkey"].strip().lower()[:40]
                merged["voice"]["ime_stop_hotkey"] = merged["voice"]["ime_trigger_hotkey"]
            if str(v.get("ime_hotkey_style", "")).strip().lower() in ("hold", "tap"):
                merged["voice"]["ime_hotkey_style"] = str(v["ime_hotkey_style"]).strip().lower()

        merged["voice"]["start_delay_ms"] = _clamp_int(
            v.get("start_delay_ms"), 0, 1000, merged["voice"]["start_delay_ms"]
        )
        merged["voice"]["stop_tail_ms"] = _clamp_int(
            v.get("stop_tail_ms"), 0, 1500, merged["voice"]["stop_tail_ms"]
        )
        merged["voice"]["max_duration_sec"] = _clamp_int(
            v.get("max_duration_sec"), 5, 300, merged["voice"]["max_duration_sec"]
        )

    if isinstance(raw.get("translate_click"), dict):
        tc = raw["translate_click"]
        merged.setdefault("translate_click", copy.deepcopy(DEFAULT_CONFIG["translate_click"]))
        if "enabled" in tc:
            merged["translate_click"]["enabled"] = bool(tc["enabled"])
        if isinstance(tc.get("label"), str) and tc["label"].strip():
            merged["translate_click"]["label"] = tc["label"].strip()[:12]
        if isinstance(tc.get("hotkey"), str) and tc["hotkey"].strip():
            merged["translate_click"]["hotkey"] = tc["hotkey"].strip().lower()[:40]

    if isinstance(raw.get("gesture"), dict):
        g = raw["gesture"]
        if "enabled" in g:
            merged["gesture"]["enabled"] = bool(g["enabled"])
        if "cancel_on_click" in g:
            merged["gesture"]["cancel_on_click"] = bool(g["cancel_on_click"])
        merged["gesture"]["deadzone_px"] = _clamp_int(
            g.get("deadzone_px"), 20, 120, merged["gesture"]["deadzone_px"]
        )
        merged["gesture"]["confirm_dwell_ms"] = _clamp_int(
            g.get("confirm_dwell_ms"),
            200,
            900,
            int(merged["gesture"].get("confirm_dwell_ms", 420)),
        )
        merged["gesture"]["timeout_sec"] = _clamp_float(
            g.get("timeout_sec"), 1.0, 5.0, merged["gesture"]["timeout_sec"]
        )
        if isinstance(g.get("actions"), dict):
            for direction in ("up", "down", "left", "right"):
                act = g["actions"].get(direction)
                if isinstance(act, dict):
                    label = (
                        str(act.get("label", "")).strip()
                        or merged["gesture"]["actions"][direction]["label"]
                    )
                    hotkey = str(act.get("hotkey", "")).strip().lower()
                    merged["gesture"]["actions"][direction] = {
                        "label": label[:12],
                        "hotkey": hotkey[:40] or merged["gesture"]["actions"][direction]["hotkey"],
                    }

    if isinstance(raw.get("ui"), dict):
        u = raw["ui"]
        merged.setdefault("ui", copy.deepcopy(DEFAULT_CONFIG["ui"]))
        merged["ui"].pop("show_voice_hud", None)
        if str(u.get("theme", "")).strip().lower() in ("system", "light", "dark"):
            merged["ui"]["theme"] = str(u["theme"]).strip().lower()
        if "show_gesture_hud" in u:
            merged["ui"]["show_gesture_hud"] = bool(u["show_gesture_hud"])
        if "beep_feedback" in u:
            merged["ui"]["beep_feedback"] = bool(u["beep_feedback"])

    merged.get("ui", {}).pop("show_voice_hud", None)
    return merged


def _compute_adaptive_window_size(target_w: int, target_h: int) -> tuple[int, int]:
    """通过 Win32 SPI_GETWORKAREA 读取可用工作区与 DPI 缩放，返回安全逻辑像素尺寸。"""
    if sys.platform != "win32":
        return (target_w, target_h)
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        rect = wintypes.RECT()
        spi_getworkarea = 0x0030
        if not user32.SystemParametersInfoW(spi_getworkarea, 0, ctypes.byref(rect), 0):
            return (target_w, target_h)

        raw_w = max(1, rect.right - rect.left)
        raw_h = max(1, rect.bottom - rect.top)

        # 当进程已启用 DPI 感知时，SPI_GETWORKAREA 返回物理像素且 GetDpiForSystem 返回实际 DPI；
        # 当进程未启用 DPI 感知时，SPI_GETWORKAREA 已为 96-DPI 逻辑像素且 GetDpiForSystem 返回 96。
        # 两种情况下 raw / (dpi / 96.0) 均准确对应 pywebview 所需的 96-DPI 逻辑像素。
        dpi = 96
        try:
            get_dpi = getattr(user32, "GetDpiForSystem", None)
            if get_dpi is not None:
                get_dpi.restype = wintypes.UINT
                val = int(get_dpi())
                if val >= 96:
                    dpi = val
        except Exception:
            dpi = 96

        if dpi == 96:
            try:
                gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
                hdc = user32.GetDC(None)
                if hdc:
                    try:
                        val = int(gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
                        if val >= 96:
                            dpi = val
                    finally:
                        user32.ReleaseDC(None, hdc)
            except Exception:
                pass

        scale = max(1.0, dpi / 96.0)
        work_w = int(round(raw_w / scale))
        work_h = int(round(raw_h / scale))

        clamped_w = min(target_w, max(860, work_w - 48))
        clamped_h = min(target_h, max(620, work_h - 48))
        return (clamped_w, clamped_h)
    except Exception:
        logger.debug("读取屏幕可用工作区失败，回退默认窗口尺寸", exc_info=True)
        return (target_w, target_h)


def _read_runtime_status_safe(config: dict[str, Any]) -> dict[str, Any]:
    mac_tail = _extract_mac_tail(str(config.get("device", {}).get("mac", "")))
    default_rt: dict[str, Any] = {
        "updated_at": 0.0,
        "connected": False,
        "device_name": "Mi Smart Mouse",
        "mac_tail": mac_tail,
        "battery": None,
        "state": "disconnected",
        "error_message": "",
        "active_audio_endpoint": "",
        "is_fallback_16ch": False,
        "last_key_event": {"key": "", "code": 0, "sn": 0, "ts": 0.0},
        "voice_test": {
            "voice_key_triggered": False,
            "voice_key_ts": 0.0,
            "audio_stream_received": False,
            "audio_frames_count": 0,
            "audio_stream_ts": 0.0,
            "audio_delivered_cable": False,
            "cable_endpoint": "",
        },
    }
    rt_path = _runtime_status_path()
    if rt_path.is_file():
        try:
            raw = json.loads(rt_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                default_rt.update(raw)
                if isinstance(raw.get("voice_test"), dict):
                    vt = copy.deepcopy(default_rt["voice_test"])
                    vt.update(raw["voice_test"])
                    default_rt["voice_test"] = vt
                if isinstance(raw.get("last_key_event"), dict):
                    lk = copy.deepcopy(default_rt["last_key_event"])
                    lk.update(raw["last_key_event"])
                    default_rt["last_key_event"] = lk
        except Exception:
            pass
    if not default_rt.get("mac_tail") or default_rt.get("mac_tail") == "--:--":
        default_rt["mac_tail"] = mac_tail
    return default_rt


class SettingsBridge:
    """暴露给 pywebview 前端 JS 的桥接 API。"""

    def __init__(self, config_path: Path | str | None = None) -> None:
        self._config_path = get_config_path(config_path)
        self._window: Any = None
        self._last_nav_ts: float = 0.0

    def bind_window(self, window: Any) -> None:
        self._window = window

    def get_config(self) -> dict[str, Any]:
        return load_config(self._config_path)

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            current = load_config(self._config_path)
            cleaned = sanitize_config(payload, base=current)
            saved_path = save_config(cleaned, path=self._config_path)
            return {
                "ok": True,
                "path": str(saved_path),
                "config": cleaned,
                "message": "配置已实时生效",
            }
        except Exception as exc:
            logger.exception("保存设置失败")
            return {"ok": False, "message": f"保存失败：{exc}"}

    def switch_voice_engine(
        self,
        engine: str,
        custom_hotkey: str | None = None,
        custom_style: str | None = None,
    ) -> dict[str, Any]:
        try:
            current = load_config(self._config_path)
            updated = apply_voice_engine(
                current,
                engine,
                custom_hotkey=custom_hotkey,
                custom_style=custom_style,
            )
            save_config(updated, path=self._config_path)
            return {
                "ok": True,
                "config": updated,
                "message": "语音输入端已切换并生效",
            }
        except Exception as exc:
            logger.exception("切换语音输入端失败 engine=%s", engine)
            return {"ok": False, "message": f"切换失败：{exc}"}

    def complete_onboarding(self) -> dict[str, Any]:
        try:
            current = load_config(self._config_path)
            current.setdefault("app", copy.deepcopy(DEFAULT_CONFIG["app"]))
            current["app"]["onboarding_completed"] = True
            save_config(current, path=self._config_path)
            return {"ok": True, "config": current, "message": "首次设置已完成"}
        except Exception as exc:
            logger.exception("保存向导完成状态失败")
            return {"ok": False, "message": f"保存失败：{exc}"}

    def get_runtime_status(self) -> dict[str, Any]:
        cfg = load_config(self._config_path)
        rt = _read_runtime_status_safe(cfg)

        # 检查是否收到托盘发来的页面/向导切换信号
        nav_path = _ui_nav_path()
        if nav_path.is_file():
            try:
                nav = json.loads(nav_path.read_text(encoding="utf-8"))
                ts = float(nav.get("ts", 0.0))
                if ts > self._last_nav_ts:
                    self._last_nav_ts = ts
                    rt["_nav"] = nav
                nav_path.unlink(missing_ok=True)
            except Exception:
                pass
        return rt

    def probe_vbcable(self) -> dict[str, Any]:
        try:
            cfg = load_config(self._config_path)
            kw = str(cfg.get("audio", {}).get("output_device_keyword", "CABLE Input"))
            return CableAudioSink.probe_vbcable_status(kw)
        except Exception as exc:
            logger.warning("探测 VB-Cable 状态失败: %s", exc)
            return {
                "installed": False,
                "active_endpoint_name": "",
                "is_fallback_16ch": False,
                "default_input_name": "",
                "default_input_is_cable": False,
                "sample_rate": 16000,
                "candidates": [],
            }

    def test_audio_cable(self) -> dict[str, Any]:
        try:
            cfg = load_config(self._config_path)
            sink = CableAudioSink(config=cfg)
            ok = sink.play_test_tone(duration_sec=0.25, freq_hz=440.0, amplitude=0.18)
            probe = CableAudioSink.probe_vbcable_status(
                str(cfg.get("audio", {}).get("output_device_keyword", "CABLE Input"))
            )
            endpoint = probe.get("active_endpoint_name") or "VB-Cable"
            if ok:
                return {
                    "ok": True,
                    "endpoint": endpoint,
                    "probe": probe,
                    "message": "轻柔检测音已注入虚拟音频线",
                }
            return {
                "ok": False,
                "endpoint": endpoint,
                "probe": probe,
                "message": "未检测到可用的 VB-Cable 通路",
            }
        except Exception as exc:
            logger.warning("测试音频通路失败: %s", exc)
            return {"ok": False, "message": f"测试失败：{exc}"}

    def reconnect_mouse(self) -> dict[str, Any]:
        try:
            _atomic_write_json(
                _ui_command_path(),
                {
                    "id": uuid.uuid4().hex,
                    "command": "reconnect",
                    "ts": time.time(),
                },
            )
            return {"ok": True, "message": "已发送重新连接指令"}
        except Exception as exc:
            logger.warning("写入重连指令失败: %s", exc)
            return {"ok": False, "message": f"重连请求失败：{exc}"}

    def reset_voice_test(self) -> dict[str, Any]:
        try:
            _atomic_write_json(
                _ui_command_path(),
                {
                    "id": uuid.uuid4().hex,
                    "command": "reset_voice_test",
                    "ts": time.time(),
                },
            )
            return {"ok": True}
        except Exception:
            return {"ok": False}

    def get_autostart_status(self) -> dict[str, Any]:
        return {"enabled": get_autostart()}

    def set_autostart_enabled(self, enabled: bool) -> dict[str, Any]:
        target = bool(enabled)
        ok = set_autostart(target)
        actual = get_autostart() if ok else get_autostart()
        try:
            cfg = load_config(self._config_path)
            cfg.setdefault("app", copy.deepcopy(DEFAULT_CONFIG["app"]))
            cfg["app"]["autostart"] = actual
            save_config(cfg, path=self._config_path)
        except Exception:
            logger.warning("同步开机自启配置字段失败", exc_info=True)
        return {
            "ok": ok,
            "enabled": actual,
            "message": ("已开启开机自动启动" if actual else "已关闭开机自动启动") if ok else "更新系统启动项失败",
        }

    def copy_diagnostics(self) -> dict[str, Any]:
        try:
            cfg = load_config(self._config_path)
            rt = _read_runtime_status_safe(cfg)
            rt["vbcable"] = self.probe_vbcable()
            text = build_sanitized_diagnostics(cfg, runtime=rt)
            copied = copy_text_to_clipboard(text)
            if copied:
                return {"ok": True, "message": "脱敏诊断日志已复制到剪贴板"}
            return {"ok": False, "message": "写入系统剪贴板失败"}
        except Exception as exc:
            logger.exception("复制脱敏诊断日志失败")
            return {"ok": False, "message": f"生成诊断失败：{exc}"}

    def open_log_dir(self) -> dict[str, Any]:
        ok = open_log_directory()
        return {"ok": ok, "message": "已打开日志目录" if ok else "打开日志目录失败"}

    def open_url(self, url: str) -> dict[str, Any]:
        text = str(url or "").strip()
        if not text.startswith("https://"):
            return {"ok": False, "message": "仅支持打开 HTTPS 链接"}
        try:
            webbrowser.open(text)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def export_config(self) -> dict[str, Any]:
        try:
            cfg = load_config(self._config_path)
            target_path: Path | None = None

            if self._window is not None:
                import webview

                result = self._window.create_file_dialog(
                    webview.FileDialog.SAVE if hasattr(webview, "FileDialog") else webview.SAVE_DIALOG,
                    directory=str(get_project_root()),
                    save_filename="voxmouse_config_backup.json",
                    file_types=("JSON 配置文件 (*.json)",),
                )
                if not result:
                    return {"ok": False, "cancelled": True, "message": "已取消导出"}
                selected = result[0] if isinstance(result, (list, tuple)) else str(result)
                target_path = Path(selected)
            else:
                target_path = _logs_dir() / "voxmouse_config_backup.json"

            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return {
                "ok": True,
                "cancelled": False,
                "path": str(target_path),
                "message": f"配置已导出至 {target_path.name}",
            }
        except Exception as exc:
            logger.exception("导出配置失败")
            return {"ok": False, "cancelled": False, "message": f"导出失败：{exc}"}

    def import_config(self) -> dict[str, Any]:
        try:
            if self._window is None:
                return {"ok": False, "cancelled": False, "message": "当前环境不支持文件选择对话框"}

            import webview

            result = self._window.create_file_dialog(
                webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG,
                directory=str(get_project_root()),
                allow_multiple=False,
                file_types=("JSON 配置文件 (*.json)",),
            )
            if not result:
                return {"ok": False, "cancelled": True, "message": "已取消导入"}
            selected = result[0] if isinstance(result, (list, tuple)) else str(result)
            raw_text = Path(selected).read_text(encoding="utf-8")
            raw_obj = json.loads(raw_text)
            normalized = validate_and_normalize_import_config(raw_obj)
            save_config(normalized, path=self._config_path)
            return {
                "ok": True,
                "cancelled": False,
                "config": normalized,
                "message": "按键配置已导入并立即生效",
            }
        except Exception as exc:
            logger.exception("导入配置失败")
            return {"ok": False, "cancelled": False, "message": f"导入失败：{exc}"}

    def reset_defaults(self) -> dict[str, Any]:
        try:
            current = load_config(self._config_path)
            defaults = copy.deepcopy(DEFAULT_CONFIG)
            defaults["app"]["onboarding_completed"] = bool(
                current.get("app", {}).get("onboarding_completed", False)
            )
            save_config(defaults, path=self._config_path)
            return {
                "ok": True,
                "config": defaults,
                "message": "已恢复默认设置并保存",
            }
        except Exception as exc:
            logger.exception("恢复默认设置失败")
            return {"ok": False, "message": f"恢复默认失败：{exc}"}

    def close_window(self) -> None:
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 静态资源定位、离线字体服务与 HTML 构建纯函数
# ---------------------------------------------------------------------------


def _get_assets_root() -> Path:
    """定位 assets 目录，优先兼容 PyInstaller 打包后的 _MEIPASS 目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "assets"
        if bundled.is_dir():
            return bundled
    return get_project_root() / "assets"


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def _load_mouse_image_data_uri() -> str:
    """将真机微侧身透明图内联为 base64 Data URI，确保离线零加载失败。"""
    global _cached_mouse_data_uri
    if _cached_mouse_data_uri is not None:
        return _cached_mouse_data_uri

    img_path = _get_assets_root() / "images" / "mi_mouse_angled.png"
    if not img_path.is_file():
        img_path = get_project_root() / "assets" / "images" / "mi_mouse_angled.png"
    if img_path.is_file():
        try:
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            _cached_mouse_data_uri = f"data:image/png;base64,{b64}"
            return _cached_mouse_data_uri
        except OSError:
            logger.warning("读取真机图片失败 path=%s", img_path, exc_info=True)

    fallback_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 144 264">'
        '<rect x="22" y="12" width="100" height="240" rx="50" fill="#1e222b"/>'
        '<rect x="65" y="96" width="14" height="30" rx="7" fill="#df3b47"/>'
        "</svg>"
    )
    _cached_mouse_data_uri = "data:image/svg+xml;base64," + base64.b64encode(
        fallback_svg.encode("utf-8")
    ).decode("ascii")
    return _cached_mouse_data_uri


def build_settings_html(
    initial_config: dict[str, Any] | None = None,
    *,
    start_wizard: bool = False,
    initial_page: str = "keys",
    initial_wizard_step: str = "welcome",
    runtime_status: dict[str, Any] | None = None,
    vbcable_status: dict[str, Any] | None = None,
    autostart: bool | None = None,
    force_theme: str | None = None,
    font_base_url: str | None = None,
) -> str:
    """构建小米澎湃 OS + 正版 MiSans 3 页主界面与 6 步向导 HTML（纯函数）。"""
    cfg = copy.deepcopy(initial_config) if initial_config is not None else copy.deepcopy(DEFAULT_CONFIG)
    cfg.setdefault("ui", {}).pop("show_voice_hud", None)

    page = initial_page if initial_page in ("keys", "conn", "settings") else "keys"
    step = (
        initial_wizard_step
        if initial_wizard_step in ("welcome", "mouse", "audio", "voice_tool", "voice_test", "complete")
        else "welcome"
    )

    cfg_theme = str(cfg.get("ui", {}).get("theme", "system")).strip().lower()
    if cfg_theme not in ("system", "light", "dark"):
        cfg_theme = "system"
    if force_theme in ("light", "dark"):
        resolved_theme = force_theme
        cfg["ui"]["theme"] = force_theme
    elif cfg_theme in ("light", "dark"):
        resolved_theme = cfg_theme
    else:
        resolved_theme = "light"

    rt = copy.deepcopy(runtime_status) if isinstance(runtime_status, dict) else _read_runtime_status_safe(cfg)
    if vbcable_status is not None:
        vb = copy.deepcopy(vbcable_status)
    else:
        vb = {
            "installed": True,
            "active_endpoint_name": rt.get("active_audio_endpoint") or "CABLE In 16ch",
            "is_fallback_16ch": bool(rt.get("is_fallback_16ch", True)),
            "default_input_name": "CABLE Output",
            "default_input_is_cable": True,
            "sample_rate": int(cfg.get("audio", {}).get("sample_rate", 16000)),
        }

    autostart_val = bool(cfg.get("app", {}).get("autostart", False)) if autostart is None else bool(autostart)
    engine, hotkey, style = resolve_voice_binding(cfg)

    if font_base_url:
        resolved_font_base = font_base_url.rstrip("/")
    else:
        fonts_dir = _get_assets_root() / "fonts"
        if not fonts_dir.is_dir():
            fonts_dir = get_project_root() / "assets" / "fonts"
        resolved_font_base = fonts_dir.resolve().as_uri().rstrip("/")

    init_payload = {
        "config": cfg,
        "resolvedVoice": {"engine": engine, "hotkey": hotkey, "style": style},
        "runtime": rt,
        "vbcable": vb,
        "autostart": autostart_val,
        "mode": "wizard" if start_wizard else "main",
        "page": page,
        "wizardStep": step,
        "quickPresets": GESTURE_QUICK_PRESETS,
        "vbcableUrl": _VBCABLE_DOWNLOAD_URL,
    }

    html = _HTML_TEMPLATE
    html = html.replace("__INITIAL_THEME__", resolved_theme)
    html = html.replace("__WINDOW_TITLE__", WINDOW_TITLE)
    html = html.replace("__FONT_BASE_URL__", resolved_font_base)
    html = html.replace("__MOUSE_IMG_URI__", _load_mouse_image_data_uri())
    html = html.replace("__INIT_DATA_JSON__", _safe_json_for_script(init_payload))
    return html


# ---------------------------------------------------------------------------
# 小米澎湃 OS（浅色白瓷灰 + 深色模式）+ 正版 MiSans 前端模板
# ---------------------------------------------------------------------------

_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="__INITIAL_THEME__">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__WINDOW_TITLE__</title>
<style>
  @font-face {
    font-family: "MiSans";
    src: url("__FONT_BASE_URL__/MiSans-Regular.ttf") format("truetype");
    font-weight: 400;
    font-style: normal;
    font-display: swap;
  }
  @font-face {
    font-family: "MiSans";
    src: url("__FONT_BASE_URL__/MiSans-Medium.ttf") format("truetype");
    font-weight: 500;
    font-style: normal;
    font-display: swap;
  }
  @font-face {
    font-family: "MiSans";
    src: url("__FONT_BASE_URL__/MiSans-Demibold.ttf") format("truetype");
    font-weight: 600;
    font-style: normal;
    font-display: swap;
  }

  /* =========================================================
     XIAOMI HYPEROS / MIUIX DESIGN TOKENS (LIGHT + OLED DARK)
     ========================================================= */
  :root,
  html[data-theme="light"] {
    --bg-canvas: #F7F7F7;
    --surface: #FFFFFF;
    --surface-subtle: #F0F0F0;
    --surface-hover: #E8E8E8;
    --ink-1: #000000;
    --ink-2: rgba(0, 0, 0, 0.80);
    --ink-3: rgba(0, 0, 0, 0.60);
    --accent: #3482FF;
    --accent-hover: #2573F0;
    --accent-soft: #EAF2FF;
    --accent-on-soft: #3482FF;
    --accent-ring: rgba(52, 130, 255, 0.36);
    --red-hw: #E94634;
    --red-line: rgba(233, 70, 52, 0.78);
    --red-soft: #FDF6F4;
    --green-ok: #16B364;
    --green-soft: #E8F8EF;
    --warn-amber: #F59E0B;
    --warn-soft: rgba(245, 158, 11, 0.12);
    --hairline: #E8E8E8;
    --shadow-card: none;
    --shadow-pill: none;
    --switch-off: #E0E0E0;
    --track-bg: rgba(0, 0, 0, 0.06);
    --seg-bg: #EBEBEB;
    --seg-active: #FFFFFF;
    --brand-mark-bg: #141416;
    --dashed-border: #D9D9D9;
    --center-dot: #D9D9D9;
    --sep-color: rgba(0, 0, 0, 0.22);
    --line-left-stroke: rgba(0, 0, 0, 0.28);
    --line-left-dot-fill: #000000;
    --line-dot-ring: #FFFFFF;
    --toast-bg: #141416;
    --toast-ink: #FFFFFF;
    --folme-ease: cubic-bezier(0.22, 1, 0.36, 1);
    --folme-spring: cubic-bezier(0.34, 1.32, 0.64, 1);
    --r-card: 18px;
    --r-inner: 14px;
    --r-chip: 10px;
  }

  html[data-theme="dark"] {
    --bg-canvas: #000000;
    --surface: #242424;
    --surface-subtle: #292929;
    --surface-hover: #333333;
    --ink-1: #F2F2F2;
    --ink-2: rgba(255, 255, 255, 0.80);
    --ink-3: rgba(255, 255, 255, 0.50);
    --accent: #277AF7;
    --accent-hover: #3D8BFF;
    --accent-soft: #2B3B54;
    --accent-on-soft: #4788FF;
    --accent-ring: rgba(71, 136, 255, 0.44);
    --red-hw: #F12522;
    --red-line: rgba(241, 68, 52, 0.85);
    --red-soft: #2E0603;
    --green-ok: #22C55E;
    --green-soft: #112A1C;
    --warn-amber: #FBBF24;
    --warn-soft: rgba(251, 191, 36, 0.14);
    --hairline: #333333;
    --shadow-card: none;
    --shadow-pill: none;
    --switch-off: #3D3D3D;
    --track-bg: rgba(255, 255, 255, 0.15);
    --seg-bg: #181818;
    --seg-active: #363636;
    --brand-mark-bg: #242424;
    --dashed-border: #404040;
    --center-dot: #4A4A4A;
    --sep-color: rgba(255, 255, 255, 0.25);
    --line-left-stroke: rgba(255, 255, 255, 0.30);
    --line-left-dot-fill: #F2F2F2;
    --line-dot-ring: #242424;
    --toast-bg: #F2F2F2;
    --toast-ink: #000000;
  }

  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }

  html, body {
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: var(--bg-canvas);
    color: var(--ink-1);
    font-family: "MiSans", "Microsoft YaHei UI", sans-serif;
    -webkit-font-smoothing: antialiased;
    font-feature-settings: "tnum" 1;
    user-select: none;
  }

  button, input, textarea {
    font-family: inherit;
    color: inherit;
  }

  button {
    background: none;
    border: none;
    cursor: pointer;
  }

  input, textarea {
    user-select: text;
  }

  .hidden {
    display: none !important;
  }

  /* =========================================================
     APP SHELL & BORDERLESS SIDEBAR
     ========================================================= */
  .app-shell {
    display: flex;
    width: 100%;
    height: 100%;
    background: var(--bg-canvas);
    overflow: hidden;
  }

  .sidebar {
    width: 218px;
    flex: 0 0 218px;
    height: 100%;
    display: flex;
    flex-direction: column;
    padding: 24px 14px 18px 14px;
    background: var(--bg-canvas);
    border-right: 1px solid var(--hairline);
  }

  .brand {
    display: flex;
    align-items: center;
    gap: 11px;
    padding: 4px 10px 24px;
  }

  .brand-mark {
    width: 34px;
    height: 34px;
    border-radius: 10px;
    corner-shape: squircle;
    background: var(--brand-mark-bg);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .brand-name {
    font-size: 18px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--ink-1);
  }

  .nav {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .nav-item {
    display: flex;
    align-items: center;
    gap: 12px;
    width: 100%;
    height: 48px;
    padding: 0 14px;
    border-radius: 14px;
    corner-shape: squircle;
    font-size: 15px;
    font-weight: 500;
    color: var(--ink-2);
    text-align: left;
    transition: background 240ms var(--folme-ease), color 240ms var(--folme-ease), transform 180ms var(--folme-ease);
  }

  .nav-item:hover:not(.active) {
    background: var(--surface-subtle);
    color: var(--ink-1);
  }

  .nav-item:active {
    transform: scale(0.975);
  }

  .nav-item svg {
    width: 20px;
    height: 20px;
    stroke: currentColor;
    stroke-width: 1.9;
    fill: none;
    flex-shrink: 0;
  }

  .nav-item.active {
    background: var(--accent-soft);
    color: var(--accent-on-soft);
    font-weight: 600;
    box-shadow: none;
  }

  .nav-item.active svg {
    stroke: var(--accent-on-soft);
  }

  .sidebar-footer {
    margin-top: auto;
    padding: 12px 14px;
    display: flex;
    align-items: center;
    gap: 9px;
    font-size: 12.5px;
    color: var(--ink-3);
    background: var(--surface);
    border-radius: 16px;
    corner-shape: squircle;
    cursor: pointer;
    transition: background 200ms var(--folme-ease), transform 180ms var(--folme-ease);
  }

  .sidebar-footer:hover {
    background: var(--surface-subtle);
  }

  .sidebar-footer:active {
    transform: scale(0.975);
  }

  .status-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--green-ok);
    flex-shrink: 0;
  }

  .status-dot.offline {
    background: var(--ink-3);
  }

  .status-dot.error {
    background: var(--red-hw);
  }

  .sidebar-footer strong {
    color: var(--ink-2);
    font-weight: 500;
  }

  /* =========================================================
     MAIN AREA & SHARED PRIMITIVES
     ========================================================= */
  .main {
    flex: 1;
    min-width: 0;
    height: 100%;
    padding: 24px 32px 24px 28px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }

  .page-panel {
    display: none;
    flex: 1;
    min-height: 0;
    flex-direction: column;
    gap: 14px;
    overflow: hidden;
  }

  .page-panel.active {
    display: flex;
  }

  .page-title {
    font-size: 30px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: var(--ink-1);
    padding: 0 4px 2px;
    line-height: 1.2;
    flex-shrink: 0;
  }

  .card {
    background: var(--surface);
    border-radius: var(--r-card);
    corner-shape: squircle;
    box-shadow: var(--shadow-card);
    border: none;
  }

  /* Miuix 胶囊开关（Folme 物理弹簧） */
  .mi-switch {
    width: 50px;
    height: 28px;
    border-radius: 999px;
    background: var(--switch-off);
    position: relative;
    flex-shrink: 0;
    transition: background 260ms var(--folme-ease);
  }

  .mi-switch.on {
    background: var(--accent);
  }

  .mi-switch::after {
    content: "";
    position: absolute;
    top: 3px;
    left: 3px;
    width: 22px;
    height: 22px;
    border-radius: 50%;
    background: #FFFFFF;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.16);
    transition: transform 340ms var(--folme-spring), width 180ms var(--folme-ease);
  }

  .mi-switch.on::after {
    transform: translateX(22px);
  }

  .mi-switch:active::after {
    width: 26px;
  }

  .mi-switch.on:active::after {
    transform: translateX(18px);
  }

  /* Miuix 标志性粗轨道胶囊滑块（原生 range 交互叠层） */
  .mi-slider-wrap {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-shrink: 0;
  }

  .mi-slider-box {
    position: relative;
    width: 196px;
    height: 26px;
    display: flex;
    align-items: center;
  }

  .mi-slider-box.compact {
    width: 168px;
  }

  .mi-slider-track {
    width: 100%;
    height: 26px;
    border-radius: 999px;
    background: var(--track-bg);
    position: relative;
    overflow: hidden;
    pointer-events: none;
  }

  .mi-slider-fill {
    height: 100%;
    min-width: 20px;
    border-radius: 999px;
    background: var(--accent);
    position: relative;
    display: flex;
    align-items: center;
    justify-content: flex-end;
    padding-right: 6px;
  }

  .mi-slider-fill::after {
    content: "";
    width: 4px;
    height: 12px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.72);
  }

  .mi-slider-thumb {
    display: none;
  }

  .mi-slider-native {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    opacity: 0;
    cursor: pointer;
    z-index: 3;
    margin: 0;
  }

  .slider-num {
    min-width: 52px;
    text-align: right;
    font-size: 14px;
    font-weight: 600;
    color: var(--ink-1);
    font-variant-numeric: tabular-nums;
  }

  /* 通用扁平按钮 / 澎湃蓝主按钮 */
  .btn-flat {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    height: 36px;
    padding: 0 18px;
    border-radius: 10px;
    background: var(--surface-subtle);
    color: var(--ink-1);
    font-size: 13.5px;
    font-weight: 500;
    white-space: nowrap;
    transition: background 0.14s ease, transform 0.1s ease;
  }

  .btn-flat:hover {
    background: var(--surface-hover);
  }

  .btn-flat:active {
    transform: scale(0.985);
  }

  .btn-soft-blue {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    height: 36px;
    padding: 0 16px;
    border-radius: 12px;
    corner-shape: squircle;
    background: var(--accent-soft);
    color: var(--accent-on-soft);
    font-size: 13.5px;
    font-weight: 600;
    white-space: nowrap;
    transition: background 200ms var(--folme-ease), color 200ms var(--folme-ease), transform 180ms var(--folme-ease);
  }

  .btn-soft-blue:hover {
    filter: brightness(0.96);
  }

  .btn-soft-blue:active {
    transform: scale(0.97);
  }

  .btn-soft-blue.recording {
    background: var(--accent);
    color: #FFFFFF;
  }

  .btn-primary-blue {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    height: 40px;
    padding: 0 22px;
    border-radius: 12px;
    background: var(--accent);
    color: #FFFFFF;
    font-size: 14px;
    font-weight: 600;
    white-space: nowrap;
    transition: background 0.14s ease, transform 0.1s ease;
  }

  .btn-primary-blue:hover {
    background: var(--accent-hover);
  }

  .btn-primary-blue:active {
    transform: scale(0.985);
  }

  /* 澎湃三态分段器 */
  .mi-seg {
    display: inline-flex;
    background: var(--seg-bg);
    padding: 3px;
    border-radius: 10px;
    gap: 2px;
  }

  .mi-seg-btn {
    padding: 6px 14px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 500;
    color: var(--ink-2);
    transition: background 0.14s ease, color 0.14s ease, box-shadow 0.14s ease;
  }

  .mi-seg-btn:hover:not(.active) {
    color: var(--ink-1);
  }

  .mi-seg-btn.active {
    background: var(--seg-active);
    color: var(--ink-1);
    font-weight: 600;
    box-shadow: 0 1px 4px rgba(15, 23, 42, 0.08);
  }

  /* 极简步进器 */
  .mi-stepper {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 3px;
    border-radius: 10px;
    background: var(--surface-subtle);
  }

  .mi-step-btn {
    width: 28px;
    height: 28px;
    border-radius: 7px;
    background: var(--surface);
    color: var(--ink-1);
    font-size: 15px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    transition: background 0.12s ease;
  }

  .mi-step-btn:hover {
    background: var(--surface-hover);
  }

  .mi-step-val {
    min-width: 48px;
    text-align: center;
    font-size: 13.5px;
    font-weight: 600;
    color: var(--ink-1);
    font-variant-numeric: tabular-nums;
  }

  /* =========================================================
     PAGE 1: KEYS (按键)
     ========================================================= */
  .hero-stage {
    position: relative;
    height: 268px;
    flex-shrink: 0;
    padding: 0 36px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    overflow: hidden;
  }

  .hero-mouse-wrap {
    position: absolute;
    left: 50%;
    top: 50%;
    transform: translate(-50%, -50%);
    width: 120px;
    height: 220px;
    display: flex;
    align-items: center;
    justify-content: center;
    pointer-events: none;
    z-index: 2;
  }

  .hero-mouse-wrap img {
    height: 214px;
    width: auto;
    object-fit: contain;
    filter: drop-shadow(-6px 14px 20px rgba(15, 23, 42, 0.16));
  }

  .hero-lines {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    z-index: 3;
    pointer-events: none;
  }

  .callout {
    position: relative;
    z-index: 2;
    width: 268px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .callout-right {
    align-items: flex-start;
    padding-left: 28px;
  }

  .callout-kicker {
    font-size: 12px;
    font-weight: 400;
    color: var(--ink-3);
  }

  .callout-headline-row {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }

  .callout-headline {
    font-size: 22px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: var(--ink-1);
    line-height: 1.2;
  }

  .key-flat {
    display: inline-flex;
    align-items: center;
    height: 28px;
    padding: 0 11px;
    border-radius: 8px;
    background: var(--surface-subtle);
    font-size: 13px;
    font-weight: 500;
    color: var(--ink-1);
    white-space: nowrap;
  }

  .text-action {
    font-size: 13px;
    font-weight: 500;
    color: var(--accent);
    padding: 4px 8px;
    border-radius: 7px;
    transition: background 0.14s ease, color 0.14s ease;
  }

  .text-action:hover {
    background: var(--accent-soft);
  }

  .text-action.recording {
    background: var(--accent);
    color: #FFFFFF;
  }

  .callout-desc {
    font-size: 12.5px;
    line-height: 1.5;
    color: var(--ink-3);
  }

  .bound-pill {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    margin-top: 2px;
    height: 30px;
    padding: 0 12px;
    border-radius: 9px;
    background: var(--surface-subtle);
    font-size: 12.5px;
    font-weight: 500;
    color: var(--ink-2);
  }

  .bound-pill .sep {
    color: var(--sep-color);
  }

  /* 下半区：四向手势卡 */
  .gesture-card {
    flex: 1;
    min-height: 0;
    padding: 20px 24px 22px;
    display: flex;
    flex-direction: column;
    gap: 16px;
    overflow: hidden;
  }

  .gesture-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-shrink: 0;
  }

  .gesture-head-left {
    display: flex;
    align-items: baseline;
    gap: 12px;
    min-width: 0;
  }

  .section-title {
    font-size: 16px;
    font-weight: 600;
    color: var(--ink-1);
    white-space: nowrap;
  }

  .section-sub {
    font-size: 12.5px;
    color: var(--ink-3);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .gesture-body {
    flex: 1;
    min-height: 0;
    display: grid;
    grid-template-columns: 304px 1fr;
    gap: 24px;
    align-items: stretch;
    transition: opacity 0.18s ease;
  }

  .gesture-body.disabled {
    opacity: 0.45;
  }

  /* 3x3 稳健网格微盘 */
  .pad-stage {
    background: var(--bg-canvas);
    border-radius: 16px;
    padding: 16px 14px;
    display: grid;
    grid-template-columns: 1fr 48px 1fr;
    grid-template-rows: 1fr 1fr 1fr;
    gap: 10px 8px;
    place-items: center;
  }

  .pad-btn {
    width: 100%;
    height: 58px;
    border-radius: 13px;
    background: var(--surface);
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 3px;
    box-shadow: 0 1px 4px rgba(15, 23, 42, 0.03);
    transition: box-shadow 0.15s ease, transform 0.12s ease;
  }

  .pad-btn:hover:not(.active) {
    box-shadow: 0 0 0 1.2px var(--accent-ring);
  }

  .pad-btn.top { grid-column: 1 / -1; width: 124px; }
  .pad-btn.bottom { grid-column: 1 / -1; width: 124px; }

  .pad-btn .p-label {
    font-size: 14px;
    font-weight: 600;
    color: var(--ink-1);
    line-height: 1.2;
  }

  .pad-btn .p-key {
    font-size: 11.5px;
    font-weight: 400;
    color: var(--ink-3);
    line-height: 1.1;
  }

  .pad-btn.active {
    background: var(--accent-soft);
    box-shadow: 0 0 0 1.6px var(--accent);
  }

  .pad-btn.active .p-label {
    color: var(--accent-on-soft);
  }

  .pad-btn.active .p-key {
    color: var(--ink-2);
  }

  .pad-center {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: var(--center-dot);
  }

  /* 右侧编辑面板 */
  .editor-col {
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    padding: 4px 0;
    min-width: 0;
  }

  .edit-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding-bottom: 16px;
    border-bottom: 1px solid var(--hairline);
  }

  .edit-dir-info {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }

  .edit-dir-label {
    font-size: 12px;
    color: var(--ink-3);
  }

  .edit-dir-input {
    width: 156px;
    font-size: 17px;
    font-weight: 600;
    color: var(--ink-1);
    background: transparent;
    border: 1.5px solid transparent;
    border-radius: 8px;
    padding: 2px 6px;
    margin-left: -6px;
    outline: none;
    transition: background 0.14s ease, border-color 0.14s ease;
  }

  .edit-dir-input:hover {
    background: var(--surface-subtle);
  }

  .edit-dir-input:focus {
    background: var(--surface-subtle);
    border-color: var(--accent-ring);
  }

  .edit-controls {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-shrink: 0;
  }

  .hotkey-slot {
    height: 36px;
    padding: 0 16px;
    border-radius: 10px;
    background: var(--surface-subtle);
    display: inline-flex;
    align-items: center;
    font-size: 13.5px;
    font-weight: 600;
    color: var(--ink-1);
    letter-spacing: 0.01em;
    white-space: nowrap;
  }

  .hotkey-slot.recording {
    box-shadow: 0 0 0 1.5px var(--accent);
    color: var(--accent);
  }

  .presets-block {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .presets-title {
    font-size: 12.5px;
    font-weight: 500;
    color: var(--ink-3);
  }

  .presets-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 10px;
  }

  .preset-tile {
    height: 54px;
    border-radius: 12px;
    background: var(--bg-canvas);
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 2px;
    transition: background 0.14s ease, border-color 0.14s ease;
  }

  .preset-tile:hover:not(.active) {
    background: var(--surface-hover);
  }

  .preset-tile .t-name {
    font-size: 13.5px;
    font-weight: 500;
    color: var(--ink-1);
  }

  .preset-tile .t-key {
    font-size: 11px;
    color: var(--ink-3);
  }

  .preset-tile.active {
    background: var(--accent-soft);
  }

  .preset-tile.active .t-name {
    color: var(--accent-on-soft);
    font-weight: 600;
  }

  .preset-tile.active .t-key {
    color: var(--ink-2);
  }

  .preset-tile.custom {
    background: transparent;
    border: 1.25px dashed var(--dashed-border);
  }

  .preset-tile.custom:hover {
    border-color: var(--accent);
    background: var(--accent-soft);
  }

  .preset-tile.custom .t-name {
    color: var(--ink-2);
  }

  /* =========================================================
     PAGE 2: CONNECTION (连接)
     ========================================================= */
  .device-banner {
    height: 152px;
    flex-shrink: 0;
    padding: 0 32px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }

  .device-left {
    display: flex;
    align-items: center;
    gap: 24px;
  }

  .mouse-thumb {
    width: 64px;
    height: 112px;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .mouse-thumb img {
    height: 106px;
    width: auto;
    filter: drop-shadow(-3px 8px 12px rgba(15, 23, 42, 0.16));
  }

  .device-meta {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .device-title {
    font-size: 20px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--ink-1);
  }

  .device-sub {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 13px;
    color: var(--ink-2);
  }

  .device-sub .muted {
    color: var(--ink-3);
  }

  .device-right {
    display: flex;
    align-items: center;
    gap: 28px;
  }

  .battery-block {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 6px;
  }

  .battery-val {
    font-size: 30px;
    font-weight: 600;
    line-height: 1;
    color: var(--ink-1);
    letter-spacing: -0.02em;
    font-variant-numeric: tabular-nums;
  }

  .battery-bar {
    width: 84px;
    height: 5px;
    border-radius: 999px;
    background: var(--track-bg);
    overflow: hidden;
  }

  .battery-bar-fill {
    width: 90%;
    height: 100%;
    border-radius: 999px;
    background: var(--green-ok);
    transition: width 0.25s ease, background 0.25s ease;
  }

  /* 澎湃 OS 列表分组卡 */
  .group-label {
    font-size: 13px;
    font-weight: 500;
    color: var(--ink-3);
    padding: 4px 8px 0;
    flex-shrink: 0;
  }

  .list-card {
    padding: 4px 28px;
    display: flex;
    flex-direction: column;
  }

  .list-row {
    min-height: 92px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 24px;
    border-bottom: 1px solid var(--hairline);
  }

  .list-row:last-child {
    border-bottom: none;
  }

  .list-row.compact {
    min-height: 74px;
  }

  .row-text {
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
  }

  .row-title {
    font-size: 15px;
    font-weight: 600;
    color: var(--ink-1);
  }

  .row-desc {
    font-size: 12.5px;
    color: var(--ink-3);
    line-height: 1.45;
  }

  .row-ctrl {
    display: flex;
    align-items: center;
    gap: 14px;
    flex-shrink: 0;
  }

  .ok-text {
    font-size: 13px;
    font-weight: 500;
    color: var(--green-ok);
  }

  .ok-text.warn {
    color: var(--red-hw);
  }

  .hotkey-readonly {
    height: 34px;
    padding: 0 14px;
    border-radius: 10px;
    background: var(--surface-subtle);
    display: inline-flex;
    align-items: center;
    font-size: 13px;
    font-weight: 600;
    color: var(--ink-1);
    white-space: nowrap;
  }

  /* =========================================================
     PAGE 3: SETTINGS (设置 · 平滑可滚动分组列表)
     ========================================================= */
  .settings-scroll {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding-right: 4px;
    padding-bottom: 8px;
  }

  .settings-scroll::-webkit-scrollbar {
    width: 6px;
  }

  .settings-scroll::-webkit-scrollbar-thumb {
    background: var(--hairline);
    border-radius: 99px;
  }

  .settings-action-bar {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    padding: 16px 0 18px;
  }

  /* 紧凑视口自适应（1080×700 下第 1、2 页零纵向溢出） */
  @media (max-height: 730px) {
    .main {
      padding: 18px 24px 18px 10px;
    }
    .page-panel {
      gap: 12px;
    }
    .hero-stage {
      height: 232px;
      padding: 0 28px;
    }
    .hero-mouse-wrap {
      height: 196px;
    }
    .hero-mouse-wrap img {
      height: 190px;
    }
    .gesture-card {
      padding: 16px 20px 18px;
      gap: 12px;
    }
    .pad-stage {
      padding: 12px;
      gap: 8px;
    }
    .pad-btn {
      height: 52px;
    }
    .edit-row {
      padding-bottom: 12px;
    }
    .preset-tile {
      height: 48px;
    }
    .device-banner {
      height: 132px;
      padding: 0 28px;
    }
    .mouse-thumb {
      height: 96px;
    }
    .mouse-thumb img {
      height: 92px;
    }
    .list-row {
      min-height: 78px;
    }
  }

  /* =========================================================
     6-STEP ONBOARDING WIZARD (HYPEROS + MISANS)
     ========================================================= */
  .onboard-shell {
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    background: var(--bg-canvas);
    overflow: hidden;
  }

  .phase-topbar {
    position: relative;
    height: 56px;
    flex-shrink: 0;
    padding: 0 28px;
    background: var(--surface);
    border-bottom: 1px solid var(--hairline);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }

  .topbar-brand {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .topbar-brand-icon {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    background: var(--brand-mark-bg);
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .topbar-brand-name {
    font-size: 16px;
    font-weight: 600;
    color: var(--ink-1);
  }

  .phase-words {
    display: flex;
    align-items: center;
    gap: 12px;
    font-size: 13.5px;
    font-weight: 500;
    color: var(--ink-3);
  }

  .phase-word.done {
    color: var(--ink-2);
  }

  .phase-word.current {
    color: var(--accent);
    font-weight: 600;
  }

  .phase-dot {
    color: var(--sep-color);
  }

  .topbar-exit {
    font-size: 13px;
    font-weight: 500;
    color: var(--ink-2);
    padding: 6px 12px;
    border-radius: 9px;
    transition: background 0.14s ease, color 0.14s ease;
  }

  .topbar-exit:hover {
    background: var(--surface-subtle);
    color: var(--ink-1);
  }

  .phase-progress-track {
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    height: 2.5px;
    background: var(--track-bg);
  }

  .phase-progress-fill {
    height: 100%;
    background: var(--accent);
    transition: width 0.28s ease;
  }

  .onboard-body {
    flex: 1;
    min-height: 0;
    display: flex;
    overflow: hidden;
  }

  .col-main {
    flex: 0 0 60%;
    min-width: 0;
    height: 100%;
    padding: 28px 36px 24px 40px;
    display: flex;
    flex-direction: column;
    overflow-y: auto;
  }

  .back-link {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    align-self: flex-start;
    margin-bottom: 12px;
    font-size: 13px;
    font-weight: 500;
    color: var(--ink-2);
    padding: 4px 8px 4px 2px;
    border-radius: 8px;
  }

  .back-link:hover {
    color: var(--ink-1);
    background: var(--surface-subtle);
  }

  .step-h1 {
    font-size: 24px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: var(--ink-1);
    line-height: 1.25;
  }

  .step-lead {
    margin-top: 8px;
    font-size: 13.5px;
    line-height: 1.55;
    color: var(--ink-2);
  }

  .wiz-step-pane {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
  }

  .wiz-card {
    margin-top: 18px;
    padding: 18px 20px;
    border-radius: 18px;
    background: var(--surface);
    box-shadow: var(--shadow-card);
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .wiz-feature-list {
    margin-top: 20px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .wiz-feature {
    padding: 15px 18px;
    border-radius: 16px;
    background: var(--surface);
    box-shadow: var(--shadow-card);
    display: flex;
    align-items: center;
    gap: 14px;
  }

  .wf-dot {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: var(--accent);
    flex-shrink: 0;
  }

  .wf-dot.red { background: var(--red-hw); }
  .wf-dot.ink { background: var(--ink-2); }

  .wf-title {
    font-size: 14.5px;
    font-weight: 600;
    color: var(--ink-1);
  }

  .wf-desc {
    margin-top: 3px;
    font-size: 12.5px;
    color: var(--ink-3);
    line-height: 1.45;
  }

  .prep-title {
    font-size: 14px;
    font-weight: 600;
    color: var(--ink-1);
  }

  .prep-list {
    display: flex;
    flex-direction: column;
    gap: 9px;
  }

  .prep-item {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    font-size: 13px;
    color: var(--ink-2);
    line-height: 1.5;
  }

  .prep-item strong {
    color: var(--ink-1);
    font-weight: 600;
  }

  .prep-num {
    width: 20px;
    height: 20px;
    border-radius: 50%;
    background: var(--accent-soft);
    color: var(--accent);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 11px;
    font-weight: 600;
    flex-shrink: 0;
    margin-top: 1px;
  }

  .wiz-row-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .wiz-badge-ok {
    padding: 3px 10px;
    border-radius: 999px;
    background: var(--green-soft);
    color: var(--green-ok);
    font-size: 12px;
    font-weight: 600;
    white-space: nowrap;
  }

  .wiz-badge-neutral {
    padding: 3px 10px;
    border-radius: 999px;
    background: var(--surface-subtle);
    color: var(--ink-2);
    font-size: 12px;
    font-weight: 500;
    white-space: nowrap;
  }

  .wiz-key-bar {
    padding: 10px 14px;
    border-radius: 12px;
    background: var(--bg-canvas);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .wiz-key-bar.recording {
    box-shadow: 0 0 0 1.5px var(--accent);
  }

  .wiz-key-left {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  .wiz-key-caption {
    font-size: 12.5px;
    color: var(--ink-3);
  }

  /* Step 5: 试说输入框 */
  .test-input-box {
    margin-top: 14px;
    padding: 16px 18px;
    border-radius: 18px;
    background: var(--surface);
    box-shadow: var(--shadow-card);
    border: 1.5px solid transparent;
    display: flex;
    flex-direction: column;
    gap: 10px;
    transition: border-color 0.16s ease, box-shadow 0.16s ease;
  }

  .test-input-box:focus-within {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px var(--accent-soft);
  }

  .test-input-box.passed {
    border-color: var(--green-ok);
    box-shadow: 0 0 0 3px var(--green-soft);
  }

  .test-input-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }

  .test-input-label {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-size: 12.5px;
    font-weight: 500;
    color: var(--ink-3);
  }

  .dictation-textarea {
    width: 100%;
    min-height: 56px;
    resize: none;
    border: none;
    outline: none;
    background: transparent;
    font-size: 17px;
    font-weight: 600;
    color: var(--ink-1);
    line-height: 1.5;
  }

  .dictation-textarea::placeholder {
    color: var(--ink-3);
    font-weight: 400;
    font-size: 14px;
  }

  .pass-strip {
    margin-top: 10px;
    padding: 11px 16px;
    border-radius: 14px;
    background: var(--green-soft);
    color: var(--green-ok);
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 13px;
    font-weight: 600;
  }

  .col-footer {
    margin-top: auto;
    padding-top: 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .footer-left-links {
    display: inline-flex;
    align-items: center;
    gap: 16px;
  }

  .quiet-link {
    font-size: 12.5px;
    font-weight: 500;
    color: var(--ink-3);
    transition: color 0.14s ease;
  }

  .quiet-link:hover {
    color: var(--ink-1);
  }

  /* 右栏 40% */
  .col-side {
    flex: 0 0 40%;
    min-width: 0;
    height: 100%;
    padding: 28px 32px 24px 24px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }

  .side-visual {
    flex: 1;
    min-height: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    position: relative;
  }

  .side-mouse-wrap {
    position: relative;
    width: 124px;
    height: 224px;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .side-mouse-img {
    height: 214px;
    width: auto;
    object-fit: contain;
    filter: drop-shadow(-6px 14px 20px rgba(15, 23, 42, 0.18));
  }

  .mouse-key-pulse {
    position: absolute;
    left: 69%;
    top: 43.5%;
    transform: translate(-50%, -50%);
    width: 30px;
    height: 30px;
    border-radius: 50%;
    background: radial-gradient(circle, rgba(223, 59, 71, 0.30) 0%, rgba(223, 59, 71, 0.08) 65%, transparent 100%);
    border: 1.5px solid rgba(255, 255, 255, 0.85);
    box-shadow: 0 0 14px rgba(223, 59, 71, 0.45);
    pointer-events: none;
  }

  .check-card {
    padding: 20px 22px;
    border-radius: 20px;
    background: var(--surface);
    box-shadow: var(--shadow-card);
    display: flex;
    flex-direction: column;
    gap: 14px;
  }

  .check-card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-bottom: 10px;
    border-bottom: 1px solid var(--hairline);
  }

  .check-card-title {
    font-size: 14px;
    font-weight: 600;
    color: var(--ink-1);
  }

  .check-card-summary {
    font-size: 12px;
    font-weight: 600;
    color: var(--green-ok);
  }

  .check-card-summary.pending {
    color: var(--ink-3);
  }

  .check-list {
    display: flex;
    flex-direction: column;
    gap: 11px;
  }

  .check-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }

  .check-left {
    display: flex;
    align-items: center;
    gap: 9px;
    min-width: 0;
  }

  .gate-icon {
    width: 20px;
    height: 20px;
    border-radius: 50%;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    font-size: 11px;
    font-weight: 600;
  }

  .gate-icon.pass { background: var(--green-soft); color: var(--green-ok); }
  .gate-icon.active { background: var(--accent-soft); color: var(--accent); }
  .gate-icon.pending { background: var(--surface-subtle); color: var(--ink-3); }
  .gate-icon.warn { background: var(--red-soft); color: var(--red-hw); }

  .check-label {
    font-size: 13px;
    font-weight: 500;
    color: var(--ink-1);
  }

  .check-val {
    font-size: 12px;
    color: var(--ink-3);
    white-space: nowrap;
  }

  /* Toast */
  .toast-pill {
    position: fixed;
    bottom: 22px;
    left: 50%;
    transform: translateX(-50%) translateY(14px);
    padding: 9px 18px;
    border-radius: 999px;
    background: var(--toast-bg);
    color: var(--toast-ink);
    box-shadow: 0 8px 24px rgba(15, 23, 42, 0.18);
    font-size: 13px;
    font-weight: 500;
    opacity: 0;
    pointer-events: none;
    z-index: 99;
    transition: opacity 0.18s ease, transform 0.18s ease;
  }

  .toast-pill.show {
    opacity: 1;
    transform: translateX(-50%) translateY(0);
  }
</style>
</head>
<body>
  <!-- =========================================================
       MAIN 3-PAGE SHELL (HYPEROS)
       ========================================================= -->
  <div id="mainAppView" class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-mark">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none">
            <rect x="6.5" y="2.8" width="11" height="18.4" rx="5.5" stroke="#FFFFFF" stroke-width="1.9" />
            <rect x="10.4" y="8.8" width="3.2" height="5.2" rx="1.6" fill="#FF6900" />
          </svg>
        </div>
        <span class="brand-name">声鼠</span>
      </div>

      <nav class="nav" aria-label="主导航">
        <button type="button" class="nav-item active" data-nav="keys">
          <svg viewBox="0 0 24 24"><rect x="7" y="3" width="10" height="18" rx="5"/><line x1="12" y1="7" x2="12" y2="11"/></svg>
          <span>按键</span>
        </button>
        <button type="button" class="nav-item" data-nav="conn">
          <svg viewBox="0 0 24 24"><path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><circle cx="12" cy="20" r="1" fill="currentColor" stroke="none"/></svg>
          <span>连接</span>
        </button>
        <button type="button" class="nav-item" data-nav="settings">
          <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09c-.66 0-1.25.4-1.51 1z"/></svg>
          <span>设置</span>
        </button>
      </nav>

      <div id="sidebarFooter" class="sidebar-footer" title="查看连接与音频通路">
        <span id="sbStatusDot" class="status-dot"></span>
        <span><strong id="sbDeviceShort">小爱鼠标</strong> · <span id="sbBattShort">90%</span></span>
      </div>
    </aside>

    <main class="main">
      <!-- ==================== PAGE 1: 按键 ==================== -->
      <section id="page-keys" class="page-panel active">
        <h1 class="page-title">按键</h1>

        <section class="card hero-stage" id="heroStage">
          <svg class="hero-lines" id="heroLeaderSvg">
            <line id="leadLeftLine" stroke="var(--line-left-stroke)" stroke-width="2.0" stroke-linecap="round" />
            <circle id="leadLeftOuter" r="3.6" fill="var(--line-dot-ring)" stroke="var(--line-left-stroke)" stroke-width="2.0" />
            <circle id="leadLeftPin" r="4.5" fill="var(--line-dot-ring)" stroke="var(--line-left-dot-fill)" stroke-width="2.0" />
            <line id="leadRightLine" stroke="var(--red-line)" stroke-width="2.0" stroke-linecap="round" />
            <circle id="leadRightPin" r="4.5" fill="var(--line-dot-ring)" stroke="var(--red-hw)" stroke-width="2.0" />
            <circle id="leadRightOuter" r="3.6" fill="var(--line-dot-ring)" stroke="var(--red-line)" stroke-width="2.0" />
          </svg>

          <div class="callout" id="heroCalloutLeft">
            <div class="callout-kicker">侧边翻译键 · 短按</div>
            <div class="callout-headline-row">
              <span id="tcLabel" class="callout-headline">回车</span>
              <span id="tcKeyFlat" class="key-flat">Enter</span>
              <button type="button" id="btnRecordTranslate" class="text-action">修改</button>
            </div>
            <div class="callout-desc">短按直接发送消息或确认输入，单手语音后顺手提交</div>
          </div>

          <div class="hero-mouse-wrap">
            <img id="heroMouseImg" src="__MOUSE_IMG_URI__" alt="小米小爱鼠标" />
          </div>

          <div class="callout callout-right" id="heroCalloutRight">
            <div class="callout-kicker">顶部红色语音键 · 单击启停</div>
            <div class="callout-headline-row">
              <span class="callout-headline">微信语音输入</span>
            </div>
            <div class="bound-pill" title="语音快捷键已在向导中锁定，如需修改请前往设置重新运行向导">
              <span id="voiceLockedHotkey">左 Ctrl + 左 Win</span>
              <span class="sep">·</span>
              <span>已绑定</span>
            </div>
          </div>
        </section>

        <section class="card gesture-card">
          <div class="gesture-head">
            <div class="gesture-head-left">
              <span class="section-title">长按侧键 · 四向手势</span>
              <span id="gestureSubHint" class="section-sub">长按翻译键向四方滑动，停顿 0.4 秒确认，中途随时可改向或回中取消</span>
            </div>
            <button type="button" id="toggleGestureEnabled" class="mi-switch on" aria-label="启用四向手势"></button>
          </div>

          <div id="gestureStudioBody" class="gesture-body">
            <div class="pad-stage">
              <button type="button" class="pad-btn top" data-dir="up">
                <span class="p-label" id="dialLabel-up">撤销</span>
                <span class="p-key" id="dialKeys-up">Ctrl + Z</span>
              </button>
              <button type="button" class="pad-btn active" data-dir="left">
                <span class="p-label" id="dialLabel-left">复制</span>
                <span class="p-key" id="dialKeys-left">Ctrl + C</span>
              </button>
              <div class="pad-center"></div>
              <button type="button" class="pad-btn" data-dir="right">
                <span class="p-label" id="dialLabel-right">粘贴</span>
                <span class="p-key" id="dialKeys-right">Ctrl + V</span>
              </button>
              <button type="button" class="pad-btn bottom" data-dir="down">
                <span class="p-label" id="dialLabel-down">换行</span>
                <span class="p-key" id="dialKeys-down">Shift + Enter</span>
              </button>
            </div>

            <div class="editor-col">
              <div class="edit-row">
                <div class="edit-dir-info">
                  <span id="editingDirLabel" class="edit-dir-label">当前方向 · 向左滑动</span>
                  <input id="gestureLabelInput" class="edit-dir-input" type="text" maxlength="10" value="复制" aria-label="动作名称" />
                </div>
                <div class="edit-controls">
                  <span id="gestureHotkeySlot" class="hotkey-slot">Ctrl + C</span>
                  <button type="button" id="btnRecordGesture" class="btn-soft-blue">键盘录制</button>
                </div>
              </div>

              <div class="presets-block">
                <span class="presets-title">常用快捷键</span>
                <div id="gesturePresetsGrid" class="presets-grid"></div>
              </div>
            </div>
          </div>
        </section>
      </section>

      <!-- ==================== PAGE 2: 连接 ==================== -->
      <section id="page-conn" class="page-panel">
        <h1 class="page-title">连接</h1>

        <section class="card device-banner">
          <div class="device-left">
            <div class="mouse-thumb">
              <img src="__MOUSE_IMG_URI__" alt="小米小爱鼠标" />
            </div>
            <div class="device-meta">
              <div id="cardDeviceName" class="device-title">小米小爱鼠标</div>
              <div class="device-sub">
                <span id="cardBleDot" class="status-dot"></span>
                <span id="cardBleStateText">已连接</span>
                <span class="muted">·</span>
                <span class="muted">BLE 5.0</span>
                <span class="muted">·</span>
                <span id="cardMacTail" class="muted">尾号 40:3C</span>
              </div>
            </div>
          </div>

          <div class="device-right">
            <div class="battery-block">
              <div id="cardBattVal" class="battery-val">90%</div>
              <div class="battery-bar"><div id="cardBattFill" class="battery-bar-fill"></div></div>
            </div>
            <button type="button" id="btnReconnectMouse" class="btn-flat">重新连接</button>
          </div>
        </section>

        <div class="group-label">音频与语音输入</div>

        <section class="card list-card">
          <div class="list-row">
            <div class="row-text">
              <div class="row-title">虚拟音频通路</div>
              <div id="cardCableDesc" class="row-desc">VB-Audio Virtual Cable · 当前自动路由 CABLE In 16ch → CABLE Output</div>
            </div>
            <div class="row-ctrl">
              <span id="cardCableStatusText" class="ok-text">通路畅通</span>
              <button type="button" id="btnTestAudioCable" class="btn-flat">测试通路</button>
            </div>
          </div>

          <div class="list-row">
            <div class="row-text">
              <div class="row-title">微信输入法快捷键</div>
              <div class="row-desc">已在首次设置向导中确认锁定，如需修改请前往设置重新运行向导</div>
            </div>
            <div class="row-ctrl">
              <span id="connLockedHotkey" class="hotkey-readonly">左 Ctrl + 左 Win</span>
            </div>
          </div>

          <div class="list-row">
            <div class="row-text">
              <div class="row-title">麦克风输入增益</div>
              <div class="row-desc">放大鼠标远场拾音音量，建议保持在 1.2× – 2.0× 之间</div>
            </div>
            <div class="row-ctrl">
              <div class="mi-slider-wrap">
                <div class="mi-slider-box">
                  <div class="mi-slider-track">
                    <div id="gainSliderFill" class="mi-slider-fill" style="width: 22.2%;"></div>
                  </div>
                  <div id="gainSliderThumb" class="mi-slider-thumb" style="left: 22.2%;"></div>
                  <input id="gainSliderInput" class="mi-slider-native" type="range" min="0.5" max="5.0" step="0.1" value="1.5" aria-label="麦克风输入增益" />
                </div>
                <span id="gainValBadge" class="slider-num">1.5×</span>
              </div>
            </div>
          </div>

          <div class="list-row">
            <div class="row-text">
              <div class="row-title">人声降噪与自动增益</div>
              <div class="row-desc">80Hz 高通滤除桌面低频震动，实时均衡说话响度提升识别率</div>
            </div>
            <div class="row-ctrl">
              <button type="button" id="toggleFrontendEnhance" class="mi-switch on" aria-label="人声降噪与自动增益"></button>
            </div>
          </div>
        </section>
      </section>

      <!-- ==================== PAGE 3: 设置 ==================== -->
      <section id="page-settings" class="page-panel">
        <h1 class="page-title">设置</h1>

        <div class="settings-scroll">
          <div class="group-label">外观与启动</div>
          <section class="card list-card">
            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">外观主题</div>
                <div class="row-desc">跟随系统深浅色或手动固定</div>
              </div>
              <div class="row-ctrl">
                <div class="mi-seg" role="radiogroup" aria-label="外观主题">
                  <button type="button" class="mi-seg-btn" data-theme-choice="system">跟随系统</button>
                  <button type="button" class="mi-seg-btn" data-theme-choice="light">浅色</button>
                  <button type="button" class="mi-seg-btn" data-theme-choice="dark">深色</button>
                </div>
              </div>
            </div>

            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">开机自动启动</div>
                <div class="row-desc">登录 Windows 后静默驻留系统托盘</div>
              </div>
              <div class="row-ctrl">
                <button type="button" id="toggleAutostart" class="mi-switch" aria-label="开机自动启动"></button>
              </div>
            </div>

            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">操作提示音</div>
                <div class="row-desc">语音启停与手势命中时播放轻柔微音</div>
              </div>
              <div class="row-ctrl">
                <button type="button" id="toggleBeep" class="mi-switch on" aria-label="操作提示音"></button>
              </div>
            </div>
          </section>

          <div class="group-label">手势手感</div>
          <section class="card list-card">
            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">滑动触发死区</div>
                <div class="row-desc">防止轻微抖动误触发手势，推荐 50 px</div>
              </div>
              <div class="row-ctrl">
                <div class="mi-slider-wrap">
                  <div class="mi-slider-box compact">
                    <div class="mi-slider-track">
                      <div id="deadzoneSliderFill" class="mi-slider-fill" style="width: 30%;"></div>
                    </div>
                    <div id="deadzoneSliderThumb" class="mi-slider-thumb" style="left: 30%;"></div>
                    <input id="deadzoneSliderInput" class="mi-slider-native" type="range" min="20" max="120" step="5" value="50" aria-label="滑动触发死区" />
                  </div>
                  <span id="deadzoneValBadge" class="slider-num">50 px</span>
                </div>
              </div>
            </div>

            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">方向驻留确认时长</div>
                <div class="row-desc">稳住即确认，滑向别处可随时改向或回中取消</div>
              </div>
              <div class="row-ctrl">
                <div class="mi-slider-wrap">
                  <div class="mi-slider-box compact">
                    <div class="mi-slider-track">
                      <div id="confirmDwellSliderFill" class="mi-slider-fill" style="width: 31.4%;"></div>
                    </div>
                    <div id="confirmDwellSliderThumb" class="mi-slider-thumb" style="left: 31.4%;"></div>
                    <input id="confirmDwellSliderInput" class="mi-slider-native" type="range" min="200" max="900" step="20" value="420" aria-label="方向驻留确认时长" />
                  </div>
                  <span id="confirmDwellValBadge" class="slider-num">420 ms</span>
                </div>
              </div>
            </div>

            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">超时自动取消</div>
                <div class="row-desc">长按后未滑动超过时长自动放弃</div>
              </div>
              <div class="row-ctrl">
                <div class="mi-stepper">
                  <button type="button" id="btnTimeoutMinus" class="mi-step-btn" aria-label="减少超时时长">−</button>
                  <span id="timeoutValText" class="mi-step-val">4.0 s</span>
                  <button type="button" id="btnTimeoutPlus" class="mi-step-btn" aria-label="增加超时时长">+</button>
                </div>
              </div>
            </div>

            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">单击鼠标取消手势</div>
                <div class="row-desc">手势待机时点击左键或右键立即中止</div>
              </div>
              <div class="row-ctrl">
                <button type="button" id="toggleCancelOnClick" class="mi-switch on" aria-label="单击鼠标取消手势"></button>
              </div>
            </div>
          </section>

          <div class="group-label">向导与配置备份</div>
          <section class="card list-card">
            <div class="list-row compact">
              <div class="row-text">
                <div class="row-title">首次设置向导与方案迁移</div>
                <div class="row-desc">修改微信输入法语音快捷键或换机时可重跑向导，或导入导出当前配置</div>
              </div>
              <div class="row-ctrl">
                <button type="button" id="btnRerunWizard" class="btn-primary-blue" style="height:36px; padding:0 18px; font-size:13.5px;">重新运行设置向导</button>
              </div>
            </div>
            <div class="settings-action-bar">
              <button type="button" id="btnExportConfig" class="btn-flat">导出按键配置</button>
              <button type="button" id="btnImportConfig" class="btn-flat">导入按键配置</button>
            </div>
          </section>

          <div class="group-label">诊断与关于</div>
          <section class="card list-card">
            <div class="list-row compact">
              <div class="row-text">
                <div id="aboutVersion" class="row-title">声鼠 VoxMouse v1.0.0</div>
                <div class="row-desc">日志已自动脱敏，仅记录硬件连接与按键状态</div>
              </div>
              <div class="row-ctrl">
                <button type="button" id="btnCopyDiag" class="btn-flat">复制脱敏诊断日志</button>
                <button type="button" id="btnOpenLogDir" class="btn-flat">打开日志目录</button>
              </div>
            </div>
          </section>
        </div>
      </section>
    </main>
  </div>

  <!-- =========================================================
       6-STEP 60/40 ONBOARDING WIZARD (HYPEROS + MISANS)
       ========================================================= -->
  <div id="wizardView" class="onboard-shell hidden">
    <header class="phase-topbar">
      <div class="topbar-brand">
        <div class="topbar-brand-icon">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none">
            <rect x="6.5" y="2.8" width="11" height="18.4" rx="5.5" stroke="#FFFFFF" stroke-width="2" />
            <rect x="10.4" y="8.8" width="3.2" height="5.2" rx="1.6" fill="#FF6900" />
          </svg>
        </div>
        <span class="topbar-brand-name">声鼠</span>
      </div>

      <nav class="phase-words" aria-label="设置阶段">
        <span id="phaseWordPrep" class="phase-word current">准备</span>
        <span class="phase-dot">·</span>
        <span id="phaseWordSet" class="phase-word">设置</span>
        <span class="phase-dot">·</span>
        <span id="phaseWordTry" class="phase-word">试一试</span>
      </nav>

      <button type="button" id="btnWizardExit" class="topbar-exit">返回主界面</button>

      <div class="phase-progress-track">
        <div id="wizardProgressFill" class="phase-progress-fill" style="width: 16%;"></div>
      </div>
    </header>

    <div class="onboard-body">
      <main class="col-main">
        <button type="button" id="btnWizardBack" class="back-link hidden">← 上一步</button>

        <!-- STEP 1: WELCOME -->
        <div id="wiz-step-welcome" class="wiz-step-pane">
          <h1 class="step-h1">欢迎使用声鼠 VoxMouse</h1>
          <p class="step-lead">花一分钟完成三项检查，把你的小米小爱鼠标升级为顺手的桌面语音输入与四向快捷手势工具。</p>

          <div class="wiz-feature-list">
            <div class="wiz-feature">
              <span class="wf-dot red"></span>
              <div>
                <div class="wf-title">红色语音键 · 单击开始听写</div>
                <div class="wf-desc">将鼠标内置麦克风实时送入微信输入法听写，绝不改变系统默认扬声器。</div>
              </div>
            </div>
            <div class="wiz-feature">
              <span class="wf-dot ink"></span>
              <div>
                <div class="wf-title">侧边翻译键 · 短按顺手回车</div>
                <div class="wf-desc">单手语音说完后拇指轻按侧键立即发送或换行，随时支持改绑其他按键。</div>
              </div>
            </div>
            <div class="wiz-feature">
              <span class="wf-dot"></span>
              <div>
                <div class="wf-title">长按翻译键 · 四向快捷手势</div>
                <div class="wf-desc">向左复制、向右粘贴、向上撤销、向下换行，自由录制常用组合键。</div>
              </div>
            </div>
          </div>
        </div>

        <!-- STEP 2: MOUSE HARDWARE -->
        <div id="wiz-step-mouse" class="wiz-step-pane hidden">
          <h1 class="step-h1">连接你的小米小爱鼠标</h1>
          <p class="step-lead">请确认鼠标已通过 Windows 蓝牙配对连接，然后轻按一下红色语音键或侧边翻译键测试信号。</p>

          <div class="wiz-card">
            <div class="prep-title">连接步骤</div>
            <div class="prep-list">
              <div class="prep-item"><span class="prep-num">1</span><span>打开鼠标底部电源开关，确认在 <strong>Windows 蓝牙设置</strong> 中显示「已连接」</span></div>
              <div class="prep-item"><span class="prep-num">2</span><span>等待右侧检查卡的 <strong>「小爱鼠标已连接」</strong> 亮起绿灯</span></div>
              <div class="prep-item"><span class="prep-num">3</span><span>轻按一下鼠标 <strong>红色语音键</strong> 或 <strong>侧边翻译键</strong>，确认信号已畅通</span></div>
            </div>
          </div>

          <div class="wiz-card">
            <div class="wiz-row-head">
              <div id="wizMouseBannerTitle" class="prep-title">正在监听小爱鼠标蓝牙信号…</div>
              <button type="button" id="btnWizReconnect" class="btn-flat" style="height:32px; padding:0 14px; font-size:12.5px;">重新连接鼠标</button>
            </div>
            <p class="row-desc">如果鼠标处于休眠状态，请轻晃鼠标或按一下任意键唤醒；声鼠会自动接管 BLE 语音与按键通道。</p>
          </div>
        </div>

        <!-- STEP 3: VIRTUAL AUDIO CABLE -->
        <div id="wiz-step-audio" class="wiz-step-pane hidden">
          <h1 class="step-h1">检查虚拟音频线（VB-Cable）</h1>
          <p class="step-lead">声鼠通过 VB-Cable 将鼠标麦克风静音桥接给输入法，全程不会修改你的系统默认扬声器。</p>

          <div id="wizAudioReadyBox" class="wiz-card">
            <div class="wiz-row-head">
              <div class="prep-title">VB-Audio Virtual Cable 通路已就绪</div>
              <span class="wiz-badge-ok">已检测到驱动</span>
            </div>
            <p class="row-desc">当前自动路由至 <strong id="wizAudioEndpoint">CABLE In 16ch</strong>，并自动回环至 <strong>CABLE Output</strong> 虚拟麦克风。</p>
            <div class="wiz-key-bar">
              <div class="wiz-key-left">
                <span class="wiz-key-caption">虚拟拾音麦克风</span>
                <span class="hotkey-readonly" style="height:30px;">CABLE Output</span>
              </div>
              <div style="display:flex; gap:8px;">
                <button type="button" id="btnWizTestCable" class="btn-flat" style="height:32px; padding:0 14px; font-size:12.5px;">测试通路</button>
                <button type="button" id="btnWizReprobeAudio" class="btn-flat" style="height:32px; padding:0 14px; font-size:12.5px;">重新检测</button>
              </div>
            </div>
          </div>

          <div id="wizAudioMissingBox" class="wiz-card hidden">
            <div class="prep-title">尚未检测到 VB-Cable，按三步完成安装</div>
            <div class="prep-list">
              <div class="prep-item"><span class="prep-num">1</span><span>点击下方按钮前往 VB-Audio 官网下载 <strong>VBCABLE_Driver_Pack</strong></span></div>
              <div class="prep-item"><span class="prep-num">2</span><span>解压后右键以管理员身份运行 <strong>VBCABLE_Setup_x64.exe</strong> 并安装</span></div>
              <div class="prep-item"><span class="prep-num">3</span><span>安装完成后回到此处点击 <strong>「重新检测」</strong> 即可继续</span></div>
            </div>
            <div style="display:flex; gap:10px; margin-top:4px;">
              <button type="button" id="btnWizDownloadCable" class="btn-primary-blue" style="height:36px; font-size:13px;">前往官网下载 VB-Cable</button>
              <button type="button" id="btnWizReprobeMissing" class="btn-flat">重新检测</button>
            </div>
          </div>
        </div>

        <!-- STEP 4: WECHAT INPUT CONFIGURATION & HOTKEY CONFIRM -->
        <div id="wiz-step-voice_tool" class="wiz-step-pane hidden">
          <h1 class="step-h1">配置微信输入法并确认快捷键</h1>
          <p class="step-lead">声鼠会将小爱鼠标麦克风声音桥接给微信输入法，并替你按下语音快捷键。</p>

          <div class="wiz-card">
            <div class="wiz-row-head">
              <span class="prep-title">微信输入法 · 两步核对</span>
              <span class="wiz-badge-ok">已适配</span>
            </div>
            <div class="prep-list">
              <div class="prep-item"><span class="prep-num">1</span><span>在微信输入法 <strong>「设置 → 语音输入」</strong> 中开启语音输入，并将麦克风选为 <strong>CABLE Output</strong></span></div>
              <div class="prep-item"><span class="prep-num">2</span><span>确认微信输入法的语音输入快捷键与下方保持一致（默认 <strong>左 Ctrl + 左 Win</strong>）</span></div>
            </div>
          </div>

          <div class="wiz-card">
            <div class="wiz-row-head">
              <div id="wizGuideTitle" class="prep-title">单击红色语音键 = 左 Ctrl + 左 Win</div>
              <span class="wiz-badge-neutral">快捷键确认</span>
            </div>
            <div id="wizVoiceRecordSlot" class="wiz-key-bar">
              <div class="wiz-key-left">
                <span class="wiz-key-caption">触发快捷键</span>
                <span id="wizVoiceHotkeyDisplay" class="hotkey-readonly" style="height:30px;">左 Ctrl + 左 Win</span>
              </div>
              <button type="button" id="btnWizRecordVoiceKey" class="btn-soft-blue" style="height:32px; padding:0 14px; font-size:12.5px;">重新录制</button>
            </div>
            <p class="row-desc">若你在微信输入法内修改过语音热键，点击右侧「重新录制」按下对应组合键即可保持一致。</p>
          </div>
        </div>

        <!-- STEP 5: LIVE VOICE TEST -->
        <div id="wiz-step-voice_test" class="wiz-step-pane hidden">
          <h1 class="step-h1">按一下红色语音键，试说一句话</h1>
          <p class="step-lead">点一下下方输入框，单击红色语音键开始说话，说完再按一下，文字就会出现在输入框里。</p>

          <div class="wiz-card" style="margin-top:14px;">
            <div class="prep-title">开始之前，核对三件事</div>
            <div class="prep-list">
              <div class="prep-item"><span class="prep-num">1</span><span>输入法切到 <strong>「微信输入法」</strong></span></div>
              <div class="prep-item"><span class="prep-num">2</span><span>麦克风选 <strong>CABLE Output</strong>（在微信输入法语音设置里）</span></div>
              <div class="prep-item"><span class="prep-num">3</span><span>语音键与本次设置一致（<strong id="vtHotkeyText">左 Ctrl + 左 Win</strong>）</span></div>
            </div>
          </div>

          <div id="vtInputBox" class="test-input-box">
            <div class="test-input-head">
              <span class="test-input-label">
                <span id="vtInputDot" class="status-dot offline"></span>
                <span id="vtInputStatus">试说输入框 · 点击聚焦后按鼠标红色键说话</span>
              </span>
              <button type="button" id="btnClearVoiceTest" class="quiet-link">清空重测</button>
            </div>
            <textarea id="vtTextarea" class="dictation-textarea" placeholder="点这里让光标闪动，再按一下鼠标红色语音键试说一句话…"></textarea>
          </div>

          <div id="vtPassStrip" class="pass-strip hidden">
            <span>✓ 已收到语音并成功上屏，验收通过</span>
          </div>
        </div>

        <!-- STEP 6: COMPLETE -->
        <div id="wiz-step-complete" class="wiz-step-pane hidden">
          <h1 class="step-h1">全部准备就绪，开始使用声鼠</h1>
          <p class="step-lead">你的小爱鼠标已经完成微信输入法语音听写与快捷手势绑定，随时可以在主界面微调按键与手感。</p>

          <div class="wiz-feature-list">
            <div class="wiz-feature">
              <span class="wf-dot red"></span>
              <div>
                <div class="wf-title">红色语音键 · 单击切换语音</div>
                <div id="compVoiceDesc" class="wf-desc">微信输入法 · 左 Ctrl + 左 Win（已锁定防误改）</div>
              </div>
            </div>
            <div class="wiz-feature">
              <span class="wf-dot ink"></span>
              <div>
                <div class="wf-title">侧边翻译键 · 短按提交</div>
                <div id="compTranslateDesc" class="wf-desc">回车 · Enter</div>
              </div>
            </div>
            <div class="wiz-feature">
              <span class="wf-dot"></span>
              <div>
                <div class="wf-title">长按翻译键 · 四向快捷手势</div>
                <div id="compGestureDesc" class="wf-desc">左 复制 · 右 粘贴 · 上 撤销 · 下 换行</div>
              </div>
            </div>
          </div>
        </div>

        <footer class="col-footer">
          <div class="footer-left-links">
            <button type="button" id="btnWizOpenLogDir" class="quiet-link">打开日志目录</button>
            <button type="button" id="btnWizSkipStep" class="quiet-link hidden">暂跳过此步</button>
          </div>
          <button type="button" id="btnWizardContinue" class="btn-primary-blue">
            <span id="btnWizardContinueText">开始设置</span>
          </button>
        </footer>
      </main>

      <aside class="col-side">
        <div class="side-visual">
          <div class="side-mouse-wrap">
            <img class="side-mouse-img" src="__MOUSE_IMG_URI__" alt="小米小爱鼠标" />
            <div id="wizMousePulse" class="mouse-key-pulse hidden"></div>
          </div>
        </div>

        <section class="check-card">
          <div class="check-card-head">
            <span id="wizCheckTitle" class="check-card-title">准备清单</span>
            <span id="wizCheckSummary" class="check-card-summary">3 步完成</span>
          </div>
          <div id="wizCheckList" class="check-list"></div>
        </section>
      </aside>
    </div>
  </div>

  <div id="toastPill" class="toast-pill">已保存</div>

<script>
(function () {
  const INIT = __INIT_DATA_JSON__;

  const HOTKEY_DISPLAY_MAP = {
    lctrl: "左 Ctrl", lcontrol: "左 Ctrl",
    rctrl: "右 Ctrl", rcontrol: "右 Ctrl",
    ctrl: "Ctrl", control: "Ctrl",
    lwin: "左 Win", lmeta: "左 Win",
    rwin: "右 Win", rmeta: "右 Win",
    win: "Win", windows: "Win", meta: "Win", super: "Win",
    lalt: "左 Alt", lmenu: "左 Alt",
    ralt: "右 Alt", rmenu: "右 Alt", altgr: "右 Alt",
    alt: "Alt", menu: "Alt",
    lshift: "Shift", shift: "Shift", rshift: "右 Shift",
    enter: "Enter", return: "Enter",
    space: "Space", spacebar: "Space",
    backspace: "Backspace", bs: "Backspace",
    tab: "Tab", esc: "Esc", escape: "Esc",
    del: "Delete", delete: "Delete",
    ins: "Insert", insert: "Insert",
    home: "Home", end: "End",
    pgup: "PgUp", pageup: "PgUp",
    pgdn: "PgDn", pagedown: "PgDn",
    up: "↑", down: "↓", left: "←", right: "→",
    capslock: "CapsLock",
  };

  const DIR_TITLES = {
    left: "向左滑动",
    right: "向右滑动",
    up: "向上滑动",
    down: "向下滑动",
  };

  const WIZARD_STEPS = [
    { id: "welcome", phase: "prep", pct: 16 },
    { id: "mouse", phase: "set", pct: 34 },
    { id: "audio", phase: "set", pct: 52 },
    { id: "voice_tool", phase: "set", pct: 70 },
    { id: "voice_test", phase: "try", pct: 88 },
    { id: "complete", phase: "try", pct: 100 },
  ];

  const state = {
    config: INIT.config,
    runtime: INIT.runtime,
    vbcable: INIT.vbcable,
    autostart: !!INIT.autostart,
    mode: INIT.mode || "main",
    page: INIT.page || "keys",
    wizardStep: INIT.wizardStep || "welcome",
    selectedDir: "left",
    recordingTarget: null,
    recHeldMods: new Set(),
    recPeakMods: new Set(),
    recHasMainKey: false,
    mouseStepEnterTs: 0,
    mouseKeyDetectedInStep: false,
    voiceTestTextDetected: false,
  };

  let saveTimer = null;
  let toastTimer = null;

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function showToast(msg) {
    const el = document.getElementById("toastPill");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2000);
  }

  function splitHotkeyChips(hotkey) {
    if (!hotkey || typeof hotkey !== "string") return [];
    return hotkey
      .split("+")
      .map((s) => s.trim())
      .filter(Boolean)
      .map((tok) => {
        const low = tok.toLowerCase();
        if (HOTKEY_DISPLAY_MAP[low]) return HOTKEY_DISPLAY_MAP[low];
        if (/^f([1-9]|1\d|2[0-4])$/.test(low)) return low.toUpperCase();
        if (low.length === 1) return low.toUpperCase();
        return tok.charAt(0).toUpperCase() + tok.slice(1);
      });
  }

  function formatHotkeyDisplay(hotkey) {
    return splitHotkeyChips(hotkey).join(" + ") || "未设置";
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function getActiveVoiceInfo() {
    const voice = state.config.voice || {};
    const profiles = voice.engine_profiles || {};
    const prof = profiles.wetype || {};
    const hotkey = prof.hotkey || voice.ime_trigger_hotkey || "lctrl+lwin";
    return { engine: "wetype", label: "微信输入法", hotkey, style: "hold" };
  }

  function shortEndpointName(raw) {
    if (!raw) return "未检测到";
    const low = raw.toLowerCase();
    if (low.includes("cable in 16ch")) return "CABLE In 16ch";
    if (low.includes("cable input")) return "CABLE Input";
    return raw.split("(")[0].trim() || raw;
  }

  function friendlyDeviceName(raw) {
    if (!raw || raw === "Mi Smart Mouse") return "小米小爱鼠标";
    return raw;
  }

  // -------------------------------------------------------
  // THEME SYSTEM
  // -------------------------------------------------------
  const systemDarkQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function applyTheme(choice) {
    const pref = choice === "light" || choice === "dark" ? choice : "system";
    let resolved = pref;
    if (pref === "system") {
      resolved = systemDarkQuery && systemDarkQuery.matches ? "dark" : "light";
    }
    document.documentElement.setAttribute("data-theme", resolved);
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-theme-choice") === pref);
    });
  }

  if (systemDarkQuery && systemDarkQuery.addEventListener) {
    systemDarkQuery.addEventListener("change", () => {
      if ((state.config.ui && state.config.ui.theme) === "system") {
        applyTheme("system");
      }
    });
  }

  // -------------------------------------------------------
  // PERSISTENCE
  // -------------------------------------------------------
  async function persistConfigImmediate(silent) {
    const a = api();
    if (!a) return;
    try {
      const res = await a.save_config(state.config);
      if (res && res.ok && res.config) {
        state.config = res.config;
        if (!silent) showToast("设置已自动保存");
      }
    } catch (e) {
      console.error(e);
    }
  }

  function schedulePersist(silent) {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => persistConfigImmediate(silent !== false), 140);
  }

  // -------------------------------------------------------
  // NAVIGATION
  // -------------------------------------------------------
  function setViewMode(mode, opt) {
    cancelRecording();
    state.mode = mode === "wizard" ? "wizard" : "main";
    document.getElementById("mainAppView").classList.toggle("hidden", state.mode !== "main");
    document.getElementById("wizardView").classList.toggle("hidden", state.mode !== "wizard");

    if (state.mode === "main") {
      const targetPage = (opt && opt.page) || state.page || "keys";
      switchPage(targetPage);
      renderAllMain();
    } else {
      const targetStep = (opt && opt.step) || state.wizardStep || "welcome";
      goWizardStep(targetStep);
    }
  }

  function updateHeroLeaderLines() {
    const hero = document.getElementById("heroStage");
    const img = document.getElementById("heroMouseImg");
    const svg = document.getElementById("heroLeaderSvg");
    if (!hero || !img || !svg) return;
    const hr = hero.getBoundingClientRect();
    const ir = img.getBoundingClientRect();
    if (hr.width === 0 || ir.width === 0) return;

    svg.setAttribute("viewBox", `0 0 ${hr.width} ${hr.height}`);

    // 精确对齐 mi_mouse_angled.png (480x878) 上的侧边翻译键与顶部红色语音键中心
    const sideX = (ir.left - hr.left) + ir.width * 0.1600;
    const sideY = (ir.top - hr.top) + ir.height * 0.4553;
    const redX = (ir.left - hr.left) + ir.width * 0.6884;
    const redY = (ir.top - hr.top) + ir.height * 0.4420;

    const leftCol = document.getElementById("heroCalloutLeft");
    const rightCol = document.getElementById("heroCalloutRight");
    const leftOuterX = leftCol
      ? Math.max(leftCol.getBoundingClientRect().right - hr.left + 8, sideX - 88)
      : sideX - 82;
    const rightOuterX = rightCol
      ? Math.min(rightCol.getBoundingClientRect().left - hr.left + 12, redX + 104)
      : redX + 94;

    const setLine = (id, x1, y1, x2, y2) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.setAttribute("x1", x1.toFixed(1));
      el.setAttribute("y1", y1.toFixed(1));
      el.setAttribute("x2", x2.toFixed(1));
      el.setAttribute("y2", y2.toFixed(1));
    };
    const setDot = (id, cx, cy) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.setAttribute("cx", cx.toFixed(1));
      el.setAttribute("cy", cy.toFixed(1));
    };

    setLine("leadLeftLine", leftOuterX, sideY, sideX, sideY);
    setDot("leadLeftOuter", leftOuterX, sideY);
    setDot("leadLeftPin", sideX, sideY);

    setLine("leadRightLine", redX, redY, rightOuterX, redY);
    setDot("leadRightPin", redX, redY);
    setDot("leadRightOuter", rightOuterX, redY);
  }

  (function bindHeroLeaderLines() {
    const img = document.getElementById("heroMouseImg");
    if (img) {
      if (img.complete) requestAnimationFrame(updateHeroLeaderLines);
      img.addEventListener("load", () => requestAnimationFrame(updateHeroLeaderLines));
    }
    window.addEventListener("resize", () => requestAnimationFrame(updateHeroLeaderLines));
  })();

  function switchPage(page) {
    cancelRecording();
    state.page = page;
    document.querySelectorAll(".nav-item").forEach((el) => {
      el.classList.toggle("active", el.getAttribute("data-nav") === page);
    });
    document.querySelectorAll(".page-panel").forEach((el) => {
      el.classList.toggle("active", el.id === `page-${page}`);
    });
    if (page === "keys") {
      requestAnimationFrame(updateHeroLeaderLines);
    }
    if (page === "conn") {
      refreshCableProbe();
    }
  }

  // -------------------------------------------------------
  // RENDER: SIDEBAR & PAGE 1 (按键)
  // -------------------------------------------------------
  function renderSidebarStatus() {
    const rt = state.runtime || {};
    const connected = !!rt.connected;
    const isErr = rt.state === "error";
    const dot = document.getElementById("sbStatusDot");
    dot.className = "status-dot" + (isErr ? " error" : connected ? "" : " offline");

    const batt = typeof rt.battery === "number" ? rt.battery : null;
    document.getElementById("sbDeviceShort").textContent = "小爱鼠标";
    document.getElementById("sbBattShort").textContent = isErr
      ? "异常"
      : connected
      ? batt !== null
        ? `${batt}%`
        : "已连接"
      : "未连接";
  }

  function renderPage1Keys() {
    const tc = state.config.translate_click || { enabled: true, label: "回车", hotkey: "enter" };
    const tcDisplay = formatHotkeyDisplay(tc.hotkey || "enter");
    document.getElementById("tcLabel").textContent = tc.label || tcDisplay;
    document.getElementById("tcKeyFlat").textContent = tcDisplay;

    const recTcBtn = document.getElementById("btnRecordTranslate");
    const isRecTc = state.recordingTarget === "translate";
    recTcBtn.classList.toggle("recording", isRecTc);
    recTcBtn.textContent = isRecTc ? "请按键… Esc取消" : "修改";

    const vInfo = getActiveVoiceInfo();
    document.getElementById("voiceLockedHotkey").textContent = formatHotkeyDisplay(vInfo.hotkey);

    const g = state.config.gesture || {};
    const enabled = g.enabled !== false;
    document.getElementById("toggleGestureEnabled").classList.toggle("on", enabled);
    document.getElementById("gestureStudioBody").classList.toggle("disabled", !enabled);

    const dwellSec = (Math.max(200, Math.min(900, Number(g.confirm_dwell_ms != null ? g.confirm_dwell_ms : 420))) / 1000).toFixed(1);
    document.getElementById("gestureSubHint").textContent =
      `长按翻译键向四方滑动，停顿 ${dwellSec} 秒确认，中途随时可改向或回中取消`;

    const actions = g.actions || {};
    ["up", "left", "right", "down"].forEach((d) => {
      const act = actions[d] || { label: "", hotkey: "" };
      document.getElementById(`dialLabel-${d}`).textContent = act.label || "未设置";
      document.getElementById(`dialKeys-${d}`).textContent = formatHotkeyDisplay(act.hotkey || "");
      const node = document.querySelector(`.pad-btn[data-dir="${d}"]`);
      if (node) node.classList.toggle("active", state.selectedDir === d);
    });

    const curAct = actions[state.selectedDir] || { label: "", hotkey: "" };
    document.getElementById("editingDirLabel").textContent = `当前方向 · ${DIR_TITLES[state.selectedDir]}`;
    const labelInput = document.getElementById("gestureLabelInput");
    if (document.activeElement !== labelInput) {
      labelInput.value = curAct.label || "";
    }

    const isRecGesture = state.recordingTarget === "gesture";
    const slotEl = document.getElementById("gestureHotkeySlot");
    slotEl.textContent = isRecGesture ? "请按下快捷键…" : formatHotkeyDisplay(curAct.hotkey || "");
    slotEl.classList.toggle("recording", isRecGesture);

    const recGestureBtn = document.getElementById("btnRecordGesture");
    recGestureBtn.classList.toggle("recording", isRecGesture);
    recGestureBtn.textContent = isRecGesture ? "Esc 取消" : "键盘录制";

    const grid = document.getElementById("gesturePresetsGrid");
    const curHk = String(curAct.hotkey || "").toLowerCase();
    const cards = (INIT.quickPresets || []).map((item) => {
      const active = curHk === item.hotkey.toLowerCase();
      return `<button type="button" class="preset-tile ${active ? "active" : ""}" data-preset-label="${escapeHtml(item.label)}" data-preset-hk="${escapeHtml(item.hotkey)}">
        <span class="t-name">${escapeHtml(item.label)}</span>
        <span class="t-key">${escapeHtml(formatHotkeyDisplay(item.hotkey))}</span>
      </button>`;
    });
    cards.push(`<button type="button" class="preset-tile custom ${isRecGesture ? "active" : ""}" id="btnPresetCustomRecord">
      <span class="t-name">+ 自定义</span>
      <span class="t-key">按键录制</span>
    </button>`);
    grid.innerHTML = cards.join("");
  }

  // -------------------------------------------------------
  // RENDER: PAGE 2 (连接)
  // -------------------------------------------------------
  function renderPage2Conn() {
    const rt = state.runtime || {};
    const vb = state.vbcable || {};
    const connected = !!rt.connected;
    const isErr = rt.state === "error";
    const vbInstalled = !!vb.installed;

    document.getElementById("cardDeviceName").textContent = friendlyDeviceName(rt.device_name);
    document.getElementById("cardBleDot").className = "status-dot" + (isErr ? " error" : connected ? "" : " offline");
    document.getElementById("cardBleStateText").textContent = isErr ? "通道异常" : connected ? "已连接" : "未连接";
    document.getElementById("cardMacTail").textContent = `尾号 ${rt.mac_tail || "--:--"}`;

    const batt = typeof rt.battery === "number" ? rt.battery : null;
    document.getElementById("cardBattVal").textContent = batt !== null ? `${batt}%` : "--%";
    const fillEl = document.getElementById("cardBattFill");
    fillEl.style.width = batt !== null ? `${Math.max(4, Math.min(100, batt))}%` : "0%";
    fillEl.style.background = batt !== null && batt <= 20 ? "#FF6900" : "var(--green-ok)";

    const epRaw = rt.active_audio_endpoint || vb.active_endpoint_name || "";
    const epShort = shortEndpointName(epRaw);
    document.getElementById("cardCableDesc").textContent = vbInstalled
      ? `VB-Audio Virtual Cable · 当前自动路由 ${epShort} → CABLE Output`
      : "未检测到 VB-Audio Virtual Cable 虚拟音频线驱动";
    const cableSt = document.getElementById("cardCableStatusText");
    cableSt.textContent = vbInstalled ? "通路畅通" : "未检测到";
    cableSt.classList.toggle("warn", !vbInstalled);

    const vInfo = getActiveVoiceInfo();
    document.getElementById("connLockedHotkey").textContent = formatHotkeyDisplay(vInfo.hotkey);

    const audio = state.config.audio || {};
    const gain = Number(audio.gain != null ? audio.gain : 1.5);
    const pct = Math.max(0, Math.min(100, ((gain - 0.5) / 4.5) * 100));
    document.getElementById("gainValBadge").textContent = `${gain.toFixed(1)}×`;
    document.getElementById("gainSliderFill").style.width = `${pct.toFixed(1)}%`;
    document.getElementById("gainSliderThumb").style.left = `${pct.toFixed(1)}%`;
    document.getElementById("gainSliderInput").value = gain.toFixed(1);

    const enhanceOn = audio.highpass_enabled !== false || audio.agc_enabled !== false;
    document.getElementById("toggleFrontendEnhance").classList.toggle("on", enhanceOn);
  }

  // -------------------------------------------------------
  // RENDER: PAGE 3 (设置)
  // -------------------------------------------------------
  function renderPage3Settings() {
    const ui = state.config.ui || {};
    const g = state.config.gesture || {};
    const app = state.config.app || {};

    applyTheme(ui.theme || "system");
    document.getElementById("toggleAutostart").classList.toggle("on", !!state.autostart);
    document.getElementById("toggleBeep").classList.toggle("on", ui.beep_feedback !== false);

    const dz = Math.max(20, Math.min(120, Number(g.deadzone_px != null ? g.deadzone_px : 50)));
    const dzPct = ((dz - 20) / 100) * 100;
    document.getElementById("deadzoneValBadge").textContent = `${dz} px`;
    document.getElementById("deadzoneSliderFill").style.width = `${dzPct.toFixed(1)}%`;
    document.getElementById("deadzoneSliderThumb").style.left = `${dzPct.toFixed(1)}%`;
    document.getElementById("deadzoneSliderInput").value = String(dz);

    const dwell = Math.max(200, Math.min(900, Number(g.confirm_dwell_ms != null ? g.confirm_dwell_ms : 420)));
    const dwellPct = ((dwell - 200) / 700) * 100;
    document.getElementById("confirmDwellValBadge").textContent = `${dwell} ms`;
    document.getElementById("confirmDwellSliderFill").style.width = `${dwellPct.toFixed(1)}%`;
    document.getElementById("confirmDwellSliderThumb").style.left = `${dwellPct.toFixed(1)}%`;
    document.getElementById("confirmDwellSliderInput").value = String(dwell);

    const tout = Math.max(1.0, Math.min(5.0, Number(g.timeout_sec != null ? g.timeout_sec : 4.0)));
    document.getElementById("timeoutValText").textContent = `${tout.toFixed(1)} s`;
    document.getElementById("toggleCancelOnClick").classList.toggle("on", g.cancel_on_click !== false);

    const ver = app.version || "1.0.0";
    document.getElementById("aboutVersion").textContent = `声鼠 VoxMouse v${ver}`;
  }

  function renderAllMain() {
    renderSidebarStatus();
    renderPage1Keys();
    renderPage2Conn();
    renderPage3Settings();
  }

  // -------------------------------------------------------
  // RENDER: 6-STEP ONBOARDING WIZARD
  // -------------------------------------------------------
  function goWizardStep(stepId) {
    cancelRecording();
    state.wizardStep = stepId;
    if (stepId === "mouse") {
      state.mouseStepEnterTs = Date.now() / 1000;
      const lastTs = (state.runtime && state.runtime.last_key_event && state.runtime.last_key_event.ts) || 0;
      state.mouseKeyDetectedInStep = false;
      state._initialLastKeyTs = lastTs;
    } else if (stepId === "audio") {
      refreshCableProbe();
    } else if (stepId === "voice_test") {
      state.voiceTestTextDetected = !!(document.getElementById("vtTextarea").value || "").trim();
      const a = api();
      if (a && a.reset_voice_test) a.reset_voice_test().catch(() => {});
    }
    renderWizard();
  }

  function renderCheckRows(title, summaryText, isSummaryReady, rows) {
    document.getElementById("wizCheckTitle").textContent = title;
    const sumEl = document.getElementById("wizCheckSummary");
    sumEl.textContent = summaryText;
    sumEl.classList.toggle("pending", !isSummaryReady);

    const iconChar = { pass: "✓", active: "●", pending: "○", warn: "!" };
    document.getElementById("wizCheckList").innerHTML = rows
      .map(
        (r) => `<div class="check-row">
        <div class="check-left">
          <span class="gate-icon ${r.state}">${iconChar[r.state] || "○"}</span>
          <span class="check-label">${escapeHtml(r.label)}</span>
        </div>
        <span class="check-val">${escapeHtml(r.val)}</span>
      </div>`
      )
      .join("");
  }

  function renderWizard() {
    const stepMeta = WIZARD_STEPS.find((s) => s.id === state.wizardStep) || WIZARD_STEPS[0];
    const stepIdx = WIZARD_STEPS.indexOf(stepMeta);

    const pPrep = document.getElementById("phaseWordPrep");
    const pSet = document.getElementById("phaseWordSet");
    const pTry = document.getElementById("phaseWordTry");
    pPrep.className = "phase-word " + (stepMeta.phase === "prep" ? "current" : "done");
    pSet.className = "phase-word " + (stepMeta.phase === "set" ? "current" : stepMeta.phase === "try" ? "done" : "");
    pTry.className = "phase-word " + (stepMeta.phase === "try" ? "current" : "");
    document.getElementById("wizardProgressFill").style.width = `${stepMeta.pct}%`;

    document.getElementById("btnWizardBack").classList.toggle("hidden", stepIdx === 0);
    WIZARD_STEPS.forEach((s) => {
      document.getElementById(`wiz-step-${s.id}`).classList.toggle("hidden", s.id !== stepMeta.id);
    });

    document.getElementById("wizMousePulse").classList.toggle("hidden", stepMeta.id !== "voice_test");

    const skipBtn = document.getElementById("btnWizSkipStep");
    const contText = document.getElementById("btnWizardContinueText");
    skipBtn.classList.add("hidden");

    const rt = state.runtime || {};
    const vb = state.vbcable || {};
    const vInfo = getActiveVoiceInfo();
    const friendlyVoiceKey = formatHotkeyDisplay(vInfo.hotkey);

    if (stepMeta.id === "welcome") {
      contText.textContent = "开始设置";
      renderCheckRows("准备清单", "3 步完成", true, [
        { state: rt.connected ? "pass" : "pending", label: "蓝牙连接小爱鼠标", val: rt.connected ? "已连接" : "下一步检测" },
        { state: vb.installed ? "pass" : "pending", label: "虚拟音频线 VB-Cable", val: vb.installed ? "已就绪" : "下一步检测" },
        { state: "pending", label: "绑定微信输入法与试说", val: "微信输入法" },
      ]);
    } else if (stepMeta.id === "mouse") {
      contText.textContent = "继续";
      skipBtn.textContent = "暂跳过硬件检测";
      skipBtn.classList.remove("hidden");

      const connected = !!rt.connected;
      const lastKey = rt.last_key_event || {};
      if (lastKey.ts && lastKey.ts > (state._initialLastKeyTs || 0)) {
        state.mouseKeyDetectedInStep = true;
      }
      const keyOk = state.mouseKeyDetectedInStep;
      const keyNameMap = {
        voice_click: "红色语音键",
        voice_long: "红色语音键",
        trans_click: "侧边翻译键",
        trans_long: "侧边翻译键",
      };
      const passCount = (connected ? 1 : 0) + (keyOk ? 1 : 0);

      document.getElementById("wizMouseBannerTitle").textContent = connected
        ? keyOk
          ? "硬件连接与按键信号均已通过！"
          : "已连上小爱鼠标，请按一下红色语音键或侧边翻译键"
        : "正在等待小爱鼠标蓝牙连接…";

      renderCheckRows("硬件检查", `${passCount} / 2 已就绪`, passCount === 2, [
        {
          state: connected ? "pass" : "active",
          label: "小爱鼠标已连接",
          val: connected ? (rt.battery != null ? `电量 ${rt.battery}%` : "已连接") : "等待连接",
        },
        {
          state: keyOk ? "pass" : connected ? "active" : "pending",
          label: "实体按键信号已收到",
          val: keyOk ? (keyNameMap[lastKey.key] || "已收到") : "请按一下按键",
        },
      ]);
    } else if (stepMeta.id === "audio") {
      contText.textContent = "继续";
      const installed = !!vb.installed;
      document.getElementById("wizAudioReadyBox").classList.toggle("hidden", !installed);
      document.getElementById("wizAudioMissingBox").classList.toggle("hidden", installed);
      const ep = shortEndpointName(rt.active_audio_endpoint || vb.active_endpoint_name);
      document.getElementById("wizAudioEndpoint").textContent = ep;

      const passCount = installed ? 3 : 0;
      renderCheckRows("音频检查", `${passCount} / 3 已就绪`, installed, [
        { state: installed ? "pass" : "warn", label: "VB-Cable 驱动已安装", val: installed ? "已检测" : "未安装" },
        { state: installed ? "pass" : "pending", label: "虚拟输入端通路就绪", val: installed ? ep : "等待安装" },
        { state: installed ? "pass" : "pending", label: "虚拟麦克风已就位", val: installed ? "CABLE Output" : "等待安装" },
      ]);
    } else if (stepMeta.id === "voice_tool") {
      contText.textContent = "继续";
      document.getElementById("wizGuideTitle").textContent = `单击红色语音键 = ${friendlyVoiceKey}`;
      document.getElementById("wizVoiceHotkeyDisplay").textContent = friendlyVoiceKey;

      const isRecVoice = state.recordingTarget === "voice";
      document.getElementById("wizVoiceRecordSlot").classList.toggle("recording", isRecVoice);
      const recBtn = document.getElementById("btnWizRecordVoiceKey");
      recBtn.classList.toggle("recording", isRecVoice);
      recBtn.textContent = isRecVoice ? "请按键… Esc取消" : "重新录制";

      renderCheckRows("微信输入法检查", "3 / 3 已就绪", true, [
        { state: "pass", label: "输入法目标", val: "微信输入法" },
        { state: "pass", label: "语音快捷键已确认", val: friendlyVoiceKey },
        { state: "pass", label: "触发模式", val: "单击红键启停" },
      ]);
    } else if (stepMeta.id === "voice_test") {
      contText.textContent = "继续";
      skipBtn.textContent = "跳过试说直接完成";
      skipBtn.classList.remove("hidden");

      document.getElementById("vtHotkeyText").textContent = friendlyVoiceKey;

      const ta = document.getElementById("vtTextarea");
      const hasText = !!(ta && ta.value.trim().length > 0);
      state.voiceTestTextDetected = hasText;

      document.getElementById("vtInputBox").classList.toggle("passed", hasText);
      document.getElementById("vtInputDot").className = "status-dot" + (hasText ? "" : " offline");
      document.getElementById("vtInputStatus").textContent = hasText
        ? "试说输入框 · 已接收到文字"
        : "试说输入框 · 点击聚焦后按鼠标红色键说话";
      document.getElementById("vtPassStrip").classList.toggle("hidden", !hasText);

      const vt = (rt && rt.voice_test) || {};
      const keyHit = !!vt.voice_key_triggered || hasText;
      const streamHit = !!vt.audio_stream_received || hasText;
      const cableHit = !!vt.audio_delivered_cable || hasText;
      const ep = shortEndpointName(vt.cable_endpoint || rt.active_audio_endpoint || vb.active_endpoint_name);
      const passed = [keyHit, streamHit, cableHit, hasText].filter(Boolean).length;

      renderCheckRows("实时检查", `${passed} / 4 已通过`, passed === 4, [
        { state: keyHit ? "pass" : "active", label: "红色语音键已触发", val: keyHit ? "已捕获" : "等待按键" },
        { state: streamHit ? "pass" : keyHit ? "active" : "pending", label: "鼠标语音流已收到", val: streamHit ? "16 kHz" : "等待说话" },
        { state: cableHit ? "pass" : streamHit ? "active" : "pending", label: "音频已送达 VB-Cable", val: cableHit ? ep : "等待音频" },
        { state: hasText ? "pass" : cableHit ? "active" : "pending", label: "文字已经出现", val: hasText ? "已验收" : "等待上屏" },
      ]);
    } else if (stepMeta.id === "complete") {
      contText.textContent = "开始使用声鼠";
      const tc = state.config.translate_click || { label: "回车", hotkey: "enter" };
      const acts = (state.config.gesture && state.config.gesture.actions) || {};
      document.getElementById("compVoiceDesc").textContent =
        `${vInfo.label} · ${friendlyVoiceKey}（已锁定防误改）`;
      document.getElementById("compTranslateDesc").textContent =
        `${tc.label || "回车"} · ${formatHotkeyDisplay(tc.hotkey || "enter")}`;
      document.getElementById("compGestureDesc").textContent =
        `左 ${(acts.left && acts.left.label) || "复制"} · 右 ${(acts.right && acts.right.label) || "粘贴"} · 上 ${(acts.up && acts.up.label) || "撤销"} · 下 ${(acts.down && acts.down.label) || "换行"}`;

      renderCheckRows("设置完成", "3 / 3 已启用", true, [
        { state: "pass", label: "红色语音键联动", val: vInfo.label },
        { state: "pass", label: "侧边翻译键短按", val: tc.label || "回车" },
        { state: "pass", label: "长按四向手势", val: "已启用" },
      ]);
    }
  }

  // -------------------------------------------------------
  // REAL KEYBOARD SHORTCUT RECORDING
  // -------------------------------------------------------
  const CODE_TO_MOD = {
    ControlLeft: "lctrl", ControlRight: "rctrl",
    MetaLeft: "lwin", MetaRight: "rwin",
    AltLeft: "lalt", AltRight: "ralt",
    ShiftLeft: "lshift", ShiftRight: "rshift",
  };

  function mapEventCodeToKey(e) {
    const code = e.code || "";
    if (CODE_TO_MOD[code]) return { isMod: true, token: CODE_TO_MOD[code] };
    if (code === "Enter" || code === "NumpadEnter") return { isMod: false, token: "enter" };
    if (code === "Space") return { isMod: false, token: "space" };
    if (code === "Backspace") return { isMod: false, token: "backspace" };
    if (code === "Tab") return { isMod: false, token: "tab" };
    if (code === "Delete") return { isMod: false, token: "delete" };
    if (code === "Insert") return { isMod: false, token: "insert" };
    if (code === "Home") return { isMod: false, token: "home" };
    if (code === "End") return { isMod: false, token: "end" };
    if (code === "PageUp") return { isMod: false, token: "pgup" };
    if (code === "PageDown") return { isMod: false, token: "pgdn" };
    if (code === "ArrowUp") return { isMod: false, token: "up" };
    if (code === "ArrowDown") return { isMod: false, token: "down" };
    if (code === "ArrowLeft") return { isMod: false, token: "left" };
    if (code === "ArrowRight") return { isMod: false, token: "right" };
    if (/^Key([A-Z])$/.test(code)) return { isMod: false, token: code.slice(3).toLowerCase() };
    if (/^Digit([0-9])$/.test(code)) return { isMod: false, token: code.slice(5) };
    if (/^F([1-9]|1[0-2])$/.test(code)) return { isMod: false, token: code.toLowerCase() };
    return null;
  }

  function orderModifiers(modsSet, collapseGeneric) {
    const order = ["lctrl", "rctrl", "lwin", "rwin", "lalt", "ralt", "lshift", "rshift"];
    const out = [];
    order.forEach((m) => {
      if (!modsSet.has(m)) return;
      if (collapseGeneric) {
        if (m === "lctrl") out.push("ctrl");
        else if (m === "lshift") out.push("shift");
        else if (m === "lalt") out.push("alt");
        else out.push(m);
      } else {
        out.push(m);
      }
    });
    return out;
  }

  function startRecording(target) {
    state.recordingTarget = target;
    state.recHeldMods.clear();
    state.recPeakMods.clear();
    state.recHasMainKey = false;
    if (state.mode === "wizard") renderWizard();
    else renderPage1Keys();
  }

  function cancelRecording() {
    if (!state.recordingTarget) return;
    state.recordingTarget = null;
    state.recHeldMods.clear();
    state.recPeakMods.clear();
    state.recHasMainKey = false;
    if (state.mode === "wizard") renderWizard();
    else renderPage1Keys();
  }

  function inferFriendlyActionLabel(hotkey) {
    const map = {
      enter: "回车",
      "shift+enter": "换行",
      "ctrl+enter": "发送",
      space: "空格",
      backspace: "删除",
      tab: "制表",
      "ctrl+c": "复制",
      "ctrl+v": "粘贴",
      "ctrl+z": "撤销",
      "ctrl+a": "全选",
    };
    return map[hotkey] || formatHotkeyDisplay(hotkey).slice(0, 8);
  }

  async function applyRecordedHotkey(target, combo) {
    state.recordingTarget = null;
    state.recHeldMods.clear();
    state.recPeakMods.clear();
    state.recHasMainKey = false;

    if (target === "translate") {
      state.config.translate_click = state.config.translate_click || { enabled: true, label: "回车", hotkey: "enter" };
      state.config.translate_click.hotkey = combo;
      state.config.translate_click.label = inferFriendlyActionLabel(combo);
      renderPage1Keys();
      await persistConfigImmediate(false);
    } else if (target === "gesture") {
      const dir = state.selectedDir;
      state.config.gesture.actions[dir].hotkey = combo;
      renderPage1Keys();
      await persistConfigImmediate(false);
    } else if (target === "voice") {
      const a = api();
      state.config.voice = state.config.voice || {};
      state.config.voice.engine = "wetype";
      state.config.voice.ime_hotkey_style = "hold";
      state.config.voice.ime_trigger_hotkey = combo;
      state.config.voice.ime_stop_hotkey = combo;
      state.config.voice.engine_profiles = state.config.voice.engine_profiles || {};
      state.config.voice.engine_profiles.wetype = Object.assign(
        { label: "微信输入法", style: "hold" },
        state.config.voice.engine_profiles.wetype || {},
        { hotkey: combo, style: "hold" }
      );
      if (a && a.switch_voice_engine) {
        const res = await a.switch_voice_engine("wetype", combo, "hold");
        if (res && res.ok && res.config) state.config = res.config;
      } else {
        await persistConfigImmediate(true);
      }
      renderWizard();
      renderPage1Keys();
      renderPage2Conn();
      showToast(`微信输入法语音快捷键已更新为 ${formatHotkeyDisplay(combo)}`);
    }
  }

  window.addEventListener(
    "keydown",
    (e) => {
      if (!state.recordingTarget) return;
      e.preventDefault();
      e.stopPropagation();

      if (e.code === "Escape" || e.key === "Escape") {
        cancelRecording();
        return;
      }

      const parsed = mapEventCodeToKey(e);
      if (!parsed) return;

      if (parsed.isMod) {
        state.recHeldMods.add(parsed.token);
        state.recPeakMods.add(parsed.token);
        return;
      }

      state.recHasMainKey = true;
      const collapse = state.recordingTarget !== "voice";
      const mods = orderModifiers(state.recHeldMods, collapse);
      const combo = [...mods, parsed.token].join("+");
      applyRecordedHotkey(state.recordingTarget, combo);
    },
    true
  );

  window.addEventListener(
    "keyup",
    (e) => {
      if (!state.recordingTarget) return;
      const parsed = mapEventCodeToKey(e);
      if (!parsed || !parsed.isMod) return;
      e.preventDefault();
      e.stopPropagation();

      state.recHeldMods.delete(parsed.token);
      if (state.recHeldMods.size === 0 && !state.recHasMainKey && state.recPeakMods.size > 0) {
        const mods = orderModifiers(state.recPeakMods, false);
        const combo = mods.join("+");
        applyRecordedHotkey(state.recordingTarget, combo);
      }
    },
    true
  );

  // -------------------------------------------------------
  // EVENT BINDINGS
  // -------------------------------------------------------
  function bindEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchPage(btn.getAttribute("data-nav")));
    });
    document.getElementById("sidebarFooter").addEventListener("click", () => switchPage("conn"));

    document.getElementById("btnRecordTranslate").addEventListener("click", () => {
      if (state.recordingTarget === "translate") cancelRecording();
      else startRecording("translate");
    });

    document.getElementById("toggleGestureEnabled").addEventListener("click", () => {
      state.config.gesture.enabled = !(state.config.gesture.enabled !== false);
      renderPage1Keys();
      schedulePersist(true);
    });

    document.querySelectorAll(".pad-btn").forEach((node) => {
      node.addEventListener("click", () => {
        cancelRecording();
        state.selectedDir = node.getAttribute("data-dir");
        renderPage1Keys();
      });
    });

    const labelInput = document.getElementById("gestureLabelInput");
    labelInput.addEventListener("input", () => {
      const val = labelInput.value.trim();
      state.config.gesture.actions[state.selectedDir].label = val || "手势";
      document.getElementById(`dialLabel-${state.selectedDir}`).textContent = val || "手势";
      schedulePersist(true);
    });

    document.getElementById("btnRecordGesture").addEventListener("click", () => {
      if (state.recordingTarget === "gesture") cancelRecording();
      else startRecording("gesture");
    });

    document.getElementById("gesturePresetsGrid").addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      if (btn.id === "btnPresetCustomRecord") {
        startRecording("gesture");
        return;
      }
      const pLabel = btn.getAttribute("data-preset-label");
      const pHk = btn.getAttribute("data-preset-hk");
      if (pHk) {
        cancelRecording();
        state.config.gesture.actions[state.selectedDir] = { label: pLabel || "手势", hotkey: pHk };
        renderPage1Keys();
        persistConfigImmediate(true);
      }
    });

    document.getElementById("btnReconnectMouse").addEventListener("click", async () => {
      const btn = document.getElementById("btnReconnectMouse");
      btn.textContent = "重连中…";
      const a = api();
      if (a && a.reconnect_mouse) {
        const res = await a.reconnect_mouse();
        showToast((res && res.message) || "已触发重连");
      }
      setTimeout(() => { btn.textContent = "重新连接"; }, 1200);
    });

    document.getElementById("btnTestAudioCable").addEventListener("click", async () => {
      const btn = document.getElementById("btnTestAudioCable");
      btn.textContent = "测试中…";
      const a = api();
      if (a && a.test_audio_cable) {
        const res = await a.test_audio_cable();
        if (res && res.probe) state.vbcable = res.probe;
        renderPage2Conn();
        renderSidebarStatus();
        showToast((res && res.message) || "测试完成");
      }
      setTimeout(() => { btn.textContent = "测试通路"; }, 1200);
    });

    const gainInput = document.getElementById("gainSliderInput");
    gainInput.addEventListener("input", () => {
      const val = parseFloat(gainInput.value);
      state.config.audio.gain = Math.round(val * 10) / 10;
      renderPage2Conn();
      schedulePersist(true);
    });

    document.getElementById("toggleFrontendEnhance").addEventListener("click", () => {
      const cur = state.config.audio.highpass_enabled !== false || state.config.audio.agc_enabled !== false;
      const next = !cur;
      state.config.audio.highpass_enabled = next;
      state.config.audio.agc_enabled = next;
      renderPage2Conn();
      schedulePersist(true);
    });

    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const choice = btn.getAttribute("data-theme-choice");
        state.config.ui.theme = choice;
        applyTheme(choice);
        schedulePersist(true);
      });
    });

    document.getElementById("toggleAutostart").addEventListener("click", async () => {
      const next = !state.autostart;
      const a = api();
      if (a && a.set_autostart_enabled) {
        const res = await a.set_autostart_enabled(next);
        state.autostart = !!(res && res.enabled);
        showToast((res && res.message) || "已更新启动项");
      } else {
        state.autostart = next;
      }
      renderPage3Settings();
    });

    document.getElementById("toggleBeep").addEventListener("click", () => {
      state.config.ui.beep_feedback = !(state.config.ui.beep_feedback !== false);
      renderPage3Settings();
      schedulePersist(true);
    });

    const dzInput = document.getElementById("deadzoneSliderInput");
    dzInput.addEventListener("input", () => {
      state.config.gesture.deadzone_px = parseInt(dzInput.value, 10);
      renderPage3Settings();
      schedulePersist(true);
    });

    const dwellInput = document.getElementById("confirmDwellSliderInput");
    dwellInput.addEventListener("input", () => {
      state.config.gesture.confirm_dwell_ms = parseInt(dwellInput.value, 10);
      renderPage3Settings();
      renderPage1Keys();
      schedulePersist(true);
    });

    document.getElementById("btnTimeoutMinus").addEventListener("click", () => {
      const cur = Number(state.config.gesture.timeout_sec || 4.0);
      state.config.gesture.timeout_sec = Math.max(1.0, Math.round((cur - 0.5) * 10) / 10);
      renderPage3Settings();
      schedulePersist(true);
    });

    document.getElementById("btnTimeoutPlus").addEventListener("click", () => {
      const cur = Number(state.config.gesture.timeout_sec || 4.0);
      state.config.gesture.timeout_sec = Math.min(5.0, Math.round((cur + 0.5) * 10) / 10);
      renderPage3Settings();
      schedulePersist(true);
    });

    document.getElementById("toggleCancelOnClick").addEventListener("click", () => {
      state.config.gesture.cancel_on_click = !(state.config.gesture.cancel_on_click !== false);
      renderPage3Settings();
      schedulePersist(true);
    });

    document.getElementById("btnRerunWizard").addEventListener("click", () => {
      setViewMode("wizard", { step: "welcome" });
    });

    document.getElementById("btnExportConfig").addEventListener("click", async () => {
      const a = api();
      if (a && a.export_config) {
        const res = await a.export_config();
        if (res && !res.cancelled) showToast(res.message || "导出完成");
      }
    });

    document.getElementById("btnImportConfig").addEventListener("click", async () => {
      const a = api();
      if (a && a.import_config) {
        const res = await a.import_config();
        if (res && res.ok && res.config) {
          state.config = res.config;
          renderAllMain();
          showToast(res.message || "导入成功");
        } else if (res && !res.cancelled) {
          showToast(res.message || "导入失败");
        }
      }
    });

    document.getElementById("btnCopyDiag").addEventListener("click", async () => {
      const btn = document.getElementById("btnCopyDiag");
      const a = api();
      if (a && a.copy_diagnostics) {
        const res = await a.copy_diagnostics();
        if (res && res.ok) {
          btn.textContent = "已复制 ✓";
          showToast("脱敏诊断日志已复制");
          setTimeout(() => { btn.textContent = "复制脱敏诊断日志"; }, 2200);
        } else {
          showToast((res && res.message) || "复制失败");
        }
      }
    });

    document.getElementById("btnOpenLogDir").addEventListener("click", () => {
      const a = api();
      if (a && a.open_log_dir) a.open_log_dir();
    });

    // WIZARD EVENTS
    document.getElementById("btnWizardExit").addEventListener("click", () => {
      setViewMode("main", { page: "keys" });
    });

    document.getElementById("btnWizardBack").addEventListener("click", () => {
      const idx = WIZARD_STEPS.findIndex((s) => s.id === state.wizardStep);
      if (idx > 0) goWizardStep(WIZARD_STEPS[idx - 1].id);
    });

    document.getElementById("btnWizardContinue").addEventListener("click", async () => {
      const idx = WIZARD_STEPS.findIndex((s) => s.id === state.wizardStep);
      if (state.wizardStep === "complete") {
        state.config.app = state.config.app || {};
        state.config.app.onboarding_completed = true;
        const a = api();
        if (a && a.complete_onboarding) {
          const res = await a.complete_onboarding();
          if (res && res.config) state.config = res.config;
        }
        setViewMode("main", { page: "keys" });
        showToast("欢迎使用声鼠 VoxMouse");
        return;
      }
      if (idx >= 0 && idx < WIZARD_STEPS.length - 1) {
        goWizardStep(WIZARD_STEPS[idx + 1].id);
      }
    });

    document.getElementById("btnWizSkipStep").addEventListener("click", () => {
      const idx = WIZARD_STEPS.findIndex((s) => s.id === state.wizardStep);
      if (idx >= 0 && idx < WIZARD_STEPS.length - 1) {
        goWizardStep(WIZARD_STEPS[idx + 1].id);
      }
    });

    document.getElementById("btnWizOpenLogDir").addEventListener("click", () => {
      const a = api();
      if (a && a.open_log_dir) a.open_log_dir();
    });

    document.getElementById("btnWizReconnect").addEventListener("click", async () => {
      const a = api();
      if (a && a.reconnect_mouse) {
        await a.reconnect_mouse();
        showToast("已发送鼠标重连指令");
      }
    });

    document.getElementById("btnWizTestCable").addEventListener("click", async () => {
      const a = api();
      if (a && a.test_audio_cable) {
        const res = await a.test_audio_cable();
        if (res && res.probe) state.vbcable = res.probe;
        renderWizard();
        showToast((res && res.message) || "测试完成");
      }
    });

    document.getElementById("btnWizReprobeAudio").addEventListener("click", () => refreshCableProbe(true));
    document.getElementById("btnWizReprobeMissing").addEventListener("click", () => refreshCableProbe(true));
    document.getElementById("btnWizDownloadCable").addEventListener("click", () => {
      const a = api();
      if (a && a.open_url) a.open_url(INIT.vbcableUrl);
    });

    document.getElementById("btnWizRecordVoiceKey").addEventListener("click", () => {
      if (state.recordingTarget === "voice") cancelRecording();
      else startRecording("voice");
    });

    document.getElementById("vtTextarea").addEventListener("input", () => {
      renderWizard();
    });

    document.getElementById("btnClearVoiceTest").addEventListener("click", () => {
      const ta = document.getElementById("vtTextarea");
      ta.value = "";
      ta.focus();
      const a = api();
      if (a && a.reset_voice_test) a.reset_voice_test().catch(() => {});
      renderWizard();
    });
  }

  // -------------------------------------------------------
  // LIVE POLLING
  // -------------------------------------------------------
  async function refreshCableProbe(notify) {
    const a = api();
    if (!a || !a.probe_vbcable) return;
    try {
      const res = await a.probe_vbcable();
      if (res) {
        state.vbcable = res;
        renderSidebarStatus();
        if (state.mode === "main" && state.page === "conn") renderPage2Conn();
        if (state.mode === "wizard") renderWizard();
        if (notify) showToast(res.installed ? "已检测到 VB-Cable 虚拟音频线" : "仍未检测到 VB-Cable");
      }
    } catch (e) {}
  }

  async function pollRuntime() {
    const a = api();
    if (!a || !a.get_runtime_status) return;
    try {
      const rt = await a.get_runtime_status();
      if (rt) {
        if (rt._nav) {
          const nav = rt._nav;
          delete rt._nav;
          state.runtime = rt;
          setViewMode(nav.mode === "wizard" ? "wizard" : "main", { page: nav.page, step: "welcome" });
          return;
        }
        state.runtime = rt;
        renderSidebarStatus();
        if (state.mode === "main" && state.page === "conn") renderPage2Conn();
        if (state.mode === "wizard") renderWizard();
      }
    } catch (e) {}
  }

  async function syncOnPywebviewReady() {
    const a = api();
    if (!a) return;
    try {
      const [cfg, autoSt, probe, rt] = await Promise.all([
        a.get_config(),
        a.get_autostart_status(),
        a.probe_vbcable(),
        a.get_runtime_status(),
      ]);
      if (cfg) state.config = cfg;
      if (autoSt) state.autostart = !!autoSt.enabled;
      if (probe) state.vbcable = probe;
      if (rt) state.runtime = rt;
      renderAllMain();
      if (state.mode === "wizard") renderWizard();
    } catch (e) {}
  }

  // BOOTSTRAP
  bindEvents();
  applyTheme((state.config.ui && state.config.ui.theme) || "system");
  renderAllMain();
  setViewMode(state.mode, { page: state.page, step: state.wizardStep });

  window.addEventListener("pywebviewready", () => {
    syncOnPywebviewReady();
  });

  setInterval(() => {
    if (api()) pollRuntime();
  }, 650);
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 轻量本地 loopback 静态服务（零跨域加载正版 MiSans 离线字体）
# ---------------------------------------------------------------------------

_ALLOWED_FONT_FILES = frozenset({
    "MiSans-Regular.ttf",
    "MiSans-Medium.ttf",
    "MiSans-Demibold.ttf",
})


def _start_local_ui_server(
    html_holder: list[bytes],
    assets_root: Path,
) -> tuple[ThreadingHTTPServer, str]:
    """启动仅绑定 127.0.0.1 随机空闲端口的轻量守护 HTTP 服务。"""
    fonts_dir = assets_root / "fonts"
    images_dir = assets_root / "images"

    class _UIStaticHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            req_path = urlsplit(self.path).path
            if req_path in ("/", "/index.html"):
                data = html_holder[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if req_path.startswith("/fonts/"):
                fname = req_path[len("/fonts/"):]
                if fname in _ALLOWED_FONT_FILES:
                    fpath = fonts_dir / fname
                    if fpath.is_file():
                        data = fpath.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "font/ttf")
                        self.send_header("Cache-Control", "public, max-age=86400")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return

            if req_path == "/images/mi_mouse_angled.png":
                ipath = images_dir / "mi_mouse_angled.png"
                if ipath.is_file():
                    data = ipath.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _UIStaticHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="VoxMouseUIServer", daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# 独立进程入口（运行 pywebview 窗口）
# ---------------------------------------------------------------------------


def run_settings_app(
    config_path: Path | str | None = None,
    *,
    start_wizard: bool = False,
    initial_page: str = "keys",
    initial_wizard_step: str = "welcome",
) -> int:
    """在当前进程主线程启动 pywebview 设置/向导窗口。"""
    import webview

    cfg_path = get_config_path(config_path)
    cfg = load_config(cfg_path)
    bridge = SettingsBridge(cfg_path)

    try:
        vb = bridge.probe_vbcable()
    except Exception:
        vb = None
    try:
        autostart = get_autostart()
    except Exception:
        autostart = bool(cfg.get("app", {}).get("autostart", False))

    rt = _read_runtime_status_safe(cfg)

    assets_root = _get_assets_root()
    html_holder: list[bytes] = [b""]
    server: ThreadingHTTPServer | None = None
    try:
        server, base_url = _start_local_ui_server(html_holder, assets_root)
        html = build_settings_html(
            cfg,
            start_wizard=start_wizard,
            initial_page=initial_page,
            initial_wizard_step=initial_wizard_step,
            runtime_status=rt,
            vbcable_status=vb,
            autostart=autostart,
            font_base_url=f"{base_url}/fonts",
        )
        html_holder[0] = html.encode("utf-8")

        target_w, target_h = (1080, 740) if start_wizard else (1100, 760)
        win_w, win_h = _compute_adaptive_window_size(target_w, target_h)
        min_w, min_h = (min(960, win_w), min(650, win_h))
        window = webview.create_window(
            title=WINDOW_TITLE,
            url=f"{base_url}/index.html",
            js_api=bridge,
            width=win_w,
            height=win_h,
            min_size=(min_w, min_h),
            resizable=True,
        )
        bridge.bind_window(window)
        webview.start(debug=False)
        return 0
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="声鼠 VoxMouse 小米澎湃 OS 设置界面")
    parser.add_argument("--config", type=str, default=None, help="config.json 路径")
    parser.add_argument("--wizard", action="store_true", help="直接以首次设置向导模式启动")
    parser.add_argument(
        "--page",
        type=str,
        default="keys",
        choices=("keys", "conn", "settings"),
        help="主界面初始页面",
    )
    parser.add_argument(
        "--step",
        type=str,
        default="welcome",
        choices=("welcome", "mouse", "audio", "voice_tool", "voice_test", "complete"),
        help="向导初始步骤",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_cli_args()
    raise SystemExit(
        run_settings_app(
            config_path=args.config,
            start_wizard=args.wizard,
            initial_page=args.page,
            initial_wizard_step=args.step,
        )
    )
