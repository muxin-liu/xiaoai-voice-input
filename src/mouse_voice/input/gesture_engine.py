"""翻译键短按（默认回车）与长按四向鼠标手势引擎（支持可改向 + 回中撤销 + 驻留确认）。

流程：
1. 监听 `ble.key_event`、`config.updated`、`state.changed`、`gesture.cancel`、`ble.disconnected`。
2. 当 `VOICE_ACTIVE` 时忽略翻译键。
3. 当已在 `GESTURE_ARMED` 时，按 `trans_click` 或 `trans_long` 取消手势并退回 `IDLE`。
4. 当 `key == "trans_click"` 且 `translate_click.enabled == True` 且 `trans_click` 不在
   `gesture.trigger_keys` 中时：立即发送 `translate_click.hotkey`（默认 `enter`），
   发布 `translate_click.triggered` 事件，不弹手势 HUD。
5. 当 `gesture.enabled == True` 且 `key in gesture.trigger_keys`（默认 `["trans_long"]`）时：
   - 记录当前光标起点 `(x0, y0)`，进入 `GESTURE_ARMED`，后台 100Hz 轮询光标偏移 `(dx, dy)`：
     - 位移 `hypot(dx, dy) >= deadzone_px` 时按主轴判定方向 `UP`/`DOWN`/`LEFT`/`RIGHT`：
       - 若 `confirm_dwell_ms <= 0`：立即锁定触发（兼容旧行为）；
       - 若 `confirm_dwell_ms > 0`（默认 `420ms`）：进入驻留读条确认；期间若用户滑向另一方向，
         立刻重置进度并切换到新方向；持续驻留至 `progress >= 1.0` 时正式锁定触发快捷键
         （默认 左=ctrl+c, 右=ctrl+v, 上=ctrl+z, 下=shift+enter），短暂展示后自动退回 `IDLE`。
     - 位移回落到死区内（`dist < deadzone_px`）时立刻清空驻留进度并发布 `progress=0.0`，
       支持拉回中心随时撤销或重新选择方向。
     - 超时 `timeout_sec`（默认 `4.0s`）或检测到鼠标左/右键新点击边沿（`cancel_on_click=True`）时
       取消并退回 `IDLE`。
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
from typing import Any, Callable

from mouse_voice.core.config import DEFAULT_CONFIG
from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState, GestureDir
from mouse_voice.input.hotkey_sender import HotkeySender

logger = logging.getLogger(__name__)

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02


_USER32: ctypes.WinDLL | None = None
if sys.platform == "win32":
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _USER32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _USER32.GetCursorPos.restype = wintypes.BOOL
    _USER32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _USER32.GetAsyncKeyState.restype = wintypes.SHORT


def _default_get_cursor_pos() -> tuple[int, int]:
    """调用 Win32 user32.GetCursorPos 获取当前屏幕光标坐标。"""
    if _USER32 is None:
        return (0, 0)
    pt = wintypes.POINT()
    _USER32.GetCursorPos(ctypes.byref(pt))
    return (int(pt.x), int(pt.y))


def _default_get_async_key_state(vk: int) -> int:
    """调用 Win32 user32.GetAsyncKeyState 查询按键实时状态。"""
    if _USER32 is None:
        return 0
    return int(_USER32.GetAsyncKeyState(int(vk))) & 0xFFFF


def resolve_direction(dx: int, dy: int) -> GestureDir:
    """根据屏幕位移 `(dx, dy)` 按主轴判定四向手势方向。

    - `|dx| >= |dy|` 时判定左右（`dx > 0` 为 RIGHT，`dx < 0` 为 LEFT）
    - 否则判定上下（`dy > 0` 为 DOWN，`dy < 0` 为 UP）
    """
    if dx == 0 and dy == 0:
        return GestureDir.NONE
    if abs(dx) >= abs(dy):
        return GestureDir.RIGHT if dx > 0 else GestureDir.LEFT
    return GestureDir.DOWN if dy > 0 else GestureDir.UP


class GestureEngine:
    """基于光标位移与主轴判定的四向手势引擎。"""

    def __init__(
        self,
        event_bus: EventBus,
        config: dict[str, Any],
        hotkey_sender: HotkeySender | None = None,
        *,
        get_cursor_pos_fn: Callable[[], tuple[int, int]] | None = None,
        get_async_key_state_fn: Callable[[int], int] | None = None,
        poll_interval_sec: float = 0.01,
        feedback_hold_sec: float = 0.25,
        monotonic_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._bus = event_bus
        self._config: dict[str, Any] = copy.deepcopy(config) if isinstance(config, dict) else copy.deepcopy(DEFAULT_CONFIG)
        self._hotkey_sender = hotkey_sender or HotkeySender()

        self._get_cursor_pos = get_cursor_pos_fn or _default_get_cursor_pos
        self._get_async_key_state = get_async_key_state_fn or _default_get_async_key_state
        self._poll_interval_sec = max(0.001, float(poll_interval_sec))
        self._feedback_hold_sec = max(0.0, float(feedback_hold_sec))
        self._monotonic = monotonic_fn or time.monotonic
        self._sleep = sleep_fn

        self._lock = threading.RLock()
        self._app_state = AppState.IDLE
        self._armed = False
        self._session_id = 0
        self._stop_event: threading.Event | None = None
        self._poll_thread: threading.Thread | None = None
        self._closed = False

        self._unsubscribers: list[Callable[[], None]] = [
            self._bus.subscribe("ble.key_event", self._on_key_event),
            self._bus.subscribe("config.updated", self._on_config_updated),
            self._bus.subscribe("state.changed", self._on_state_changed),
            self._bus.subscribe("gesture.cancel", self._on_gesture_cancel),
            self._bus.subscribe("ble.disconnected", self._on_ble_disconnected),
        ]

    @property
    def is_armed(self) -> bool:
        with self._lock:
            return self._armed

    def _gesture_cfg(self) -> dict[str, Any]:
        default_gesture = copy.deepcopy(DEFAULT_CONFIG["gesture"])
        cfg = self._config.get("gesture")
        if not isinstance(cfg, dict):
            return default_gesture
        merged = dict(default_gesture)
        merged.update(cfg)
        if isinstance(cfg.get("actions"), dict):
            actions = copy.deepcopy(default_gesture["actions"])
            for k, v in cfg["actions"].items():
                if isinstance(v, dict):
                    actions[k] = dict(v)
            merged["actions"] = actions
        return merged

    def _translate_click_cfg(self) -> dict[str, Any]:
        default_tc = copy.deepcopy(DEFAULT_CONFIG["translate_click"])
        cfg = self._config.get("translate_click")
        if not isinstance(cfg, dict):
            return default_tc
        merged = dict(default_tc)
        merged.update(cfg)
        return merged

    def _wait(self, stop_event: threading.Event, seconds: float) -> bool:
        """等待指定时长；若提供了自定义 sleep_fn 则使用之。返回 True 表示已中断。"""
        if seconds <= 0:
            return stop_event.is_set()
        if self._sleep is not None:
            self._sleep(seconds)
            return stop_event.is_set()
        return stop_event.wait(seconds)

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        new_cfg = payload.get("config")
        if isinstance(new_cfg, dict):
            with self._lock:
                self._config = copy.deepcopy(new_cfg)
                if not self._gesture_cfg().get("enabled", True) and self._armed:
                    self._cancel_locked(publish_idle=True, reason="gesture_disabled")

    def _on_state_changed(self, _topic: str, payload: dict[str, Any]) -> None:
        state = payload.get("state")
        if not isinstance(state, AppState):
            return
        with self._lock:
            self._app_state = state
            if state in (AppState.VOICE_ACTIVE, AppState.DISCONNECTED, AppState.ERROR):
                # 外部状态切换为录音/断连/错误时静默终止当前手势轮询
                self._cancel_locked(publish_idle=False, reason=f"state_{state.value}")

    def _on_gesture_cancel(self, _topic: str, payload: dict[str, Any]) -> None:
        reason = str(payload.get("reason") or "gesture_cancelled")
        publish_idle = reason != "voice_start"
        with self._lock:
            self._cancel_locked(publish_idle=publish_idle, reason=reason)

    def _on_ble_disconnected(self, _topic: str, _payload: dict[str, Any]) -> None:
        with self._lock:
            self._app_state = AppState.DISCONNECTED
            self._cancel_locked(publish_idle=False, reason="ble_disconnected")

    def _on_key_event(self, _topic: str, payload: dict[str, Any]) -> None:
        key = payload.get("key")
        if not isinstance(key, str):
            return

        click_action: tuple[str, str] | None = None
        with self._lock:
            if self._closed:
                return
            if self._app_state == AppState.VOICE_ACTIVE:
                logger.debug("录音进行中，忽略翻译键事件 key=%s", key)
                return

            gcfg = self._gesture_cfg()
            trigger_keys = gcfg.get("trigger_keys", ["trans_long"])

            # 已在 GESTURE_ARMED 时按 trans_click 或 trans_long -> 取消手势并退回 IDLE
            if self._armed:
                if key in ("trans_click", "trans_long") or key in trigger_keys:
                    self._cancel_locked(publish_idle=True, reason="gesture_cancelled")
                return

            # 侧边翻译键短按（trans_click）与长按四向手势分离：立即发送自定义键（默认回车），不弹 HUD
            if key == "trans_click" and key not in trigger_keys:
                tc_cfg = self._translate_click_cfg()
                if tc_cfg.get("enabled", True):
                    label = str(tc_cfg.get("label", "回车") or "")
                    hotkey = str(tc_cfg.get("hotkey", "enter") or "").strip()
                    click_action = (label, hotkey)
            else:
                if not gcfg.get("enabled", True):
                    return
                if key not in trigger_keys:
                    return
                self._arm_locked(gcfg)
                return

        if click_action is not None:
            label, hotkey = click_action
            if hotkey:
                try:
                    self._hotkey_sender.send_hotkey(hotkey)
                except Exception:
                    logger.exception("执行翻译键短按快捷键失败 hotkey=%r", hotkey)
            self._bus.publish(
                "translate_click.triggered",
                {
                    "label": label,
                    "hotkey": hotkey,
                },
            )

    def cancel(self, *, publish_idle: bool = True, reason: str = "gesture_cancelled") -> bool:
        """手动取消当前激活的手势监听。"""
        with self._lock:
            return self._cancel_locked(publish_idle=publish_idle, reason=reason)

    def _cancel_locked(self, *, publish_idle: bool, reason: str) -> bool:
        was_active = self._armed or self._app_state == AppState.GESTURE_DIR
        self._armed = False
        self._session_id += 1
        if self._stop_event is not None:
            self._stop_event.set()
            self._stop_event = None

        if publish_idle and was_active:
            self._app_state = AppState.IDLE
            self._bus.publish(
                "state.changed",
                {
                    "state": AppState.IDLE,
                    "detail": {"reason": reason},
                },
            )
        return was_active

    def _arm_locked(self, gcfg: dict[str, Any]) -> None:
        # 终止任何残余的展示态线程
        if self._stop_event is not None:
            self._stop_event.set()

        origin = self._get_cursor_pos()
        actions = copy.deepcopy(gcfg.get("actions", {}))
        deadzone_px = max(1, int(gcfg.get("deadzone_px", 50)))
        confirm_dwell_ms = max(0, min(1200, int(gcfg.get("confirm_dwell_ms", 420))))
        timeout_sec = max(0.05, float(gcfg.get("timeout_sec", 4.0)))
        cancel_on_click = bool(gcfg.get("cancel_on_click", True))

        self._session_id += 1
        session_id = self._session_id
        self._armed = True
        self._app_state = AppState.GESTURE_ARMED
        stop_event = threading.Event()
        self._stop_event = stop_event

        # 在进入轮询前记录初始左右键状态，用于上升沿检测
        init_lbtn = bool(self._get_async_key_state(VK_LBUTTON) & 0x8000) if cancel_on_click else False
        init_rbtn = bool(self._get_async_key_state(VK_RBUTTON) & 0x8000) if cancel_on_click else False

        self._bus.publish(
            "state.changed",
            {
                "state": AppState.GESTURE_ARMED,
                "detail": {
                    "origin": origin,
                    "actions": actions,
                    "deadzone_px": deadzone_px,
                    "confirm_dwell_ms": confirm_dwell_ms,
                },
            },
        )

        thread = threading.Thread(
            target=self._poll_loop,
            args=(
                session_id,
                stop_event,
                origin,
                actions,
                deadzone_px,
                confirm_dwell_ms,
                timeout_sec,
                cancel_on_click,
                init_lbtn,
                init_rbtn,
            ),
            name=f"gesture-poll-{session_id}",
            daemon=True,
        )
        self._poll_thread = thread
        thread.start()

    def _poll_loop(
        self,
        session_id: int,
        stop_event: threading.Event,
        origin: tuple[int, int],
        actions: dict[str, dict[str, str]],
        deadzone_px: int,
        confirm_dwell_ms: int,
        timeout_sec: float,
        cancel_on_click: bool,
        prev_lbtn: bool,
        prev_rbtn: bool,
    ) -> None:
        x0, y0 = origin
        start_ts = self._monotonic()
        preview_min_px = min(12.0, deadzone_px * 0.25)
        dwell_dir: GestureDir | None = None
        dwell_start_ts: float | None = None
        last_preview: tuple[GestureDir, int, int, float] | None = None

        while not stop_event.is_set():
            with self._lock:
                if not self._armed or self._session_id != session_id:
                    return

            now = self._monotonic()

            # 1. 超时检查
            if now - start_ts >= timeout_sec:
                with self._lock:
                    if self._armed and self._session_id == session_id:
                        self._armed = False
                        self._app_state = AppState.IDLE
                        self._bus.publish(
                            "state.changed",
                            {"state": AppState.IDLE, "detail": {"reason": "gesture_timeout"}},
                        )
                return

            # 2. 鼠标左/右键点击取消（上升沿检测）
            if cancel_on_click:
                try:
                    curr_lbtn = bool(self._get_async_key_state(VK_LBUTTON) & 0x8000)
                    curr_rbtn = bool(self._get_async_key_state(VK_RBUTTON) & 0x8000)
                except Exception:
                    curr_lbtn = False
                    curr_rbtn = False

                if (curr_lbtn and not prev_lbtn) or (curr_rbtn and not prev_rbtn):
                    with self._lock:
                        if self._armed and self._session_id == session_id:
                            self._armed = False
                            self._app_state = AppState.IDLE
                            self._bus.publish(
                                "state.changed",
                                {"state": AppState.IDLE, "detail": {"reason": "gesture_click_cancelled"}},
                            )
                    return
                prev_lbtn, prev_rbtn = curr_lbtn, curr_rbtn

            # 3. 采样光标位置并计算位移
            try:
                x, y = self._get_cursor_pos()
            except Exception:
                logger.exception("读取光标位置失败")
                if self._wait(stop_event, self._poll_interval_sec):
                    return
                continue

            dx = int(x) - x0
            dy = int(y) - y0
            dist = math.hypot(dx, dy)

            # 4. 超过死区阈值 -> 驻留确认（支持随时改向）或即时触发（confirm_dwell_ms <= 0）
            if dist >= deadzone_px:
                curr_dir = resolve_direction(dx, dy)
                action = actions.get(curr_dir.value, {}) if isinstance(actions, dict) else {}
                label = str(action.get("label", ""))
                hotkey = str(action.get("hotkey", ""))

                should_trigger = False
                if confirm_dwell_ms <= 0:
                    progress = 1.0
                    should_trigger = True
                else:
                    if curr_dir != dwell_dir:
                        # 刚进入方向或用户滑错方向立刻换向：立即重置驻留计时
                        dwell_dir = curr_dir
                        dwell_start_ts = now
                        progress = 0.0
                    else:
                        elapsed_sec = max(0.0, now - (dwell_start_ts if dwell_start_ts is not None else now))
                        progress = min(1.0, elapsed_sec / (confirm_dwell_ms / 1000.0))

                    rounded_progress = round(progress, 3)
                    preview_key = (curr_dir, dx, dy, rounded_progress)
                    if preview_key != last_preview:
                        last_preview = preview_key
                        self._bus.publish(
                            "gesture.preview",
                            {
                                "dir": curr_dir,
                                "label": label,
                                "hotkey": hotkey,
                                "dx": dx,
                                "dy": dy,
                                "progress": rounded_progress,
                                "dwell_ms": confirm_dwell_ms,
                            },
                        )

                    if progress >= 1.0:
                        should_trigger = True

                if should_trigger:
                    with self._lock:
                        if not self._armed or self._session_id != session_id:
                            return
                        self._armed = False
                        self._app_state = AppState.GESTURE_DIR

                    self._bus.publish(
                        "state.changed",
                        {
                            "state": AppState.GESTURE_DIR,
                            "detail": {
                                "dir": curr_dir,
                                "label": label,
                                "hotkey": hotkey,
                                "dx": dx,
                                "dy": dy,
                                "progress": 1.0,
                                "dwell_ms": confirm_dwell_ms,
                            },
                        },
                    )
                    self._bus.publish(
                        "gesture.triggered",
                        {
                            "dir": curr_dir,
                            "label": label,
                            "hotkey": hotkey,
                            "progress": 1.0,
                            "dwell_ms": confirm_dwell_ms,
                        },
                    )

                    if hotkey:
                        try:
                            self._hotkey_sender.send_hotkey(hotkey)
                        except Exception:
                            logger.exception("执行手势快捷键失败 dir=%s hotkey=%r", curr_dir.value, hotkey)

                    # 短暂展示命中方向，随后自动退回 IDLE（若期间未被打断）
                    if self._wait(stop_event, self._feedback_hold_sec):
                        return

                    with self._lock:
                        if self._session_id == session_id and self._app_state == AppState.GESTURE_DIR:
                            self._app_state = AppState.IDLE
                            self._bus.publish(
                                "state.changed",
                                {
                                    "state": AppState.IDLE,
                                    "detail": {
                                        "reason": "gesture_completed",
                                        "dir": curr_dir,
                                    },
                                },
                            )
                    return

                if self._wait(stop_event, self._poll_interval_sec):
                    return
                continue

            # 5. 回到死区内：立即清空驻留进度（支持回中撤销/犹豫重选）
            dwell_dir = None
            dwell_start_ts = None

            if dist >= preview_min_px:
                preview_dir = resolve_direction(dx, dy)
                action = actions.get(preview_dir.value, {}) if isinstance(actions, dict) else {}
                preview_label = str(action.get("label", ""))
                preview_hotkey = str(action.get("hotkey", ""))
            else:
                preview_dir = GestureDir.NONE
                preview_label = ""
                preview_hotkey = ""

            preview_key = (preview_dir, dx, dy, 0.0)
            if preview_key != last_preview:
                last_preview = preview_key
                self._bus.publish(
                    "gesture.preview",
                    {
                        "dir": preview_dir,
                        "label": preview_label,
                        "hotkey": preview_hotkey,
                        "dx": dx,
                        "dy": dy,
                        "progress": 0.0,
                        "dwell_ms": confirm_dwell_ms,
                    },
                )

            if self._wait(stop_event, self._poll_interval_sec):
                return

    def close(self) -> None:
        """停止手势引擎、结束轮询线程并解除事件总线订阅。"""
        with self._lock:
            self._closed = True
            self._cancel_locked(publish_idle=False, reason="shutdown")
            thread = self._poll_thread
            self._poll_thread = None
            unsubs = list(self._unsubscribers)
            self._unsubscribers.clear()

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)

        for unsub in unsubs:
            unsub()
