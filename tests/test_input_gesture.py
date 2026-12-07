"""单元测试：组合键发送器、语音控制器与四向鼠标手势引擎。

所有测试均注入 mock 依赖（不触发任何真实 Win32 键盘/鼠标操作或蜂鸣音）。
"""

from __future__ import annotations

import copy
import ctypes
from pathlib import Path
import sys
import threading
import time
import unittest

# 确保可直接以 `py -3.13 -m unittest` 从项目根目录导入 src/
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _PROJECT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from mouse_voice.core.config import DEFAULT_CONFIG, apply_voice_engine
from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState, GestureDir
from mouse_voice.input.gesture_engine import GestureEngine, VK_LBUTTON, VK_RBUTTON, resolve_direction
from mouse_voice.input.hotkey_sender import (
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_SCANCODE,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_LWIN,
    VK_RCONTROL,
    VK_RMENU,
    HotkeySender,
    KeyEvent,
    _INPUT,
    _build_keybd_input,
    parse_hotkey,
)
from mouse_voice.input.voice_controller import VoiceController


class FakeClock:
    """可控单调时钟，用于测试防抖与静音超时。"""

    def __init__(self, start: float = 100.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


class MockHotkeySender:
    """记录快捷键发送历史而不触碰真实系统输入。"""

    def __init__(self, calls: list[tuple[str, str]] | None = None) -> None:
        self.sent: list[str] = []
        self._calls = calls
        self.event = threading.Event()

    def send_hotkey(self, hotkey: str, hold_ms: int | None = None) -> bool:
        self.sent.append(hotkey)
        if self._calls is not None:
            self._calls.append(("hotkey", hotkey))
        self.event.set()
        return True


class MockHoldCapableHotkeySender(MockHotkeySender):
    """同时支持 press_hotkey / release_hotkey / send_hotkey 的模拟发送器。"""

    def __init__(self, calls: list[tuple[str, str]] | None = None) -> None:
        super().__init__(calls)
        self.pressed: list[str] = []
        self.released: list[str] = []

    def press_hotkey(self, hotkey: str) -> bool:
        self.pressed.append(hotkey)
        if self._calls is not None:
            self._calls.append(("press", hotkey))
        self.event.set()
        return True

    def release_hotkey(self, hotkey: str | None = None) -> bool:
        self.released.append(hotkey or "")
        if self._calls is not None:
            self._calls.append(("release", hotkey or ""))
        self.event.set()
        return True


class MockBleClient:
    """模拟 BLE 客户端 0xD0 / 0xD1 推流控制。"""

    def __init__(self, calls: list[tuple[str, str]] | None = None, *, start_result: bool = True) -> None:
        self._calls = calls
        self.start_result = start_result
        self.start_count = 0
        self.stop_count = 0

    def start_speech(self) -> bool:
        self.start_count += 1
        if self._calls is not None:
            self._calls.append(("ble", "start_speech"))
        return self.start_result

    def stop_speech(self) -> bool:
        self.stop_count += 1
        if self._calls is not None:
            self._calls.append(("ble", "stop_speech"))
        return True


class MockAudioSink:
    """模拟 VB-Cable 音频输出管线。"""

    def __init__(self, calls: list[tuple[str, str]] | None = None) -> None:
        self._calls = calls
        self.open_count = 0
        self.close_count = 0
        self.is_open = False

    def open(self) -> None:
        self.open_count += 1
        self.is_open = True
        if self._calls is not None:
            self._calls.append(("audio", "open"))

    def close(self) -> None:
        self.close_count += 1
        self.is_open = False
        if self._calls is not None:
            self._calls.append(("audio", "close"))


def _wait_until(predicate, timeout: float = 1.5, interval: float = 0.005) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class TestHotkeySender(unittest.TestCase):
    """组合键解析与 SendInput 序列测试。"""

    def test_win32_input_struct_size(self) -> None:
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(_INPUT), expected)

    def test_lctrl_lwin_order_and_flags(self) -> None:
        recorded: list[KeyEvent] = []
        sleeps: list[float] = []

        def fake_send(events):
            recorded.extend(events)
            return len(events)

        def fake_map_vk(vk: int) -> int:
            return {VK_LCONTROL: 0x1D, VK_LWIN: 0x5B}.get(vk, 0)

        sender = HotkeySender(
            hold_ms=40,
            step_delay_ms=5,
            send_input_fn=fake_send,
            map_vk_fn=fake_map_vk,
            sleep_fn=sleeps.append,
        )

        # 无论写作 lctrl+lwin 还是反写 LWin + LCtrl，均保证 lctrl 先按、lwin 先释放
        for expr in ("lctrl+lwin", "LWin + LCtrl"):
            recorded.clear()
            sleeps.clear()
            ok = sender.send_hotkey(expr)
            self.assertTrue(ok)
            self.assertEqual(len(recorded), 4)

            # 1. lctrl DOWN（物理扫描码 0x1D + KEYEVENTF_SCANCODE，底层 wVk=0）
            self.assertEqual(recorded[0].vk, VK_LCONTROL)
            self.assertFalse(recorded[0].is_up)
            self.assertFalse(recorded[0].extended)
            self.assertTrue(recorded[0].use_scancode)
            self.assertEqual(recorded[0].scan, 0x1D)
            self.assertEqual(recorded[0].flags, KEYEVENTF_SCANCODE)
            ki0 = _build_keybd_input(recorded[0])
            self.assertEqual(ki0.wVk, 0)
            self.assertEqual(ki0.wScan, 0x1D)
            self.assertEqual(ki0.dwFlags, KEYEVENTF_SCANCODE)

            # 2. lwin DOWN（必须带 KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY）
            self.assertEqual(recorded[1].vk, VK_LWIN)
            self.assertFalse(recorded[1].is_up)
            self.assertTrue(recorded[1].extended)
            self.assertTrue(recorded[1].use_scancode)
            self.assertEqual(recorded[1].scan, 0x5B)
            self.assertEqual(recorded[1].flags, KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY)
            ki1 = _build_keybd_input(recorded[1])
            self.assertEqual(ki1.wVk, 0)
            self.assertEqual(ki1.wScan, 0x5B)
            self.assertEqual(ki1.dwFlags, KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY)

            # 3. lwin UP（必须先于 lctrl 释放，防止触发开始菜单）
            self.assertEqual(recorded[2].vk, VK_LWIN)
            self.assertTrue(recorded[2].is_up)
            self.assertTrue(recorded[2].extended)
            self.assertEqual(
                recorded[2].flags,
                KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP,
            )

            # 4. lctrl UP
            self.assertEqual(recorded[3].vk, VK_LCONTROL)
            self.assertTrue(recorded[3].is_up)
            self.assertFalse(recorded[3].extended)
            self.assertEqual(recorded[3].flags, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP)

            # 验证保持时长包含 40ms
            self.assertIn(0.04, sleeps)

    def test_common_hotkeys_parsing_and_sequence(self) -> None:
        recorded: list[KeyEvent] = []
        sender = HotkeySender(
            hold_ms=20,
            step_delay_ms=0,
            send_input_fn=lambda evs: (recorded.extend(evs), len(evs))[1],
            map_vk_fn=lambda vk: vk & 0xFF,
            sleep_fn=lambda _s: None,
        )

        # ctrl+c
        self.assertTrue(sender.send_hotkey("ctrl+c"))
        self.assertEqual(
            [(e.vk, e.is_up) for e in recorded],
            [(VK_LCONTROL, False), (0x43, False), (0x43, True), (VK_LCONTROL, True)],
        )

        # alt+tab
        recorded.clear()
        self.assertTrue(sender.send_hotkey("alt+tab"))
        self.assertEqual(
            [(e.vk, e.is_up) for e in recorded],
            [(VK_LMENU, False), (0x09, False), (0x09, True), (VK_LMENU, True)],
        )

        # 右侧修饰键与扩展键
        specs = parse_hotkey("rctrl+ralt+delete")
        self.assertEqual([s.vk for s in specs], [VK_RCONTROL, VK_RMENU, 0x2E])
        self.assertTrue(all(s.extended for s in specs))

        # 常用功能键、方向键、数字键、控制键
        self.assertEqual([s.vk for s in parse_hotkey("shift+f12")], [VK_LSHIFT, 0x7B])
        self.assertEqual([s.vk for s in parse_hotkey("win+prtsc")], [VK_LWIN, 0x2C])
        self.assertEqual([s.vk for s in parse_hotkey("ctrl+pgup")], [VK_LCONTROL, 0x21])
        self.assertEqual([s.vk for s in parse_hotkey("ctrl+0")], [VK_LCONTROL, 0x30])
        self.assertEqual([s.vk for s in parse_hotkey("esc")], [0x1B])
        self.assertEqual([s.vk for s in parse_hotkey("enter")], [0x0D])
        self.assertEqual([s.vk for s in parse_hotkey("backspace")], [0x08])
        self.assertEqual([s.vk for s in parse_hotkey("space")], [0x20])
        self.assertEqual([s.vk for s in parse_hotkey("home")], [0x24])
        self.assertEqual([s.vk for s in parse_hotkey("end")], [0x23])
        self.assertEqual([s.vk for s in parse_hotkey("pgdn")], [0x22])
        self.assertEqual([s.vk for s in parse_hotkey("left")], [0x25])
        self.assertEqual([s.vk for s in parse_hotkey("up")], [0x26])
        self.assertEqual([s.vk for s in parse_hotkey("right")], [0x27])
        self.assertEqual([s.vk for s in parse_hotkey("down")], [0x28])

    def test_invalid_and_empty_hotkeys(self) -> None:
        for bad in ("", "   ", "ctrl+", "+c", "ctrl+nonexistent_key"):
            with self.assertRaises(ValueError):
                parse_hotkey(bad)

        recorded: list[KeyEvent] = []
        sender = HotkeySender(
            send_input_fn=lambda evs: (recorded.extend(evs), len(evs))[1],
            map_vk_fn=lambda _vk: 0,
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(sender.send_hotkey(""))
        self.assertFalse(sender.send_hotkey("ctrl+unknown_xyz"))
        self.assertEqual(recorded, [])

    def test_exception_releases_already_pressed_keys(self) -> None:
        recorded: list[KeyEvent] = []
        call_idx = 0

        def flaky_send(evs):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 2:
                raise RuntimeError("模拟发送第二个键失败")
            recorded.extend(evs)
            return len(evs)

        sender = HotkeySender(
            hold_ms=10,
            step_delay_ms=0,
            send_input_fn=flaky_send,
            map_vk_fn=lambda _vk: 0,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(RuntimeError):
            sender.send_hotkey("lctrl+lwin")

        # 第 1 个键 lctrl 按下后发生异常，finally 必须只释放 lctrl
        self.assertEqual([(e.vk, e.is_up) for e in recorded], [(VK_LCONTROL, False), (VK_LCONTROL, True)])

    def test_ralt_extended_key_and_shift_enter_sequence(self) -> None:
        recorded: list[KeyEvent] = []
        sender = HotkeySender(
            hold_ms=20,
            step_delay_ms=0,
            hold_step_delay_ms=80,
            send_input_fn=lambda evs: (recorded.extend(evs), len(evs))[1],
            map_vk_fn=lambda _vk: 0,
            sleep_fn=lambda _s: None,
        )

        # 1. ralt (豆包输入法) 必须使用物理扫描码 0x38，wVk=0，且带 KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY
        self.assertTrue(sender.press_hotkey("ralt"))
        self.assertTrue(sender.release_hotkey("ralt"))
        self.assertEqual(len(recorded), 2)
        self.assertEqual(recorded[0].vk, VK_RMENU)
        self.assertEqual(recorded[0].scan, 0x38)
        self.assertFalse(recorded[0].is_up)
        self.assertTrue(recorded[0].extended)
        self.assertTrue(recorded[0].use_scancode)
        self.assertEqual(recorded[0].flags, KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY)
        ki_down = _build_keybd_input(recorded[0])
        self.assertEqual(ki_down.wVk, 0)
        self.assertEqual(ki_down.wScan, 0x38)
        self.assertEqual(ki_down.dwFlags, KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY)

        self.assertEqual(recorded[1].vk, VK_RMENU)
        self.assertEqual(recorded[1].scan, 0x38)
        self.assertTrue(recorded[1].is_up)
        self.assertTrue(recorded[1].extended)
        self.assertTrue(recorded[1].use_scancode)
        self.assertEqual(
            recorded[1].flags,
            KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP,
        )
        ki_up = _build_keybd_input(recorded[1])
        self.assertEqual(ki_up.wVk, 0)
        self.assertEqual(ki_up.wScan, 0x38)
        self.assertEqual(
            ki_up.dwFlags,
            KEYEVENTF_SCANCODE | KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP,
        )

        # 2. shift+enter（手势向下换行）必须精确按 lshift -> enter -> 松 enter -> 松 lshift
        recorded.clear()
        self.assertTrue(sender.send_hotkey("shift+enter"))
        self.assertEqual(
            [(e.vk, e.scan, e.is_up, e.extended, e.use_scancode) for e in recorded],
            [
                (VK_LSHIFT, 0x2A, False, False, True),
                (0x0D, 0x1C, False, False, True),
                (0x0D, 0x1C, True, False, True),
                (VK_LSHIFT, 0x2A, True, False, True),
            ],
        )

    def test_chatterfly_lwin_lalt_scancode_and_80ms_hold_delay(self) -> None:
        recorded: list[KeyEvent] = []
        sleeps: list[float] = []
        sender = HotkeySender(
            send_input_fn=lambda evs: (recorded.extend(evs), len(evs))[1],
            map_vk_fn=lambda _vk: 0,
            sleep_fn=sleeps.append,
        )

        # press_hotkey / release_hotkey 默认 hold_step_delay_ms=80ms，且先按 lalt 再按 lwin
        self.assertTrue(sender.press_hotkey("lwin+lalt"))
        self.assertTrue(sender.release_hotkey("lwin+lalt"))
        self.assertEqual(len(recorded), 4)
        self.assertEqual(
            [(e.vk, e.scan, e.extended, e.is_up, e.use_scancode) for e in recorded],
            [
                (VK_LMENU, 0x38, False, False, True),
                (VK_LWIN, 0x5B, True, False, True),
                (VK_LWIN, 0x5B, True, True, True),
                (VK_LMENU, 0x38, False, True, True),
            ],
        )
        # 按下和释放各等待一次 80ms 和弦间隔
        self.assertEqual(sleeps, [0.08, 0.08])

        # send_hotkey 保持默认快响应 step_delay_ms=10ms + hold_ms=40ms
        recorded.clear()
        sleeps.clear()
        self.assertTrue(sender.send_hotkey("ctrl+c"))
        self.assertEqual(sleeps, [0.01, 0.04, 0.01])

    def test_media_key_fallback_to_vk_without_scancode(self) -> None:
        recorded: list[KeyEvent] = []
        sender = HotkeySender(
            hold_ms=0,
            step_delay_ms=0,
            send_input_fn=lambda evs: (recorded.extend(evs), len(evs))[1],
            map_vk_fn=lambda _vk: 0,
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(sender.send_hotkey("mute"))
        self.assertEqual(len(recorded), 2)
        self.assertFalse(recorded[0].use_scancode)
        self.assertEqual(recorded[0].flags, 0)
        ki_down = _build_keybd_input(recorded[0])
        self.assertEqual(ki_down.wVk, 0xAD)
        self.assertEqual(ki_down.dwFlags, 0)
        ki_up = _build_keybd_input(recorded[1])
        self.assertEqual(ki_up.wVk, 0xAD)
        self.assertEqual(ki_up.dwFlags, KEYEVENTF_KEYUP)


class TestVoiceController(unittest.TestCase):
    """语音控制器生命周期、防抖、断连与超时测试。"""

    def _make_config(self) -> dict:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["voice"]["start_delay_ms"] = 120
        cfg["voice"]["stop_tail_ms"] = 250
        cfg["voice"]["max_duration_sec"] = 60
        return cfg

    def test_toggle_start_and_stop_ordering(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        calls: list[tuple[str, str]] = []
        sleeps: list[float] = []
        beeps: list[tuple[int, int]] = []
        states: list[AppState] = []
        clock = FakeClock()

        ble = MockBleClient(calls)
        sink = MockAudioSink(calls)
        hotkeys = MockHotkeySender(calls)

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            calls.append(("sleep", f"{int(round(sec * 1000))}ms"))

        bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            beep_fn=lambda f, d: beeps.append((f, d)),
            sleep_fn=fake_sleep,
            monotonic_fn=clock.now,
        )
        try:
            # 1. 按下语音键 -> 启动说话
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertTrue(ctrl.is_active)
            self.assertTrue(sink.is_open)
            self.assertEqual(states, [AppState.VOICE_ACTIVE])
            self.assertEqual(
                calls,
                [
                    ("audio", "open"),
                    ("ble", "start_speech"),
                    ("sleep", "120ms"),
                    ("hotkey", "lctrl+lwin"),
                ],
            )
            self.assertTrue(_wait_until(lambda: len(beeps) == 1))

            # 2. 300ms 后再次按语音键 -> 停止说话
            calls.clear()
            clock.advance(0.5)
            bus.publish("ble.key_event", {"key": "voice_long", "code": 0xCC, "sn": 2})
            self.assertFalse(ctrl.is_active)
            self.assertFalse(sink.is_open)
            self.assertEqual(states, [AppState.VOICE_ACTIVE, AppState.IDLE])
            self.assertEqual(
                calls,
                [
                    ("hotkey", "lctrl+lwin"),
                    ("sleep", "250ms"),
                    ("ble", "stop_speech"),
                    ("audio", "close"),
                ],
            )
            self.assertTrue(_wait_until(lambda: len(beeps) == 2))
            # 开始高音 > 结束低音
            self.assertGreater(beeps[0][0], beeps[1][0])
        finally:
            ctrl.close()

    def test_debounce_prevents_double_trigger_within_300ms(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        clock = FakeClock()
        ble = MockBleClient()
        sink = MockAudioSink()
        hotkeys = MockHotkeySender()

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            debounce_ms=300,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
            monotonic_fn=clock.now,
        )
        try:
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertTrue(ctrl.is_active)
            self.assertEqual(ble.start_count, 1)

            # 150ms 后误双触发 -> 忽略
            clock.advance(0.15)
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 2})
            self.assertTrue(ctrl.is_active)
            self.assertEqual(ble.stop_count, 0)
            self.assertEqual(len(hotkeys.sent), 1)

            # 距首次触发满 350ms 后再次触发 -> 正常停止
            clock.advance(0.20)
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 3})
            self.assertFalse(ctrl.is_active)
            self.assertEqual(ble.stop_count, 1)
            self.assertEqual(len(hotkeys.sent), 2)
        finally:
            ctrl.close()

    def test_disconnect_during_recording_recovers_safely(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        clock = FakeClock()
        ble = MockBleClient()
        sink = MockAudioSink()
        hotkeys = MockHotkeySender()
        states: list[tuple[AppState, dict]] = []
        bus.subscribe("state.changed", lambda _t, p: states.append((p["state"], p["detail"])))

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
            monotonic_fn=clock.now,
        )
        try:
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertTrue(ctrl.is_active)
            self.assertTrue(sink.is_open)

            bus.publish("ble.disconnected", {"reason": "link_loss"})
            self.assertFalse(ctrl.is_active)
            self.assertFalse(sink.is_open)
            self.assertEqual(sink.close_count, 1)
            # 断连时也发送停止快捷键，避免输入法一直卡在收音态
            self.assertEqual(hotkeys.sent, ["lctrl+lwin", "lctrl+lwin"])
            self.assertEqual(states[-1][0], AppState.DISCONNECTED)
            self.assertTrue(states[-1][1].get("was_recording"))
        finally:
            ctrl.close()

    def test_max_duration_watchdog_auto_stops(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        cfg["voice"]["max_duration_sec"] = 0.06
        ble = MockBleClient()
        sink = MockAudioSink()
        hotkeys = MockHotkeySender()
        state_events: list[tuple[AppState, dict]] = []
        bus.subscribe("state.changed", lambda _t, p: state_events.append((p["state"], p["detail"])))

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
        )
        try:
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertTrue(ctrl.is_active)

            self.assertTrue(_wait_until(lambda: not ctrl.is_active, timeout=1.0))
            self.assertEqual(ble.stop_count, 1)
            self.assertEqual(sink.close_count, 1)
            self.assertEqual(hotkeys.sent, ["lctrl+lwin", "lctrl+lwin"])
            self.assertEqual(state_events[-1][0], AppState.IDLE)
            self.assertEqual(state_events[-1][1].get("reason"), "max_duration")
        finally:
            ctrl.close()

    def test_auto_stop_on_silence(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        cfg["voice"]["auto_stop_silence_sec"] = 1.0
        clock = FakeClock()
        ble = MockBleClient()
        sink = MockAudioSink()
        hotkeys = MockHotkeySender()
        state_events: list[tuple[AppState, dict]] = []
        bus.subscribe("state.changed", lambda _t, p: state_events.append((p["state"], p["detail"])))

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
            monotonic_fn=clock.now,
            silence_threshold=0.02,
        )
        try:
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertTrue(ctrl.is_active)

            # 0.6s 有说话声 -> 刷新静音计时器
            clock.advance(0.6)
            bus.publish("audio.level", {"rms": 0.15})
            self.assertTrue(ctrl.is_active)

            # 静音 0.8s -> 尚未达 1.0s 阈值
            clock.advance(0.8)
            bus.publish("audio.level", {"rms": 0.005})
            self.assertTrue(ctrl.is_active)

            # 静音累计 1.05s -> 自动结束
            clock.advance(0.25)
            bus.publish("audio.level", {"rms": 0.005})
            self.assertFalse(ctrl.is_active)
            self.assertEqual(state_events[-1][0], AppState.IDLE)
            self.assertEqual(state_events[-1][1].get("reason"), "silence_timeout")
        finally:
            ctrl.close()

    def test_start_voice_cancels_armed_gesture(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        ble = MockBleClient()
        sink = MockAudioSink()
        hotkeys = MockHotkeySender()
        states: list[AppState] = []
        bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))

        gesture = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: (500, 500),
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
            feedback_hold_sec=0.01,
        )
        voice = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
            self.assertTrue(gesture.is_armed)

            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 2})
            self.assertFalse(gesture.is_armed)
            self.assertTrue(voice.is_active)
            # 手势取消不应覆盖 VOICE_ACTIVE 为 IDLE
            self.assertEqual(states[-1], AppState.VOICE_ACTIVE)
        finally:
            voice.close()
            gesture.close()

    def test_voice_engine_profiles_and_lifecycle_events(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        ble = MockBleClient()
        sink = MockAudioSink()
        hotkeys = MockHoldCapableHotkeySender()
        lifecycles: list[dict] = []
        bus.subscribe("voice.lifecycle", lambda _t, p: lifecycles.append(dict(p)))

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            debounce_ms=0,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
        )
        try:
            # 1. 默认微信输入法 (wetype -> lctrl+lwin, hold)
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 2})
            self.assertEqual(hotkeys.pressed, ["lctrl+lwin"])
            self.assertEqual(hotkeys.released, ["lctrl+lwin"])
            self.assertEqual([e["phase"] for e in lifecycles], ["triggered", "streaming", "stopped"])
            self.assertEqual(lifecycles[1]["engine"], "wetype")
            self.assertEqual(lifecycles[1]["hotkey"], "lctrl+lwin")

            # 2. 在向导中为微信输入法修改自定义快捷键 (wetype -> lctrl+lalt, hold)
            lifecycles.clear()
            hotkeys.pressed.clear()
            hotkeys.released.clear()
            cfg2 = apply_voice_engine(copy.deepcopy(cfg), "wetype", custom_hotkey="lctrl+lalt")
            bus.publish("config.updated", {"config": cfg2})
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 3})
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 4})
            self.assertEqual(hotkeys.pressed, ["lctrl+lalt"])
            self.assertEqual(hotkeys.released, ["lctrl+lalt"])
            self.assertEqual(lifecycles[1]["engine"], "wetype")
            self.assertEqual(lifecycles[1]["hotkey"], "lctrl+lalt")

            # 3. 兼容点按模式配置 (tap 模式)
            lifecycles.clear()
            hotkeys.sent.clear()
            cfg3 = apply_voice_engine(
                copy.deepcopy(cfg),
                "wetype",
                custom_hotkey="lwin+h",
                custom_style="tap",
            )
            bus.publish("config.updated", {"config": cfg3})
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 5})
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 6})
            self.assertEqual(hotkeys.sent, ["lwin+h", "lwin+h"])
            self.assertEqual(lifecycles[1]["engine"], "wetype")
            self.assertEqual(lifecycles[1]["hotkey"], "lwin+h")
        finally:
            ctrl.close()

    def test_ble_start_failure_rolls_back_audio_sink(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        ble = MockBleClient(start_result=False)
        sink = MockAudioSink()
        hotkeys = MockHotkeySender()
        states: list[AppState] = []
        bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))

        ctrl = VoiceController(
            bus,
            cfg,
            ble,
            sink,
            hotkeys,
            beep_fn=lambda _f, _d: None,
            sleep_fn=lambda _s: None,
        )
        try:
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertFalse(ctrl.is_active)
            self.assertFalse(sink.is_open)
            self.assertEqual(sink.close_count, 1)
            self.assertEqual(hotkeys.sent, [])
            self.assertEqual(states, [AppState.ERROR])
        finally:
            ctrl.close()


class TestGestureEngine(unittest.TestCase):
    """四向鼠标手势判定、死区过滤、取消与互斥测试。"""

    def _make_config(self, *, confirm_dwell_ms: int = 0) -> dict:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["gesture"]["deadzone_px"] = 50
        cfg["gesture"]["confirm_dwell_ms"] = confirm_dwell_ms
        cfg["gesture"]["timeout_sec"] = 2.0
        cfg["gesture"]["cancel_on_click"] = True
        return cfg

    def test_resolve_direction_rules(self) -> None:
        self.assertEqual(resolve_direction(0, 0), GestureDir.NONE)
        self.assertEqual(resolve_direction(0, -60), GestureDir.UP)
        self.assertEqual(resolve_direction(0, 60), GestureDir.DOWN)
        self.assertEqual(resolve_direction(-60, 0), GestureDir.LEFT)
        self.assertEqual(resolve_direction(60, 0), GestureDir.RIGHT)
        # 边界规则：|dx| >= |dy| 判定左右，|dy| > |dx| 判定上下
        self.assertEqual(resolve_direction(50, -50), GestureDir.RIGHT)
        self.assertEqual(resolve_direction(-50, 50), GestureDir.LEFT)
        self.assertEqual(resolve_direction(49, -50), GestureDir.UP)
        self.assertEqual(resolve_direction(-49, 50), GestureDir.DOWN)

    def test_four_directions_trigger_and_return_idle(self) -> None:
        cases = [
            (GestureDir.LEFT, (440, 500), "ctrl+c", "复制"),
            (GestureDir.RIGHT, (560, 500), "ctrl+v", "粘贴"),
            (GestureDir.UP, (500, 440), "ctrl+z", "撤销"),
            (GestureDir.DOWN, (500, 560), "shift+enter", "换行"),
        ]

        for expected_dir, target_pos, expected_hotkey, expected_label in cases:
            with self.subTest(direction=expected_dir.value):
                bus = EventBus()
                cfg = self._make_config()
                hotkeys = MockHotkeySender()
                pos_holder = [(500, 500)]
                states: list[AppState] = []
                triggered: list[dict] = []

                bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))
                bus.subscribe("gesture.triggered", lambda _t, p: triggered.append(p))

                engine = GestureEngine(
                    bus,
                    cfg,
                    hotkeys,
                    get_cursor_pos_fn=lambda: pos_holder[0],
                    get_async_key_state_fn=lambda _vk: 0,
                    poll_interval_sec=0.005,
                    feedback_hold_sec=0.02,
                )
                try:
                    bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
                    self.assertTrue(engine.is_armed)

                    # 移动光标超过 50px 死区
                    pos_holder[0] = target_pos
                    self.assertTrue(_wait_until(lambda: len(states) >= 3, timeout=1.0))

                    self.assertEqual(states, [AppState.GESTURE_ARMED, AppState.GESTURE_DIR, AppState.IDLE])
                    self.assertEqual(len(triggered), 1)
                    self.assertEqual(triggered[0]["dir"], expected_dir)
                    self.assertEqual(triggered[0]["label"], expected_label)
                    self.assertEqual(triggered[0]["hotkey"], expected_hotkey)
                    self.assertEqual(hotkeys.sent, [expected_hotkey])
                    self.assertFalse(engine.is_armed)
                finally:
                    engine.close()

    def test_translate_click_short_press_enter_without_hud(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        hotkeys = MockHotkeySender()
        states: list[AppState] = []
        click_events: list[dict] = []
        bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))
        bus.subscribe("translate_click.triggered", lambda _t, p: click_events.append(dict(p)))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: (500, 500),
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_click", "code": 0xC9, "sn": 1})
            self.assertFalse(engine.is_armed)
            self.assertEqual(states, [])
            self.assertEqual(hotkeys.sent, ["enter"])
            self.assertEqual(click_events, [{"label": "回车", "hotkey": "enter"}])

            # 禁用 translate_click 后不再发送
            cfg_off = copy.deepcopy(cfg)
            cfg_off["translate_click"]["enabled"] = False
            bus.publish("config.updated", {"config": cfg_off})
            bus.publish("ble.key_event", {"key": "trans_click", "code": 0xC9, "sn": 2})
            self.assertEqual(hotkeys.sent, ["enter"])
        finally:
            engine.close()

    def test_deadzone_filters_small_movement_and_emits_preview(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        hotkeys = MockHotkeySender()
        pos_holder = [(500, 500)]
        previews: list[dict] = []
        triggered: list[dict] = []

        bus.subscribe("gesture.preview", lambda _t, p: previews.append(p))
        bus.subscribe("gesture.triggered", lambda _t, p: triggered.append(p))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: pos_holder[0],
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
            feedback_hold_sec=0.02,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
            # 移动 30px（小于 deadzone=50）
            pos_holder[0] = (530, 500)
            self.assertTrue(_wait_until(lambda: any(p["dir"] == GestureDir.RIGHT for p in previews), timeout=1.0))
            time.sleep(0.03)

            self.assertTrue(engine.is_armed)
            self.assertEqual(triggered, [])
            self.assertEqual(hotkeys.sent, [])
            right_preview = [p for p in previews if p["dir"] == GestureDir.RIGHT][-1]
            self.assertEqual(right_preview["dx"], 30)
            self.assertEqual(right_preview["dy"], 0)
            self.assertEqual(right_preview["label"], "粘贴")
        finally:
            engine.close()

    def test_second_trans_key_cancels_gesture(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        hotkeys = MockHotkeySender()
        states: list[tuple[AppState, dict]] = []
        bus.subscribe("state.changed", lambda _t, p: states.append((p["state"], p["detail"])))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: (300, 300),
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
            self.assertTrue(engine.is_armed)

            # 在 GESTURE_ARMED 态下短按 trans_click -> 取消手势而不发送 enter
            bus.publish("ble.key_event", {"key": "trans_click", "code": 0xC9, "sn": 2})
            self.assertFalse(engine.is_armed)
            self.assertEqual(states[-1][0], AppState.IDLE)
            self.assertEqual(states[-1][1].get("reason"), "gesture_cancelled")
            self.assertEqual(hotkeys.sent, [])
        finally:
            engine.close()

    def test_timeout_cancels_gesture(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        cfg["gesture"]["timeout_sec"] = 0.06
        hotkeys = MockHotkeySender()
        states: list[tuple[AppState, dict]] = []
        bus.subscribe("state.changed", lambda _t, p: states.append((p["state"], p["detail"])))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: (200, 200),
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
            self.assertTrue(engine.is_armed)

            self.assertTrue(_wait_until(lambda: not engine.is_armed, timeout=1.0))
            self.assertEqual(states[-1][0], AppState.IDLE)
            self.assertEqual(states[-1][1].get("reason"), "gesture_timeout")
            self.assertEqual(hotkeys.sent, [])
        finally:
            engine.close()

    def test_click_cancels_gesture_with_edge_detection(self) -> None:
        for button_vk in (VK_LBUTTON, VK_RBUTTON):
            with self.subTest(button_vk=hex(button_vk)):
                bus = EventBus()
                cfg = self._make_config()
                hotkeys = MockHotkeySender()
                # 初始时按钮已被按住：不应立即误取消，只有先松开再新按下（上升沿）才取消
                btn_state = {VK_LBUTTON: 0x8000 if button_vk == VK_LBUTTON else 0, VK_RBUTTON: 0x8000 if button_vk == VK_RBUTTON else 0}
                states: list[tuple[AppState, dict]] = []
                bus.subscribe("state.changed", lambda _t, p: states.append((p["state"], p["detail"])))

                engine = GestureEngine(
                    bus,
                    cfg,
                    hotkeys,
                    get_cursor_pos_fn=lambda: (400, 400),
                    get_async_key_state_fn=lambda vk: btn_state.get(vk, 0),
                    poll_interval_sec=0.005,
                )
                try:
                    bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
                    time.sleep(0.03)
                    self.assertTrue(engine.is_armed)

                    # 松开按钮
                    btn_state[button_vk] = 0
                    time.sleep(0.03)
                    self.assertTrue(engine.is_armed)

                    # 新的点击上升沿 -> 取消手势
                    btn_state[button_vk] = 0x8000
                    self.assertTrue(_wait_until(lambda: not engine.is_armed, timeout=1.0))
                    self.assertEqual(states[-1][0], AppState.IDLE)
                    self.assertEqual(states[-1][1].get("reason"), "gesture_click_cancelled")
                    self.assertEqual(hotkeys.sent, [])
                finally:
                    engine.close()

    def test_ignored_during_voice_active_and_when_disabled(self) -> None:
        bus = EventBus()
        cfg = self._make_config()
        hotkeys = MockHotkeySender()

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: (500, 500),
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
        )
        try:
            # 1. 录音中互斥：忽略翻译键短按与长按
            bus.publish("state.changed", {"state": AppState.VOICE_ACTIVE, "detail": {}})
            bus.publish("ble.key_event", {"key": "trans_click", "code": 0xC9, "sn": 1})
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 2})
            self.assertFalse(engine.is_armed)
            self.assertEqual(hotkeys.sent, [])

            # 2. 退回 IDLE 且关闭手势功能 -> 忽略 trans_long（但短按回车若开启仍正常工作）
            bus.publish("state.changed", {"state": AppState.IDLE, "detail": {}})
            disabled_cfg = copy.deepcopy(cfg)
            disabled_cfg["gesture"]["enabled"] = False
            bus.publish("config.updated", {"config": disabled_cfg})

            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 3})
            self.assertFalse(engine.is_armed)
            bus.publish("ble.key_event", {"key": "trans_click", "code": 0xC9, "sn": 4})
            self.assertEqual(hotkeys.sent, ["enter"])
        finally:
            engine.close()

    def test_dwell_confirm_emits_progress_and_triggers_when_full(self) -> None:
        bus = EventBus()
        cfg = self._make_config(confirm_dwell_ms=420)
        cfg["gesture"]["timeout_sec"] = 4.0
        clock = FakeClock(start=10.0)
        hotkeys = MockHotkeySender()
        pos_holder = [(500, 500)]
        previews: list[dict] = []
        triggered: list[dict] = []
        states: list[AppState] = []

        bus.subscribe("gesture.preview", lambda _t, p: previews.append(dict(p)))
        bus.subscribe("gesture.triggered", lambda _t, p: triggered.append(dict(p)))
        bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: pos_holder[0],
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.003,
            feedback_hold_sec=0.01,
            monotonic_fn=clock.now,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})
            self.assertTrue(engine.is_armed)

            # 向左滑出死区（60px >= 50px）：初始 progress=0.0，尚未触发
            pos_holder[0] = (440, 500)
            self.assertTrue(_wait_until(lambda: any(p["dir"] == GestureDir.LEFT for p in previews), timeout=1.0))
            self.assertEqual(triggered, [])
            self.assertEqual(hotkeys.sent, [])
            self.assertEqual(previews[-1]["dwell_ms"], 420)

            # 推进 210ms（约 50%）：仍在读条，不触发
            clock.advance(0.21)
            self.assertTrue(
                _wait_until(
                    lambda: any(p["dir"] == GestureDir.LEFT and 0.45 <= p["progress"] <= 0.55 for p in previews),
                    timeout=1.0,
                )
            )
            self.assertEqual(triggered, [])
            self.assertEqual(hotkeys.sent, [])

            # 再推进 220ms（总计 430ms >= 420ms）：正式触发复制并返回 IDLE
            clock.advance(0.22)
            self.assertTrue(_wait_until(lambda: len(states) >= 3, timeout=1.0))
            self.assertEqual(states, [AppState.GESTURE_ARMED, AppState.GESTURE_DIR, AppState.IDLE])
            self.assertEqual(len(triggered), 1)
            self.assertEqual(triggered[0]["dir"], GestureDir.LEFT)
            self.assertEqual(triggered[0]["hotkey"], "ctrl+c")
            self.assertEqual(triggered[0]["progress"], 1.0)
            self.assertEqual(triggered[0]["dwell_ms"], 420)
            self.assertEqual(hotkeys.sent, ["ctrl+c"])
        finally:
            engine.close()

    def test_dwell_redirect_left_to_right_without_triggering_left(self) -> None:
        bus = EventBus()
        cfg = self._make_config(confirm_dwell_ms=420)
        cfg["gesture"]["timeout_sec"] = 4.0
        clock = FakeClock(start=20.0)
        hotkeys = MockHotkeySender()
        pos_holder = [(500, 500)]
        previews: list[dict] = []
        triggered: list[dict] = []

        bus.subscribe("gesture.preview", lambda _t, p: previews.append(dict(p)))
        bus.subscribe("gesture.triggered", lambda _t, p: triggered.append(dict(p)))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: pos_holder[0],
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.003,
            feedback_hold_sec=0.01,
            monotonic_fn=clock.now,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})

            # 1. 先误向左滑并驻留 300ms（< 420ms）
            pos_holder[0] = (430, 500)
            self.assertTrue(_wait_until(lambda: any(p["dir"] == GestureDir.LEFT for p in previews), timeout=1.0))
            clock.advance(0.30)
            self.assertTrue(
                _wait_until(
                    lambda: any(p["dir"] == GestureDir.LEFT and p["progress"] >= 0.65 for p in previews),
                    timeout=1.0,
                )
            )
            self.assertEqual(hotkeys.sent, [])

            # 2. 立刻改向右滑：进度立即归零重新读条，绝不触发左侧复制
            pos_holder[0] = (570, 500)
            self.assertTrue(
                _wait_until(
                    lambda: any(p["dir"] == GestureDir.RIGHT and p["progress"] == 0.0 for p in previews),
                    timeout=1.0,
                )
            )
            self.assertEqual(hotkeys.sent, [])
            self.assertEqual(triggered, [])

            # 3. 右侧只驻留 200ms 仍不触发
            clock.advance(0.20)
            self.assertTrue(
                _wait_until(
                    lambda: any(p["dir"] == GestureDir.RIGHT and p["progress"] >= 0.45 for p in previews),
                    timeout=1.0,
                )
            )
            self.assertEqual(hotkeys.sent, [])

            # 4. 右侧再驻留 230ms（累计 430ms >= 420ms）-> 准确触发粘贴 (ctrl+v)
            clock.advance(0.23)
            self.assertTrue(_wait_until(lambda: len(triggered) == 1, timeout=1.0))
            self.assertEqual(triggered[0]["dir"], GestureDir.RIGHT)
            self.assertEqual(triggered[0]["label"], "粘贴")
            self.assertEqual(triggered[0]["hotkey"], "ctrl+v")
            self.assertEqual(hotkeys.sent, ["ctrl+v"])
        finally:
            engine.close()

    def test_dwell_return_to_center_resets_progress_and_does_not_trigger(self) -> None:
        bus = EventBus()
        cfg = self._make_config(confirm_dwell_ms=420)
        cfg["gesture"]["timeout_sec"] = 4.0
        clock = FakeClock(start=30.0)
        hotkeys = MockHotkeySender()
        pos_holder = [(500, 500)]
        previews: list[dict] = []
        triggered: list[dict] = []

        bus.subscribe("gesture.preview", lambda _t, p: previews.append(dict(p)))
        bus.subscribe("gesture.triggered", lambda _t, p: triggered.append(dict(p)))

        engine = GestureEngine(
            bus,
            cfg,
            hotkeys,
            get_cursor_pos_fn=lambda: pos_holder[0],
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.003,
            feedback_hold_sec=0.01,
            monotonic_fn=clock.now,
        )
        try:
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 1})

            # 1. 向左滑并驻留 300ms（进度约 71%）
            pos_holder[0] = (430, 500)
            self.assertTrue(_wait_until(lambda: any(p["dir"] == GestureDir.LEFT for p in previews), timeout=1.0))
            clock.advance(0.30)
            self.assertTrue(
                _wait_until(
                    lambda: any(p["dir"] == GestureDir.LEFT and p["progress"] >= 0.65 for p in previews),
                    timeout=1.0,
                )
            )

            # 2. 拉回中心死区 -> 进度立刻归零、方向回归 NONE、绝不触发
            pos_holder[0] = (502, 501)
            self.assertTrue(
                _wait_until(
                    lambda: bool(previews)
                    and previews[-1]["dir"] == GestureDir.NONE
                    and previews[-1]["progress"] == 0.0,
                    timeout=1.0,
                )
            )

            # 即使再等 500ms 停在中心，也保持未触发
            clock.advance(0.50)
            time.sleep(0.02)
            self.assertTrue(engine.is_armed)
            self.assertEqual(triggered, [])
            self.assertEqual(hotkeys.sent, [])
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()
