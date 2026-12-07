"""声鼠 VoxMouse 全链路端到端集成测试（BLE 帧 -> Opus 解码 -> VB-Cable -> 语音开关 -> 四向手势 -> HUD/托盘）。"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mouse_voice.audio import CableAudioSink  # noqa: E402
from mouse_voice.core import AppState, DEFAULT_CONFIG, EventBus, GestureDir  # noqa: E402
from mouse_voice.input import GestureEngine, VoiceController  # noqa: E402
from mouse_voice.protocol import FrameParser, OpusMouseDecoder, make_frame  # noqa: E402
from mouse_voice.ui import HudOverlay, TrayController  # noqa: E402


class _MockBLEClient:
    def __init__(self) -> None:
        self.speech_started = 0
        self.speech_stopped = 0

    def start_speech(self) -> bool:
        self.speech_started += 1
        return True

    def stop_speech(self) -> bool:
        self.speech_stopped += 1
        return True


class _MockAudioSink:
    def __init__(self, event_bus: EventBus) -> None:
        self.event_bus = event_bus
        self.is_open = False
        self.open_count = 0
        self.close_count = 0
        self.bytes_written = 0

    def open(self) -> bool:
        self.is_open = True
        self.open_count += 1
        return True

    def write(self, pcm: bytes) -> None:
        if self.is_open:
            self.bytes_written += len(pcm)
            self.event_bus.publish("audio.level", {"rms": 0.35})

    def close(self) -> None:
        self.is_open = False
        self.close_count += 1


class _MockHotkeySender:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_hotkey(self, combo: str) -> bool:
        self.sent.append(combo)
        return True


class VoxMouseIntegrationTests(unittest.TestCase):
    def test_full_voice_pipeline_with_real_recorded_packets(self) -> None:
        bus = EventBus()
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["voice"]["start_delay_ms"] = 10
        cfg["voice"]["stop_tail_ms"] = 10
        cfg["ui"]["beep_feedback"] = False

        hk = _MockHotkeySender()
        ble = _MockBLEClient()
        sink = _MockAudioSink(bus)
        decoder = OpusMouseDecoder(16000, 1)

        states: list[AppState] = []
        bus.subscribe("state.changed", lambda _t, p: states.append(p["state"]))

        tray = TrayController(bus, cfg)
        hud = HudOverlay(bus, cfg)
        hud.start()
        gesture = GestureEngine(bus, cfg, hotkey_sender=hk, get_cursor_pos_fn=lambda: (500, 500))
        voice = VoiceController(
            bus,
            cfg,
            ble_client=ble,
            audio_sink=sink,
            hotkey_sender=hk,
            debounce_ms=0,
            gesture_cancel_cb=gesture.cancel,
            sleep_fn=lambda _s: None,
        )

        try:
            # 1. 模拟短按语音键 -> 开启录音与微信输入法 lctrl+lwin
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 1})
            self.assertEqual(ble.speech_started, 1)
            self.assertTrue(sink.is_open)
            self.assertEqual(hk.sent, ["lctrl+lwin"])
            self.assertEqual(tray.state, AppState.VOICE_ACTIVE)

            # 2. 用真机录制的语音包通过 FrameParser -> OpusMouseDecoder -> Sink 跑一遍
            sample_file = ROOT / "_workflow" / "probes" / "speech_packets.jsonl"
            rows = [json.loads(line) for line in sample_file.read_text(encoding="utf-8").splitlines()[:20]]
            parser = FrameParser()
            decoded_frames = 0
            for row in rows:
                raw_audio = bytes.fromhex(row["audio_hex"])
                wire = make_frame(0x80, 0x01, bytes([row["seq"], 0xD0]) + raw_audio)
                for fr in parser.feed(wire):
                    pcm = decoder.decode(fr.payload[2:])
                    sink.write(pcm)
                    decoded_frames += 1
            self.assertEqual(decoded_frames, 20)
            self.assertEqual(sink.bytes_written, 20 * 640)

            # 3. 再次按语音键 -> 停止录音、关闭音频流、触发 lctrl+lwin 上屏
            bus.publish("ble.key_event", {"key": "voice_click", "code": 0xCB, "sn": 2})
            self.assertEqual(ble.speech_stopped, 1)
            self.assertFalse(sink.is_open)
            self.assertEqual(hk.sent, ["lctrl+lwin", "lctrl+lwin"])
            self.assertEqual(tray.state, AppState.IDLE)
        finally:
            voice.close()
            gesture.close()
            hud.stop()
            decoder.close()

    def test_gesture_long_press_and_translate_click_separation(self) -> None:
        bus = EventBus()
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["gesture"]["deadzone_px"] = 40
        cfg["gesture"]["confirm_dwell_ms"] = 80
        hk = _MockHotkeySender()
        triggered: list[dict] = []
        click_triggered: list[dict] = []
        bus.subscribe("gesture.triggered", lambda _t, p: triggered.append(p))
        bus.subscribe("translate_click.triggered", lambda _t, p: click_triggered.append(p))

        pos = [500, 500]
        gesture = GestureEngine(
            bus,
            cfg,
            hotkey_sender=hk,
            get_cursor_pos_fn=lambda: (pos[0], pos[1]),
            get_async_key_state_fn=lambda _vk: 0,
            poll_interval_sec=0.005,
            feedback_hold_sec=0.02,
        )
        try:
            # 1. 短按翻译键 -> 立即回车，不进入四向手势
            bus.publish("ble.key_event", {"key": "trans_click", "code": 0xC9, "sn": 9})
            self.assertFalse(gesture.is_armed)
            self.assertEqual(hk.sent, ["enter"])
            self.assertEqual(click_triggered, [{"label": "回车", "hotkey": "enter"}])

            # 2. 长按翻译键 -> 激活四向手势，先左滑未满驻留即改向右滑，最终触发粘贴 (ctrl+v)
            bus.publish("ble.key_event", {"key": "trans_long", "code": 0xCA, "sn": 10})
            time.sleep(0.015)
            pos[0] = 430  # 先向左移动 70px (> 40px)
            time.sleep(0.03)
            self.assertEqual(hk.sent, ["enter"])  # 尚未满 80ms 驻留，不误触发 ctrl+c

            pos[0] = 570  # 立刻改向右滑 70px
            deadline = time.monotonic() + 1.0
            while len(triggered) == 0 and time.monotonic() < deadline:
                time.sleep(0.01)

            self.assertEqual(hk.sent, ["enter", "ctrl+v"])
            self.assertEqual(len(triggered), 1)
            self.assertEqual(triggered[0]["dir"], GestureDir.RIGHT)
            self.assertEqual(triggered[0]["progress"], 1.0)
        finally:
            gesture.close()

    def test_cable_sink_does_not_touch_default_output(self) -> None:
        import sounddevice as sd

        before_default = tuple(sd.default.device)
        bus = EventBus()
        sink = CableAudioSink(bus, DEFAULT_CONFIG)
        self.assertTrue(sink.open())
        sink.write(b"\x00" * 640)
        sink.close()
        after_default = tuple(sd.default.device)
        self.assertEqual(before_default, after_default)


if __name__ == "__main__":
    unittest.main()
