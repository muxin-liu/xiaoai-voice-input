"""声鼠 VoxMouse —— 小米小爱蓝牙语音鼠标系统级语音输入与四向手势主程序。"""

from __future__ import annotations

import argparse
import copy
import ctypes
import ctypes.wintypes as wt
import json
import logging
import re
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from mouse_voice.audio import CableAudioSink
from mouse_voice.core import AppState, EventBus, get_project_root, load_config, save_config
from mouse_voice.input import GestureEngine, HotkeySender, VoiceController
from mouse_voice.protocol import MiMouseBLEClient, OpusMouseDecoder
from mouse_voice.ui import HudOverlay, TrayController, open_settings_window

logger = logging.getLogger("voxmouse")

MUTEX_NAME = "Local\\VoxMouse_MiSmartMouse_SingleInstance"
ERROR_ALREADY_EXISTS = 183

_RUNTIME_FLUSH_INTERVAL_SEC = 0.25


def _extract_mac_tail(mac: str) -> str:
    """提取 MAC 地址尾 4 位（如 `40:3C`），用于界面脱敏展示。"""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(mac or "")).upper()
    if len(cleaned) >= 4:
        tail = cleaned[-4:]
        return f"{tail[:2]}:{tail[2:]}"
    return "--:--"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """原子化写入 JSON 文件，避免并发读取时出现半截内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


class SingleInstanceLock:
    """Windows 命名互斥锁，防止重复启动多个实例抢占 BLE 0xAF00 通道。"""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self._name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        kernel32.CreateMutexW.restype = wt.HANDLE
        handle = kernel32.CreateMutexW(None, False, self._name)
        if not handle:
            return True
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        if self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(wt.HANDLE(self._handle))
            except Exception:
                pass
            self._handle = None


def setup_logging(verbose: bool = False) -> Path:
    log_dir = get_project_root() / "_workflow" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "voxmouse.log"

    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )
    return log_file


class VoxMouseApp:
    """声鼠 VoxMouse 主应用装配与生命周期管理。"""

    def __init__(
        self,
        config_path: Path | str | None = None,
        *,
        enable_tray: bool = True,
        enable_hud: bool = True,
    ) -> None:
        self.config_path = Path(config_path) if config_path else (get_project_root() / "config.json")
        if not self.config_path.exists():
            # 首次运行自动落盘默认配置，便于设置页和用户随时编辑
            save_config(load_config(self.config_path), self.config_path)

        self.config: dict[str, Any] = load_config(self.config_path)
        self.event_bus = EventBus()
        self._enable_tray = enable_tray
        self._enable_hud = enable_hud
        self._shutdown_evt = threading.Event()
        self._closed = False
        self._audio_lock = threading.Lock()
        self._last_seq: int | None = None
        self._need_decoder_reset = False

        # 运行态共享与 UI 指令通信路径
        self._logs_dir = get_project_root() / "_workflow" / "logs"
        self._runtime_status_path = self._logs_dir / "runtime_status.json"
        self._ui_command_path = self._logs_dir / "ui_command.json"
        self._runtime_lock = threading.RLock()
        self._runtime_dirty = True
        self._last_runtime_flush_ts = 0.0
        self._last_cmd_id = ""
        self._bridge_thread: threading.Thread | None = None

        mac_str = str(self.config.get("device", {}).get("mac", ""))
        self._runtime: dict[str, Any] = {
            "updated_at": time.time(),
            "connected": False,
            "device_name": "Mi Smart Mouse",
            "mac_tail": _extract_mac_tail(mac_str),
            "battery": None,
            "state": AppState.DISCONNECTED.value,
            "error_message": "",
            "active_audio_endpoint": "",
            "is_fallback_16ch": False,
            "last_key_event": {
                "key": "",
                "code": 0,
                "sn": 0,
                "ts": 0.0,
            },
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

        # 1. 编解码器与虚拟麦克风（绝不修改系统默认输出设备）
        audio_cfg = self.config.get("audio", {})
        sample_rate = int(audio_cfg.get("sample_rate", 16000))
        channels = int(audio_cfg.get("channels", 1))
        self.decoder = OpusMouseDecoder(sample_rate=sample_rate, channels=channels)
        self.audio_sink = CableAudioSink(self.event_bus, self.config)

        # 2. BLE 0xAF00 客户端（只绑定小爱鼠标）
        self.ble_client = MiMouseBLEClient(
            self.event_bus,
            self.config,
            on_audio_frame=self._on_audio_frame,
        )

        # 3. 快捷键发送器、四向手势引擎与语音开关状态机
        self.hotkey_sender = HotkeySender()
        self.gesture_engine = GestureEngine(
            self.event_bus,
            self.config,
            hotkey_sender=self.hotkey_sender,
        )
        self.voice_controller = VoiceController(
            self.event_bus,
            self.config,
            ble_client=self.ble_client,
            audio_sink=self.audio_sink,
            hotkey_sender=self.hotkey_sender,
            gesture_cancel_cb=self.gesture_engine.cancel,
        )

        # 4. 零焦点浮窗 HUD 与系统托盘
        self.hud: HudOverlay | None = HudOverlay(self.event_bus, self.config) if enable_hud else None
        self.tray: TrayController | None = (
            TrayController(
                self.event_bus,
                self.config,
                on_open_settings=self._on_open_settings,
                on_open_wizard=self._on_open_wizard,
                on_quit=self.request_stop,
                config_path=self.config_path,
            )
            if enable_tray
            else None
        )

        self.event_bus.subscribe("state.changed", self._on_state_changed)
        self.event_bus.subscribe("config.updated", self._on_config_updated)
        self.event_bus.subscribe("ble.connected", self._on_ble_connected)
        self.event_bus.subscribe("ble.disconnected", self._on_ble_disconnected)
        self.event_bus.subscribe("ble.battery", self._on_ble_battery)
        self.event_bus.subscribe("ble.key_event", self._on_ble_key_event)
        self.event_bus.subscribe("voice.started", self._on_voice_started)
        self.event_bus.subscribe("voice.stopped", self._on_voice_stopped)

    # ------------------------------------------------------------------
    # 运行态实时同步与 UI 指令监听
    # ------------------------------------------------------------------

    def _mark_runtime_dirty(self) -> None:
        with self._runtime_lock:
            self._runtime["updated_at"] = time.time()
            self._runtime_dirty = True

    def _update_audio_endpoint_locked(self) -> None:
        dev = self.audio_sink.active_device
        if dev is not None:
            self._runtime["active_audio_endpoint"] = dev.name
            self._runtime["is_fallback_16ch"] = bool(
                dev.is_fallback or ("16ch" in dev.name.lower())
            )
            self._runtime["voice_test"]["cable_endpoint"] = dev.name

    def _flush_runtime_status(self, *, force: bool = False) -> None:
        now = time.monotonic()
        with self._runtime_lock:
            if not force:
                if not self._runtime_dirty:
                    return
                if (now - self._last_runtime_flush_ts) < _RUNTIME_FLUSH_INTERVAL_SEC:
                    return
            self._runtime["updated_at"] = time.time()
            snapshot = copy.deepcopy(self._runtime)
            self._runtime_dirty = False
            self._last_runtime_flush_ts = now
        try:
            _atomic_write_json(self._runtime_status_path, snapshot)
        except Exception:
            logger.debug("写入 runtime_status.json 失败", exc_info=True)

    def _request_ble_reconnect(self) -> None:
        """响应设置界面的“重新连接”指令，唤醒 BLE 重连循环。"""
        logger.info("收到设置界面重连指令，正在触发小爱鼠标 BLE 重连...")
        try:
            loop = getattr(self.ble_client, "_loop", None)
            reconn_evt = getattr(self.ble_client, "_reconnect_async_event", None)
            if loop is not None and not loop.is_closed() and reconn_evt is not None:
                loop.call_soon_threadsafe(reconn_evt.set)
                return
        except Exception:
            logger.debug("通过内部异步事件触发 BLE 重连失败，将回退重启客户端", exc_info=True)

        try:
            self.ble_client.stop(timeout=2.0)
            self.ble_client.start()
        except Exception:
            logger.exception("重启 BLE 客户端失败")

    def _poll_ui_command(self) -> None:
        """检查 _workflow/logs/ui_command.json 是否有来自设置子进程的新指令。"""
        if not self._ui_command_path.is_file():
            return
        try:
            raw = self._ui_command_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except Exception:
            return
        if not isinstance(data, dict):
            return

        cmd_id = str(data.get("id") or data.get("ts") or "")
        if not cmd_id or cmd_id == self._last_cmd_id:
            return
        self._last_cmd_id = cmd_id

        cmd = str(data.get("command") or "").strip().lower()
        if cmd == "reconnect":
            self._request_ble_reconnect()
        elif cmd == "reset_voice_test":
            with self._runtime_lock:
                self._runtime["voice_test"] = {
                    "voice_key_triggered": False,
                    "voice_key_ts": 0.0,
                    "audio_stream_received": False,
                    "audio_frames_count": 0,
                    "audio_stream_ts": 0.0,
                    "audio_delivered_cable": False,
                    "cable_endpoint": self._runtime.get("active_audio_endpoint", ""),
                }
                self._runtime_dirty = True
            self._flush_runtime_status(force=True)

        try:
            self._ui_command_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _ui_bridge_loop(self) -> None:
        """后台每 ~250ms 节流刷新运行态文件并轮询设置页指令。"""
        # 启动时先探测一次默认音频端点并落盘，让设置页/向导立即拿到状态
        try:
            probe = self.audio_sink.probe_vbcable_status()
            with self._runtime_lock:
                if probe.get("active_endpoint_name") and not self._runtime["active_audio_endpoint"]:
                    self._runtime["active_audio_endpoint"] = str(probe["active_endpoint_name"])
                    self._runtime["is_fallback_16ch"] = bool(probe.get("is_fallback_16ch", False))
                    self._runtime["voice_test"]["cable_endpoint"] = str(probe["active_endpoint_name"])
                self._runtime_dirty = True
        except Exception:
            pass

        self._flush_runtime_status(force=True)

        while not self._shutdown_evt.is_set():
            self._poll_ui_command()
            self._flush_runtime_status(force=False)
            self._shutdown_evt.wait(timeout=_RUNTIME_FLUSH_INTERVAL_SEC)

    # ------------------------------------------------------------------
    # 事件总线回调
    # ------------------------------------------------------------------

    def _on_state_changed(self, _topic: str, payload: dict[str, Any]) -> None:
        state = payload.get("state")
        detail = payload.get("detail") or {}
        if state in (AppState.VOICE_ACTIVE, AppState.IDLE, AppState.DISCONNECTED):
            # 无锁置位，交由音频回调线程自行重置解码器，彻底避免与 _audio_lock 交叉死锁
            self._need_decoder_reset = True

        state_val = state.value if hasattr(state, "value") else str(state or "")
        with self._runtime_lock:
            self._runtime["state"] = state_val
            if state == AppState.ERROR:
                self._runtime["error_message"] = str(
                    detail.get("message") or detail.get("reason") or "通道异常"
                )
            elif state in (AppState.IDLE, AppState.VOICE_ACTIVE, AppState.GESTURE_ARMED, AppState.GESTURE_DIR):
                self._runtime["connected"] = True
                self._runtime["error_message"] = ""
                self._update_audio_endpoint_locked()
            elif state == AppState.DISCONNECTED:
                self._runtime["connected"] = False
            self._runtime_dirty = True

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        new_cfg = payload.get("config")
        if isinstance(new_cfg, dict):
            self.config = new_cfg
            mac_str = str(new_cfg.get("device", {}).get("mac", ""))
            with self._runtime_lock:
                self._runtime["mac_tail"] = _extract_mac_tail(mac_str)
                self._runtime_dirty = True

    def _on_ble_connected(self, _topic: str, payload: dict[str, Any]) -> None:
        with self._runtime_lock:
            self._runtime["connected"] = True
            self._runtime["error_message"] = ""
            if payload.get("name"):
                self._runtime["device_name"] = str(payload["name"])
            if payload.get("mac"):
                self._runtime["mac_tail"] = _extract_mac_tail(str(payload["mac"]))
            if self._runtime["state"] in (AppState.DISCONNECTED.value, AppState.ERROR.value):
                self._runtime["state"] = AppState.IDLE.value
            self._runtime_dirty = True

    def _on_ble_disconnected(self, _topic: str, _payload: dict[str, Any]) -> None:
        with self._runtime_lock:
            self._runtime["connected"] = False
            self._runtime["battery"] = None
            if self._runtime["state"] != AppState.ERROR.value:
                self._runtime["state"] = AppState.DISCONNECTED.value
            self._runtime_dirty = True

    def _on_ble_battery(self, _topic: str, payload: dict[str, Any]) -> None:
        percent = payload.get("percent")
        if percent is None:
            return
        try:
            val = max(0, min(100, int(percent)))
        except (TypeError, ValueError):
            return
        with self._runtime_lock:
            self._runtime["battery"] = val
            self._runtime_dirty = True

    def _on_ble_key_event(self, _topic: str, payload: dict[str, Any]) -> None:
        key_name = str(payload.get("key") or "")
        now = time.time()
        with self._runtime_lock:
            self._runtime["last_key_event"] = {
                "key": key_name,
                "code": int(payload.get("code") or 0),
                "sn": int(payload.get("sn") or 0),
                "ts": now,
            }
            if key_name in ("voice_click", "voice_long"):
                self._runtime["voice_test"]["voice_key_triggered"] = True
                self._runtime["voice_test"]["voice_key_ts"] = now
            self._runtime_dirty = True

    def _on_voice_started(self, _topic: str, _payload: dict[str, Any]) -> None:
        now = time.time()
        with self._runtime_lock:
            self._runtime["voice_test"]["voice_key_triggered"] = True
            self._runtime["voice_test"]["voice_key_ts"] = now
            self._update_audio_endpoint_locked()
            self._runtime_dirty = True

    def _on_voice_stopped(self, _topic: str, _payload: dict[str, Any]) -> None:
        with self._runtime_lock:
            self._update_audio_endpoint_locked()
            self._runtime_dirty = True

    def _on_audio_frame(self, seq: int, raw40: bytes) -> None:
        """BLE 音频帧回调：丢包检测 PLC -> libopus 解码 -> 写入 VB-Cable。"""
        delivered = False
        with self._audio_lock:
            if self._need_decoder_reset:
                self._need_decoder_reset = False
                self._last_seq = None
                try:
                    self.decoder.reset()
                except Exception:
                    pass
            if not self.audio_sink.is_open:
                return
            try:
                if self._last_seq is not None:
                    gap = (seq - self._last_seq - 1) & 0xFF
                    if 0 < gap <= 5:
                        for _ in range(gap):
                            self.audio_sink.write(self.decoder.decode_plc())
                self._last_seq = seq
                pcm16 = self.decoder.decode(raw40)
                self.audio_sink.write(pcm16)
                delivered = True
            except Exception:
                logger.exception("音频帧解码或推流失败 seq=%s", seq)

        if delivered:
            # 轻量化置位，由后台桥接线程按 250ms 节流刷盘，绝不阻塞音频回调
            with self._runtime_lock:
                vt = self._runtime["voice_test"]
                vt["audio_stream_received"] = True
                vt["audio_frames_count"] = int(vt.get("audio_frames_count", 0)) + 1
                vt["audio_stream_ts"] = time.time()
                vt["audio_delivered_cable"] = True
                self._update_audio_endpoint_locked()
                self._runtime_dirty = True

    # ------------------------------------------------------------------
    # 设置窗口与向导启动
    # ------------------------------------------------------------------

    def _launch_settings_window(self, *, start_wizard: bool = False) -> None:
        def on_changed(new_cfg: dict[str, Any]) -> None:
            logger.info("检测到设置已更新，正在热重载配置")
            self.config = new_cfg
            self.event_bus.publish("config.updated", {"config": new_cfg})

        try:
            open_settings_window(
                config_path=self.config_path,
                on_config_changed=on_changed,
                start_wizard=start_wizard,
            )
        except Exception:
            logger.exception("打开设置窗口失败 start_wizard=%s", start_wizard)

    def _on_open_settings(self) -> None:
        self._launch_settings_window(start_wizard=False)

    def _on_open_wizard(self) -> None:
        self._launch_settings_window(start_wizard=True)

    # ------------------------------------------------------------------
    # 应用生命周期
    # ------------------------------------------------------------------

    def start_background(self) -> None:
        logger.info("启动声鼠 VoxMouse (libopus %s)", self.decoder.version)
        if self.hud is not None:
            self.hud.start()
        self.ble_client.start()

        self._bridge_thread = threading.Thread(
            target=self._ui_bridge_loop,
            name="RuntimeStatusBridge",
            daemon=True,
        )
        self._bridge_thread.start()

        # 首次运行时自动在后台异步弹出设置向导，不阻塞托盘主线程
        onboarding_done = bool(self.config.get("app", {}).get("onboarding_completed", False))
        if self._enable_tray and not onboarding_done:
            logger.info("检测到首次运行（onboarding_completed=False），准备自动打开首次设置向导")
            timer = threading.Timer(0.4, self._on_open_wizard)
            timer.daemon = True
            timer.name = "FirstRunWizardLauncher"
            timer.start()

    def request_stop(self) -> None:
        self._shutdown_evt.set()
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._shutdown_evt.set()
        logger.info("正在安全关闭声鼠 VoxMouse...")
        for name, fn in (
            ("voice_controller", self.voice_controller.close),
            ("gesture_engine", self.gesture_engine.close),
            ("ble_client", self.ble_client.stop),
            ("audio_sink", self.audio_sink.force_close),
            ("decoder", self.decoder.close),
            ("hud", self.hud.stop if self.hud else None),
            ("tray", self.tray.stop if self.tray else None),
        ):
            if fn is None:
                continue
            try:
                fn()
            except Exception:
                logger.exception("关闭组件失败: %s", name)
        with self._runtime_lock:
            self._runtime["connected"] = False
            self._runtime["state"] = AppState.DISCONNECTED.value
            self._runtime_dirty = True
        self._flush_runtime_status(force=True)
        logger.info("声鼠 VoxMouse 已退出。")

    def run(self) -> None:
        self.start_background()
        try:
            if self.tray is not None:
                # pystray 在主线程阻塞运行
                self.tray.run()
            else:
                logger.info("无托盘控制台模式已运行，按 Ctrl+C 退出。")
                while not self._shutdown_evt.is_set():
                    time.sleep(0.2)
        except KeyboardInterrupt:
            logger.info("收到 Ctrl+C，准备退出。")
        finally:
            self.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="voxmouse",
        description="声鼠 VoxMouse - 小米小爱鼠标语音输入与四向手势工具",
    )
    parser.add_argument("--config", type=str, default=None, help="自定义 config.json 路径")
    parser.add_argument("--no-tray", action="store_true", help="控制台模式运行（不启动系统托盘）")
    parser.add_argument("--no-hud", action="store_true", help="禁用桌面浮窗 HUD")
    parser.add_argument("--settings", action="store_true", help="独立进程运行设置/向导界面（供打包版调用）")
    parser.add_argument("--wizard", action="store_true", help="直接打开首次设置向导（配合 --settings）")
    parser.add_argument("--page", type=str, default="keys", help="设置界面初始页（配合 --settings）")
    parser.add_argument("--verbose", "-v", action="store_true", help="输出详细调试日志")
    args = parser.parse_args(argv)

    if args.settings:
        from mouse_voice.ui.settings_app import run_settings_app

        return run_settings_app(
            config_path=args.config,
            start_wizard=bool(args.wizard),
            initial_page=args.page if args.page in ("keys", "conn", "settings") else "keys",
        )

    setup_logging(verbose=args.verbose)

    lock = SingleInstanceLock()
    if not lock.acquire():
        logger.warning("声鼠 VoxMouse 已经在运行中，跳过重复启动。")
        return 0

    app = VoxMouseApp(
        config_path=args.config,
        enable_tray=not args.no_tray,
        enable_hud=not args.no_hud,
    )

    def _sig_handler(_signum: int, _frame: Any) -> None:
        app.request_stop()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        app.run()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
