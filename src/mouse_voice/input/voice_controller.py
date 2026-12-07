"""语音键状态机与输入法联动控制器。

职责：
- 监听 `ble.key_event`、`ble.disconnected`、`config.updated`、`state.changed`、`audio.level`。
- 按 toggle 开关逻辑管理语音输入完整生命周期：
  开始说话：防抖 -> 取消手势 -> 打开 audio_sink -> BLE 0xD0 推流 -> 异步提示音
          -> 等待 start_delay_ms -> 发送输入法唤醒快捷键 -> 发布 VOICE_ACTIVE -> 启动最长时长兜底定时器。
  结束说话：发送输入法结束快捷键 -> 等待 stop_tail_ms -> BLE 0xD1 停流
          -> 关闭 audio_sink（释放 VB-Cable）-> 异步提示音 -> 发布 IDLE。
- 支持录音期间蓝牙断连安全恢复到 DISCONNECTED。
- 支持可选的静音自动停止（auto_stop_silence_sec > 0）。
"""

from __future__ import annotations

import copy
import logging
import sys
import threading
import time
from typing import Any, Callable

from mouse_voice.core.config import DEFAULT_CONFIG, resolve_voice_binding
from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState
from mouse_voice.input.hotkey_sender import HotkeySender

logger = logging.getLogger(__name__)

# 默认提示音参数（轻柔高/低音）
_START_BEEP_FREQ = 880
_START_BEEP_MS = 65
_STOP_BEEP_FREQ = 520
_STOP_BEEP_MS = 65


def _default_beep(freq_hz: int, duration_ms: int) -> None:
    """在 Windows 下使用标准库 winsound 播放轻柔提示音。"""
    if sys.platform != "win32":
        return
    try:
        import winsound

        winsound.Beep(int(freq_hz), int(duration_ms))
    except Exception:
        logger.debug("提示音播放失败 freq=%s duration=%s", freq_hz, duration_ms, exc_info=True)


class VoiceController:
    """管理语音键开关、BLE 推流、音频输出与输入法快捷键联动。"""

    def __init__(
        self,
        event_bus: EventBus,
        config: dict[str, Any],
        ble_client: Any,
        audio_sink: Any,
        hotkey_sender: HotkeySender | None = None,
        *,
        debounce_ms: int = 300,
        gesture_cancel_cb: Callable[[], None] | None = None,
        beep_fn: Callable[[int, int], None] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        silence_threshold: float = 0.02,
    ) -> None:
        self._bus = event_bus
        self._config: dict[str, Any] = copy.deepcopy(config) if isinstance(config, dict) else copy.deepcopy(DEFAULT_CONFIG)
        self._ble_client = ble_client
        self._audio_sink = audio_sink
        self._hotkey_sender = hotkey_sender or HotkeySender()

        self._debounce_ms = max(0, int(debounce_ms))
        self._gesture_cancel_cb = gesture_cancel_cb
        self._beep_fn = beep_fn or _default_beep
        self._sleep = sleep_fn or time.sleep
        self._monotonic = monotonic_fn or time.monotonic
        self._silence_threshold = max(0.0, float(silence_threshold))

        self._lock = threading.RLock()
        self._active = False
        self._held_ime_hotkey: str | None = None
        self._active_engine: str | None = None
        self._active_hotkey: str = ""
        self._active_style: str = "hold"
        self._app_state = AppState.IDLE
        self._session_id = 0
        self._last_toggle_ts = -1e9
        self._last_sound_ts = 0.0
        self._max_timer: threading.Timer | None = None
        self._closed = False

        self._unsubscribers: list[Callable[[], None]] = [
            self._bus.subscribe("ble.key_event", self._on_key_event),
            self._bus.subscribe("ble.disconnected", self._on_ble_disconnected),
            self._bus.subscribe("config.updated", self._on_config_updated),
            self._bus.subscribe("state.changed", self._on_state_changed),
            self._bus.subscribe("audio.level", self._on_audio_level),
        ]

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def _voice_cfg(self) -> dict[str, Any]:
        default_voice = DEFAULT_CONFIG["voice"]
        cfg = self._config.get("voice")
        if not isinstance(cfg, dict):
            return dict(default_voice)
        merged = dict(default_voice)
        merged.update(cfg)
        return merged

    def _audio_cfg(self) -> dict[str, Any]:
        default_audio = DEFAULT_CONFIG["audio"]
        cfg = self._config.get("audio")
        if not isinstance(cfg, dict):
            return dict(default_audio)
        merged = dict(default_audio)
        merged.update(cfg)
        return merged

    def _ui_cfg(self) -> dict[str, Any]:
        default_ui = DEFAULT_CONFIG["ui"]
        cfg = self._config.get("ui")
        if not isinstance(cfg, dict):
            return dict(default_ui)
        merged = dict(default_ui)
        merged.update(cfg)
        return merged

    def _play_beep_async(self, freq_hz: int, duration_ms: int) -> None:
        if not self._ui_cfg().get("beep_feedback", True):
            return

        def _worker() -> None:
            try:
                self._beep_fn(freq_hz, duration_ms)
            except Exception:
                logger.debug("异步提示音回调异常", exc_info=True)

        threading.Thread(target=_worker, name="voice-beep", daemon=True).start()

    def _cancel_timer_locked(self) -> None:
        if self._max_timer is not None:
            self._max_timer.cancel()
            self._max_timer = None

    def _start_max_duration_timer_locked(self, session_id: int, max_duration_sec: float) -> None:
        self._cancel_timer_locked()
        if max_duration_sec <= 0:
            return
        timer = threading.Timer(max_duration_sec, self._on_max_duration_timeout, args=(session_id,))
        timer.name = f"voice-max-duration-{session_id}"
        timer.daemon = True
        self._max_timer = timer
        timer.start()

    def _on_max_duration_timeout(self, session_id: int) -> None:
        with self._lock:
            if not self._active or self._session_id != session_id:
                return
            logger.info("语音输入达到最长时长兜底，自动结束 session=%d", session_id)
            self._stop_voice_locked(reason="max_duration")

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        new_cfg = payload.get("config")
        if isinstance(new_cfg, dict):
            with self._lock:
                self._config = copy.deepcopy(new_cfg)

    def _on_state_changed(self, _topic: str, payload: dict[str, Any]) -> None:
        state = payload.get("state")
        if isinstance(state, AppState):
            with self._lock:
                self._app_state = state

    def _on_key_event(self, _topic: str, payload: dict[str, Any]) -> None:
        key = payload.get("key")
        if not isinstance(key, str):
            return

        event_ts = self._monotonic()
        with self._lock:
            if self._closed:
                return
            trigger_keys = self._voice_cfg().get("trigger_keys", ["voice_click", "voice_long"])
            if key not in trigger_keys:
                return

            # 300ms 防抖保护，防止短时间误双触发
            if (event_ts - self._last_toggle_ts) * 1000.0 < self._debounce_ms:
                logger.debug("语音键防抖忽略 key=%s delta_ms=%.1f", key, (event_ts - self._last_toggle_ts) * 1000.0)
                return
            self._last_toggle_ts = event_ts

            if self._active:
                self._stop_voice_locked(reason="user_toggle")
            else:
                self._start_voice_locked(trigger_key=key)

    def _resolve_stop_hotkey_locked(self, engine: str, resolved_hotkey: str) -> str:
        """解析点按模式下的停止快捷键，兼顾 engine_profiles 与显式自定义 ime_stop_hotkey。"""
        voice_cfg = self._voice_cfg()
        raw_stop = str(voice_cfg.get("ime_stop_hotkey", "") or "").strip()
        profiles = voice_cfg.get("engine_profiles")
        if not isinstance(profiles, dict):
            profiles = DEFAULT_CONFIG["voice"]["engine_profiles"]
        other_hotkeys = {
            str(p.get("hotkey", "")).strip().lower()
            for k, p in profiles.items()
            if k != engine and isinstance(p, dict) and str(p.get("hotkey", "")).strip()
        }
        if (
            raw_stop
            and raw_stop.lower() != resolved_hotkey.lower()
            and raw_stop.lower() not in other_hotkeys
        ):
            return raw_stop
        return resolved_hotkey

    def _publish_lifecycle(
        self,
        phase: str,
        *,
        engine: str,
        hotkey: str,
        style: str = "hold",
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "phase": phase,
            "engine": engine,
            "hotkey": hotkey,
            "style": style,
        }
        if extra:
            payload.update(extra)
        self._bus.publish("voice.lifecycle", payload)

    def _on_ble_disconnected(self, _topic: str, payload: dict[str, Any]) -> None:
        reason = str(payload.get("reason") or "ble_disconnected")
        with self._lock:
            was_active = self._active
            if was_active:
                logger.warning("录音期间蓝牙断开，执行安全停止 reason=%s", reason)
                self._cancel_timer_locked()
                self._active = False
                self._session_id += 1

                engine, resolved_hotkey, resolved_style = resolve_voice_binding(self._config)
                active_engine = self._active_engine or engine
                active_style = self._active_style or resolved_style
                self._active_engine = None

                # 结束输入法收音，防止输入法卡在收音界面或修饰键卡死
                held = self._held_ime_hotkey
                self._held_ime_hotkey = None
                effective_hotkey = held or resolved_hotkey
                if held is not None and hasattr(self._hotkey_sender, "release_hotkey"):
                    try:
                        self._hotkey_sender.release_hotkey(held)
                    except Exception:
                        logger.exception("断连恢复时释放按住快捷键失败")
                else:
                    stop_hotkey = self._resolve_stop_hotkey_locked(engine, resolved_hotkey)
                    effective_hotkey = stop_hotkey
                    if stop_hotkey:
                        try:
                            self._hotkey_sender.send_hotkey(stop_hotkey)
                        except Exception:
                            logger.exception("断连恢复时发送停止快捷键失败")

                # 释放音频输出流
                self._safe_close_audio_sink()
                self._play_beep_async(_STOP_BEEP_FREQ, _STOP_BEEP_MS)

                self._app_state = AppState.DISCONNECTED
                self._bus.publish(
                    "state.changed",
                    {
                        "state": AppState.DISCONNECTED,
                        "detail": {"reason": reason, "was_recording": True},
                    },
                )
                self._publish_lifecycle(
                    "stopped",
                    engine=active_engine,
                    hotkey=effective_hotkey,
                    style=active_style,
                    extra={"reason": reason, "was_recording": True},
                )
            else:
                self._app_state = AppState.DISCONNECTED

    def _on_audio_level(self, _topic: str, payload: dict[str, Any]) -> None:
        if not self._active:
            return
        # 非阻塞尝试获取锁，绝不阻塞 BLE 音频推流线程
        if not self._lock.acquire(blocking=False):
            return
        try:
            if not self._active:
                return
            auto_stop_sec = float(self._voice_cfg().get("auto_stop_silence_sec", 0.0) or 0.0)
            if auto_stop_sec <= 0.0:
                return

            rms = float(payload.get("rms", 0.0) or 0.0)
            now = self._monotonic()
            if rms >= self._silence_threshold:
                self._last_sound_ts = now
                return

            if now - self._last_sound_ts >= auto_stop_sec:
                logger.info("检测到持续静音 %.2fs，自动结束语音输入", now - self._last_sound_ts)
                self._stop_voice_locked(reason="silence_timeout")
        finally:
            self._lock.release()

    def _safe_close_audio_sink(self) -> None:
        if self._audio_sink is None:
            return
        if not self._audio_cfg().get("release_stream_when_idle", True):
            return
        try:
            self._audio_sink.close()
        except Exception:
            logger.exception("关闭 audio_sink 失败")

    def _cancel_gesture_if_needed_locked(self) -> None:
        if self._app_state in (AppState.GESTURE_ARMED, AppState.GESTURE_DIR):
            if self._gesture_cancel_cb is not None:
                try:
                    self._gesture_cancel_cb()
                except Exception:
                    logger.exception("调用手势取消回调失败")
            self._bus.publish("gesture.cancel", {"reason": "voice_start"})

    def start_voice(self, trigger_key: str = "manual") -> bool:
        """主动开启语音输入。"""
        with self._lock:
            if self._closed or self._active:
                return False
            return self._start_voice_locked(trigger_key=trigger_key)

    def stop_voice(self, reason: str = "manual") -> bool:
        """主动结束语音输入。"""
        with self._lock:
            if not self._active:
                return False
            return self._stop_voice_locked(reason=reason)

    def toggle_voice(self, trigger_key: str = "manual") -> bool:
        """切换语音输入开关。"""
        with self._lock:
            if self._active:
                return self._stop_voice_locked(reason="user_toggle")
            return self._start_voice_locked(trigger_key=trigger_key)

    def _start_voice_locked(self, trigger_key: str) -> bool:
        voice_cfg = self._voice_cfg()
        engine, trigger_hotkey, hotkey_style = resolve_voice_binding(self._config)

        # 0. 发布触发阶段生命周期事件（供引导向导实时检查卡响应）
        self._publish_lifecycle(
            "triggered",
            engine=engine,
            hotkey=trigger_hotkey,
            style=hotkey_style,
            extra={"trigger_key": trigger_key},
        )

        # 1. 若处于手势态，先取消手势
        self._cancel_gesture_if_needed_locked()

        # 2. 打开音频输出（VB-Cable）
        if self._audio_sink is not None:
            try:
                self._audio_sink.open()
            except Exception as exc:
                logger.exception("打开 audio_sink 失败，中止语音启动")
                self._app_state = AppState.ERROR
                self._bus.publish(
                    "state.changed",
                    {"state": AppState.ERROR, "detail": {"reason": f"audio_open_failed: {exc}"}},
                )
                self._publish_lifecycle(
                    "stopped",
                    engine=engine,
                    hotkey=trigger_hotkey,
                    style=hotkey_style,
                    extra={"reason": "audio_open_failed"},
                )
                return False

        # 3. 发送 BLE 0xD0 开启鼠标麦克风推流
        if self._ble_client is not None:
            try:
                started = self._ble_client.start_speech()
            except Exception as exc:
                logger.exception("BLE start_speech 调用异常，回滚 audio_sink")
                self._safe_close_audio_sink()
                self._app_state = AppState.ERROR
                self._bus.publish(
                    "state.changed",
                    {"state": AppState.ERROR, "detail": {"reason": f"ble_start_failed: {exc}"}},
                )
                self._publish_lifecycle(
                    "stopped",
                    engine=engine,
                    hotkey=trigger_hotkey,
                    style=hotkey_style,
                    extra={"reason": "ble_start_failed"},
                )
                return False
            if started is False:
                logger.warning("BLE start_speech 返回 False，回滚 audio_sink")
                self._safe_close_audio_sink()
                self._app_state = AppState.ERROR
                self._bus.publish(
                    "state.changed",
                    {
                        "state": AppState.ERROR,
                        "detail": {
                            "reason": "ble_start_speech_rejected",
                            "message": "开启鼠标麦克风失败，请重试",
                        },
                    },
                )
                self._publish_lifecycle(
                    "stopped",
                    engine=engine,
                    hotkey=trigger_hotkey,
                    style=hotkey_style,
                    extra={"reason": "ble_start_speech_rejected"},
                )
                return False

        # 4. 后台播放轻柔高音提示
        self._play_beep_async(_START_BEEP_FREQ, _START_BEEP_MS)

        # 5. 等待音频管线预热
        start_delay_ms = max(0, int(voice_cfg.get("start_delay_ms", 120) or 0))
        if start_delay_ms > 0:
            self._sleep(start_delay_ms / 1000.0)

        # 6. 触发输入法语音快捷键（hold 模式按住不放适配微信/豆包/Chatterfly；tap 模式点按开关）
        if trigger_hotkey:
            try:
                if hotkey_style == "hold" and hasattr(self._hotkey_sender, "press_hotkey"):
                    self._hotkey_sender.press_hotkey(trigger_hotkey)
                    self._held_ime_hotkey = trigger_hotkey
                    logger.info(
                        "语音输入已开启(engine=%s)：已按下并保持输入法快捷键 %r (style=hold)",
                        engine,
                        trigger_hotkey,
                    )
                else:
                    self._hotkey_sender.send_hotkey(trigger_hotkey)
                    self._held_ime_hotkey = None
                    logger.info(
                        "语音输入已开启(engine=%s)：已点按发送输入法快捷键 %r (style=tap)",
                        engine,
                        trigger_hotkey,
                    )
            except Exception:
                logger.exception("发送输入法唤醒快捷键失败 hotkey=%r", trigger_hotkey)

        # 7. 更新状态并发布事件
        self._active = True
        self._active_engine = engine
        self._active_hotkey = trigger_hotkey
        self._active_style = hotkey_style
        self._session_id += 1
        self._last_sound_ts = self._monotonic()
        self._app_state = AppState.VOICE_ACTIVE
        self._bus.publish(
            "state.changed",
            {
                "state": AppState.VOICE_ACTIVE,
                "detail": {
                    "trigger_key": trigger_key,
                    "engine": engine,
                    "hotkey": trigger_hotkey,
                    "hotkey_style": hotkey_style,
                },
            },
        )
        self._publish_lifecycle(
            "streaming",
            engine=engine,
            hotkey=trigger_hotkey,
            style=hotkey_style,
            extra={"trigger_key": trigger_key},
        )

        # 8. 启动最长时长兜底定时器
        max_duration_sec = float(voice_cfg.get("max_duration_sec", 60) or 0)
        self._start_max_duration_timer_locked(self._session_id, max_duration_sec)
        return True

    def _stop_voice_locked(self, reason: str) -> bool:
        voice_cfg = self._voice_cfg()
        engine, resolved_hotkey, resolved_style = resolve_voice_binding(self._config)
        active_engine = self._active_engine or engine
        active_style = self._active_style or resolved_style

        self._cancel_timer_locked()
        self._active = False
        self._active_engine = None
        self._session_id += 1

        stop_tail_ms = max(0, int(voice_cfg.get("stop_tail_ms", 250) or 0))
        held = self._held_ime_hotkey
        self._held_ime_hotkey = None
        effective_hotkey = held or resolved_hotkey

        if held is not None and hasattr(self._hotkey_sender, "release_hotkey"):
            # 按住模式：先等待尾音送入 VB-Cable，再松开快捷键触发输入法识别上屏
            if stop_tail_ms > 0:
                self._sleep(stop_tail_ms / 1000.0)
            try:
                self._hotkey_sender.release_hotkey(held)
                logger.info("语音输入已结束(%s)：已释放输入法快捷键 %r", reason, held)
            except Exception:
                logger.exception("释放输入法快捷键失败 hotkey=%r", held)
        else:
            # 点按模式：发送结束热键后再等待尾音窗口
            stop_hotkey = self._resolve_stop_hotkey_locked(engine, resolved_hotkey)
            effective_hotkey = stop_hotkey
            if stop_hotkey:
                try:
                    self._hotkey_sender.send_hotkey(stop_hotkey)
                    logger.info("语音输入已结束(%s)：已点按发送停止快捷键 %r", reason, stop_hotkey)
                except Exception:
                    logger.exception("发送输入法停止快捷键失败 hotkey=%r", stop_hotkey)
            if stop_tail_ms > 0:
                self._sleep(stop_tail_ms / 1000.0)

        # 3. 发送 BLE 0xD1 停止推流
        if self._ble_client is not None:
            try:
                self._ble_client.stop_speech()
            except Exception:
                logger.exception("BLE stop_speech 调用异常")

        # 4. 关闭 audio_sink（释放 VB-Cable 以便与 SayAll 交替使用）
        self._safe_close_audio_sink()

        # 5. 后台播放轻柔低音提示
        self._play_beep_async(_STOP_BEEP_FREQ, _STOP_BEEP_MS)

        # 6. 发布待机状态与生命周期停止事件
        self._app_state = AppState.IDLE
        self._bus.publish(
            "state.changed",
            {
                "state": AppState.IDLE,
                "detail": {"reason": reason},
            },
        )
        self._publish_lifecycle(
            "stopped",
            engine=active_engine,
            hotkey=effective_hotkey,
            style=active_style,
            extra={"reason": reason},
        )
        return True

    def close(self) -> None:
        """停止控制器、取消定时器并解除事件总线订阅。"""
        with self._lock:
            self._closed = True
            self._cancel_timer_locked()
            if self._active:
                self._stop_voice_locked(reason="shutdown")
            unsubs = list(self._unsubscribers)
            self._unsubscribers.clear()

        for unsub in unsubs:
            unsub()
