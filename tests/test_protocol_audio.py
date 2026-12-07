"""BLE 协议帧编解码、Opus 解码与 VB-Cable 虚拟麦克风输出集成测试。"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mouse_voice.audio.cable_sink import (
    CableAudioSink,
    _HighPassFilter80Hz,
    _LinearResampler,
    _SoftVoiceAGC,
)
from mouse_voice.core.config import DEFAULT_CONFIG
from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState
from mouse_voice.protocol.ble_client import (
    FLAG_ONEWAY,
    FLAG_REQUEST,
    FLAG_RESPONSE,
    KEY_CODE_MAP,
    OP_AUDIO,
    OP_BATTERY,
    OP_KEY_EVENT,
    Frame,
    FrameParser,
    MiMouseBLEClient,
    make_frame,
    parse_audio_frame,
    parse_battery,
    parse_key_event,
    parse_mac_to_int,
)
from mouse_voice.protocol.codec import OpusMouseDecoder, resolve_libopus_path

SPEECH_SAMPLES_PATH = PROJECT_ROOT / "_workflow" / "probes" / "speech_packets.jsonl"


class TestProtocolFraming(unittest.TestCase):
    """测试 MMA/RCSP 二进制帧编解码、粘包、半包与业务帧解析。"""

    def test_make_and_parse_single_frame(self) -> None:
        raw = make_frame(FLAG_REQUEST, OP_KEY_EVENT, bytes([0x12, 0xCB, 0x01]))
        self.assertEqual(raw[:3], b"\xfe\xdc\xba")
        self.assertEqual(raw[-1], 0xEF)

        parser = FrameParser()
        frames = parser.feed(raw)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], Frame(flag=0xC0, op=0x40, payload=bytes([0x12, 0xCB, 0x01])))
        self.assertEqual(parser.buffered_bytes, 0)

    def test_sticky_packets_and_split_packets(self) -> None:
        f1 = make_frame(FLAG_REQUEST, OP_KEY_EVENT, bytes([0x01, 0xCB, 0x01]))
        f2 = make_frame(FLAG_REQUEST, OP_BATTERY, bytes([0x00, 0x02, 0x00, 0x5A]))
        f3 = make_frame(FLAG_ONEWAY, OP_AUDIO, bytes([0x2A, 0xD0]) + b"\x18" + bytes(39))

        # 粘包 + 任意切分半包（包括在帧头 FE DC BA 中间切分）
        stream = b"\xaa\xbb\xfe" + f1 + b"\x00\x99" + f2 + f3
        parser = FrameParser()
        collected: list[Frame] = []
        chunk_sizes = [2, 1, 3, 2, 5, 7, 4, 1, 9, 13, 100]
        pos = 0
        for sz in chunk_sizes:
            if pos >= len(stream):
                break
            collected.extend(parser.feed(stream[pos : pos + sz]))
            pos += sz

        self.assertEqual(len(collected), 3)
        self.assertEqual(collected[0].op, OP_KEY_EVENT)
        self.assertEqual(collected[1].op, OP_BATTERY)
        self.assertEqual(collected[2].op, OP_AUDIO)

    def test_false_header_resync(self) -> None:
        # 伪帧头（尾字节不是 0xEF）后紧跟合法帧，解析器必须自动重同步
        fake_bad_tail = b"\xfe\xdc\xba\xc0\x40\x00\x02\x01\x02\x00"
        fake_huge_len = b"\xfe\xdc\xba\xc0\x40\xff\xff\x11"
        valid = make_frame(FLAG_REQUEST, OP_BATTERY, bytes([0x00, 0x02, 0x00, 0x4B]))

        parser = FrameParser()
        frames = parser.feed(fake_bad_tail + fake_huge_len + valid)
        self.assertEqual(len(frames), 1)
        self.assertEqual(parse_battery(frames[0]), 0x4B)

    def test_key_event_parsing_all_four_keys(self) -> None:
        for code, expected_key in KEY_CODE_MAP.items():
            frame = Frame(FLAG_REQUEST, OP_KEY_EVENT, bytes([0x07, code, 0x01]))
            parsed = parse_key_event(frame)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed["key"], expected_key)
            self.assertEqual(parsed["code"], code)
            self.assertEqual(parsed["sn"], 0x07)

    def test_battery_parsing(self) -> None:
        frame = Frame(FLAG_REQUEST, OP_BATTERY, bytes([0x00, 0x02, 0x00, 0x5A]))
        self.assertEqual(parse_battery(frame), 90)

        invalid = Frame(FLAG_REQUEST, OP_BATTERY, bytes([0x00, 0x02, 0x00, 0xFA]))
        self.assertIsNone(parse_battery(invalid))

    def test_audio_frame_parsing(self) -> None:
        raw40 = bytes([0x18]) + bytes(range(39))
        frame = Frame(FLAG_ONEWAY, OP_AUDIO, bytes([0x33, 0xD0]) + raw40)
        parsed = parse_audio_frame(frame)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        seq, audio = parsed
        self.assertEqual(seq, 0x33)
        self.assertEqual(audio, raw40)

    def test_parse_mac_to_int(self) -> None:
        self.assertEqual(parse_mac_to_int("fc:14:99:e5:40:3c"), 0xFC1499E5403C)
        self.assertEqual(parse_mac_to_int("FC-14-99-E5-40-3C"), 0xFC1499E5403C)
        with self.assertRaises(ValueError):
            parse_mac_to_int("invalid-mac")

    def test_ble_client_frame_dispatch_and_ack(self) -> None:
        """离线验证 MiMouseBLEClient 的按键自动 ACK、电量发布、音频回调与异常状态上报。"""
        bus = EventBus()
        key_events: list[dict] = []
        battery_events: list[dict] = []
        state_events: list[dict] = []
        audio_frames: list[tuple[int, bytes]] = []
        written_frames: list[bytes] = []

        bus.subscribe("ble.key_event", lambda _t, p: key_events.append(p))
        bus.subscribe("ble.battery", lambda _t, p: battery_events.append(p))
        bus.subscribe("state.changed", lambda _t, p: state_events.append(p))

        client = MiMouseBLEClient(
            bus,
            DEFAULT_CONFIG,
            on_audio_frame=lambda seq, raw40: audio_frames.append((seq, raw40)),
        )
        client._schedule_ack = written_frames.append  # type: ignore[method-assign]

        raw40 = bytes([0x18]) + b"\x01" * 39
        stream = (
            make_frame(FLAG_REQUEST, OP_KEY_EVENT, bytes([0x09, 0xCB, 0x01]))
            + make_frame(FLAG_REQUEST, OP_BATTERY, bytes([0x00, 0x02, 0x00, 0x58]))
            + make_frame(FLAG_ONEWAY, OP_AUDIO, bytes([0x7F, 0xD0]) + raw40)
        )
        client._on_raw_rx(stream)

        self.assertEqual(len(key_events), 1)
        self.assertEqual(key_events[0], {"key": "voice_click", "code": 0xCB, "sn": 0x09})
        self.assertEqual(written_frames, [make_frame(FLAG_RESPONSE, OP_KEY_EVENT, bytes([0x00, 0x09]))])

        self.assertEqual(battery_events, [{"percent": 88}])
        self.assertEqual(client.battery_percent, 88)

        self.assertEqual(len(audio_frames), 1)
        self.assertEqual(audio_frames[0][0], 0x7F)
        self.assertEqual(len(audio_frames[0][1]), 40)

        # 验证 SharingViolation 错误上报
        client._publish_sharing_violation("fc:14:99:e5:40:3c", "GattOpenStatus.SHARING_VIOLATION")
        self.assertEqual(len(state_events), 1)
        self.assertEqual(state_events[0]["state"], AppState.ERROR)
        self.assertEqual(state_events[0]["detail"]["code"], "sharing_violation")
        self.assertIn("SayAll", state_events[0]["detail"]["message"])
        client.stop()


class TestOpusMouseDecoder(unittest.TestCase):
    """使用真机录制样本实测 OpusMouseDecoder 解码质量与 PLC/生命周期。"""

    def test_libopus_dll_exists(self) -> None:
        dll_path = resolve_libopus_path()
        self.assertTrue(dll_path.is_file())
        self.assertEqual(dll_path.name.lower(), "libopus-0.dll")

    def test_real_speech_packets_decode(self) -> None:
        self.assertTrue(
            SPEECH_SAMPLES_PATH.is_file(),
            f"缺少真机测试样本: {SPEECH_SAMPLES_PATH}",
        )
        rows = [
            json.loads(line)
            for line in SPEECH_SAMPLES_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 245)

        pcm_chunks: list[bytes] = []
        with OpusMouseDecoder(sample_rate=16000, channels=1) as dec:
            self.assertIn("libopus", dec.version.lower())
            for row in rows:
                raw40 = bytes.fromhex(row["audio_hex"])
                pcm = dec.decode(raw40)
                self.assertEqual(len(pcm), 640)
                pcm_chunks.append(pcm)

            # 校验丢包隐藏（PLC）与重置
            plc_pcm = dec.decode_plc()
            self.assertEqual(len(plc_pcm), 640)
            dec.reset()
            after_reset_pcm = dec.decode(bytes.fromhex(rows[0]["audio_hex"]))
            self.assertEqual(len(after_reset_pcm), 640)

        self.assertTrue(dec.is_closed)

        full_pcm_bytes = b"".join(pcm_chunks)
        self.assertEqual(len(full_pcm_bytes), 245 * 640)

        pcm_i16 = np.frombuffer(full_pcm_bytes, dtype=np.int16).astype(np.float32)
        overall_rms = float(np.sqrt(np.mean(pcm_i16**2)))
        peak = float(np.max(np.abs(pcm_i16)))

        # 按 100ms 滑窗检查人声动态范围（静默段低能量，说话段高能量）
        win = 1600
        win_rms = [
            float(np.sqrt(np.mean(pcm_i16[i : i + win] ** 2)))
            for i in range(0, len(pcm_i16) - win, win)
        ]
        p90 = float(np.percentile(win_rms, 90))
        p10 = float(np.percentile(win_rms, 10))

        self.assertGreater(overall_rms, 200.0, f"解码人声总体 RMS 过低: {overall_rms:.1f}")
        self.assertLess(overall_rms, 25000.0, f"解码人声疑似爆音/噪声: {overall_rms:.1f}")
        self.assertGreater(peak, 2000.0, f"解码人声峰值过低: {peak:.1f}")
        self.assertGreater(p90 / (p10 + 1.0), 3.0, f"人声动态范围异常: p10={p10:.1f} p90={p90:.1f}")

    def test_invalid_frame_length_and_closed_guard(self) -> None:
        dec = OpusMouseDecoder()
        try:
            with self.assertRaises(ValueError):
                dec.decode(b"\x18" * 39)
            with self.assertRaises(ValueError):
                dec.decode(b"\x18" * 41)
        finally:
            dec.close()

        with self.assertRaises(RuntimeError):
            dec.decode(b"\x18" * 40)
        with self.assertRaises(RuntimeError):
            dec.decode_plc()


class TestCableAudioSink(unittest.TestCase):
    """测试 CableAudioSink 设备定位、打开/写静音帧/关闭、增益限幅与 RMS 上报。"""

    def test_find_cable_input_device(self) -> None:
        bus = EventBus()
        sink = CableAudioSink(bus, DEFAULT_CONFIG)
        try:
            candidates = sink.list_candidate_devices("CABLE Input")
            self.assertGreater(len(candidates), 0, "本机未找到 CABLE Input 输出设备")
            self.assertTrue(
                any("cable input" in c.name.lower() for c in candidates),
                f"候选设备中未包含 CABLE Input: {[c.name for c in candidates]}",
            )
            primary = sink.find_output_device()
            self.assertIsNotNone(primary)
            assert primary is not None
            self.assertIn("cable input", primary.name.lower())
        finally:
            sink.force_close()

    def test_open_write_silence_and_close_release_idle(self) -> None:
        bus = EventBus()
        levels: list[float] = []
        bus.subscribe("audio.level", lambda _t, p: levels.append(float(p["rms"])))

        sink = CableAudioSink(bus, DEFAULT_CONFIG)
        try:
            dev = sink.open()
            self.assertTrue(sink.is_open)
            self.assertIn("cable", dev.name.lower())

            # 写入 4 帧 20ms 静音 PCM（640B/帧），间隔 > 50ms 验证 RMS 事件触发
            silence_frame = bytes(640)
            for _ in range(4):
                sink.write(silence_frame)
                time.sleep(0.025)

            # 关闭后应因 release_stream_when_idle=True 释放音频流并归零 RMS
            sink.close()
            self.assertFalse(sink.is_open)
            self.assertGreaterEqual(len(levels), 1)
            self.assertEqual(levels[-1], 0.0)
        finally:
            sink.force_close()

    def test_gain_clipping_and_level_publishing(self) -> None:
        bus = EventBus()
        levels: list[float] = []
        bus.subscribe("audio.level", lambda _t, p: levels.append(float(p["rms"])))

        cfg = {
            "audio": {
                "output_device_keyword": "CABLE Input",
                "sample_rate": 16000,
                "channels": 1,
                "gain": 2.0,
                "release_stream_when_idle": True,
            }
        }
        sink = CableAudioSink(bus, cfg)
        try:
            # 使用非常低幅度的测试帧（避免干扰，同时测试增益和 RMS 非零上报）
            t = np.arange(320, dtype=np.float32) / 16000.0
            quiet_tone = (np.sin(2.0 * np.pi * 440.0 * t) * 500.0).astype(np.int16).tobytes()
            sink.open()
            for _ in range(4):
                sink.write(quiet_tone)
                time.sleep(0.025)
            sink.close()

            non_zero = [v for v in levels if v > 0.0]
            self.assertGreaterEqual(len(non_zero), 1, f"未收到非零 audio.level: {levels}")
            self.assertTrue(all(0.0 <= v <= 1.0 for v in levels))
        finally:
            sink.force_close()

    def test_linear_resampler_16k_to_48k(self) -> None:
        resampler = _LinearResampler(16000, 48000)
        t = np.arange(320, dtype=np.float32) / 16000.0
        frame = np.sin(2.0 * np.pi * 500.0 * t) * 10000.0
        out1 = resampler.process(frame)
        out2 = resampler.process(frame)
        self.assertAlmostEqual(out1.size, 960, delta=2)
        self.assertAlmostEqual(out2.size, 960, delta=2)

    def test_highpass_80hz_removes_dc_and_low_freq_rumble(self) -> None:
        hpf = _HighPassFilter80Hz(sample_rate=16000, cutoff_hz=80.0)

        # 1. 连续多帧直流偏移应迅速衰减至接近 0（跨帧保持状态，无突变）
        dc_frame = np.full(320, 0.5, dtype=np.float32)
        outputs = [hpf.process(dc_frame) for _ in range(5)]
        tail_rms = float(np.sqrt(np.mean(outputs[-1] ** 2)))
        self.assertLess(tail_rms, 0.005, f"80Hz 高通未能滤除直流分量 tail_rms={tail_rms:.6f}")

        # 2. 20Hz 低频桌面震动被显著衰减，1000Hz 人声基频几乎无损通过
        hpf.reset()
        t = np.arange(3200, dtype=np.float32) / 16000.0
        low_20hz = np.sin(2.0 * np.pi * 20.0 * t).astype(np.float32) * 0.5
        low_out = hpf.process(low_20hz)
        # 取稳态后半段对比能量
        low_in_rms = float(np.sqrt(np.mean(low_20hz[1600:] ** 2)))
        low_out_rms = float(np.sqrt(np.mean(low_out[1600:] ** 2)))
        self.assertLess(low_out_rms / low_in_rms, 0.35)

        hpf.reset()
        voice_1khz = np.sin(2.0 * np.pi * 1000.0 * t).astype(np.float32) * 0.5
        voice_out = hpf.process(voice_1khz)
        v_in_rms = float(np.sqrt(np.mean(voice_1khz[1600:] ** 2)))
        v_out_rms = float(np.sqrt(np.mean(voice_out[1600:] ** 2)))
        self.assertGreater(v_out_rms / v_in_rms, 0.95)

    def test_soft_agc_gain_noise_gate_and_soft_limiter(self) -> None:
        agc = _SoftVoiceAGC(target_rms=0.18, noise_gate=0.008, min_gain=0.6, max_gain=3.0)
        t = np.arange(320, dtype=np.float32) / 16000.0

        # 1. 噪声门限 0.008 以下绝不放大底噪
        quiet_noise = np.sin(2.0 * np.pi * 500.0 * t).astype(np.float32) * 0.004  # RMS ~ 0.0028 < 0.008
        for _ in range(15):
            out = agc.process_agc(quiet_noise)
        self.assertLessEqual(agc.current_gain, 1.0)
        self.assertLessEqual(
            float(np.sqrt(np.mean(out**2))),
            float(np.sqrt(np.mean(quiet_noise**2))) * 1.01,
        )

        # 2. 低于目标电平的轻声人声（RMS ~ 0.045）应被柔和放大，且增益受 3.0x 上限约束
        agc.reset()
        quiet_voice = np.sin(2.0 * np.pi * 600.0 * t).astype(np.float32) * 0.06
        for _ in range(40):
            boosted = agc.process_agc(quiet_voice)
        self.assertGreater(agc.current_gain, 1.8)
        self.assertLessEqual(agc.current_gain, 3.0)
        self.assertGreater(
            float(np.sqrt(np.mean(boosted**2))),
            float(np.sqrt(np.mean(quiet_voice**2))) * 1.8,
        )

        # 3. 极大信号应快速压制且不低于 0.6x，tanh 软拐点在 >0.90 平滑限幅且严格 < 1.0
        loud_voice = np.sin(2.0 * np.pi * 600.0 * t).astype(np.float32) * 0.85
        for _ in range(15):
            agc.process_agc(loud_voice)
        self.assertLess(agc.current_gain, 0.85)
        self.assertGreaterEqual(agc.current_gain, 0.6)

        overdriven = np.array([-2.5, -1.2, -0.9, 0.0, 0.5, 0.9, 1.2, 2.5], dtype=np.float32)
        limited = agc.soft_limit(overdriven)
        # <= 0.90 保持无失真透传
        self.assertAlmostEqual(float(limited[4]), 0.5, places=6)
        self.assertAlmostEqual(float(limited[5]), 0.9, places=6)
        # > 0.90 平滑压缩在 (0.90, 1.0) 且保持单调
        self.assertGreater(float(limited[6]), 0.9)
        self.assertLess(float(limited[6]), float(limited[7]))
        self.assertLess(float(limited[7]), 1.0)

    def test_frontend_hot_toggle_via_config_updated(self) -> None:
        bus = EventBus()
        sink = CableAudioSink(bus, DEFAULT_CONFIG)
        try:
            self.assertTrue(sink.highpass_enabled)
            self.assertTrue(sink.agc_enabled)

            dc_pcm = np.full(320, 6000, dtype=np.int16).tobytes()
            # 默认开启 80Hz 高通时，连续帧后直流能量衰减
            for _ in range(5):
                hp_out = sink.process_pcm_frame(dc_pcm)
            self.assertLess(float(np.abs(hp_out).mean()), 300.0)

            # 通过 config.updated 热关闭高通与 AGC
            bus.publish(
                "config.updated",
                {
                    "config": {
                        "audio": {
                            "highpass_enabled": False,
                            "agc_enabled": False,
                            "gain": 1.0,
                        }
                    }
                },
            )
            self.assertFalse(sink.highpass_enabled)
            self.assertFalse(sink.agc_enabled)
            raw_out = sink.process_pcm_frame(dc_pcm)
            self.assertEqual(int(raw_out[0]), 6000)
        finally:
            sink.force_close()

    def test_probe_vbcable_status_and_play_test_tone(self) -> None:
        import sounddevice as sd

        bus = EventBus()
        sink = CableAudioSink(bus, DEFAULT_CONFIG)
        try:
            cls_info = CableAudioSink.probe_vbcable_status()
            inst_info = sink.probe_vbcable_status()
            for info in (cls_info, inst_info):
                self.assertIn("installed", info)
                self.assertIn("candidates", info)
                self.assertIn("active_endpoint_name", info)
                self.assertIn("is_fallback_16ch", info)
                self.assertIn("default_input_name", info)
                self.assertIn("default_input_is_cable", info)
                self.assertIn("sample_rate", info)
                self.assertTrue(info["installed"])
                self.assertGreater(len(info["candidates"]), 0)

            before_default = tuple(sd.default.device)
            ok = sink.play_test_tone(duration_sec=0.08)
            after_default = tuple(sd.default.device)
            self.assertTrue(ok)
            self.assertFalse(sink.is_open)
            self.assertEqual(before_default, after_default)
        finally:
            sink.force_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
