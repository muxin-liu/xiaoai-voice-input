"""VB-Cable 虚拟麦克风音频输出端（绝不修改系统默认音频输出设备）。

特性：
1. 仅按名称关键字（默认 "CABLE Input"）定向打开虚拟声卡输出流，严禁改动 Windows 默认输出设备。
2. 多 HostAPI（MME / WASAPI auto_convert / DirectSound）与采样率/声道自动适配，
   若主端点被独占占用（如 PaErrorCode -9985 / -9999），在 VB-Cable 场景下自动回退至同虚拟线
   的 "CABLE In 16ch" 端点（实测直通 CABLE Output），彻底避免打开失败。
3. 内置纯 numpy 零延迟语音前端处理流水线（支持通过 config.updated 实时热开关）：
   - 80 Hz 一阶高通滤波器（跨帧保持状态，滤除桌面震动、喷麦低频轰鸣与直流偏移）
   - 柔和人声自动增益 + tanh 软拐点限幅（Soft AGC，噪声门限 0.008 以下绝不放大底噪）
4. 支持每 ~50ms 计算归一化 RMS（0.0~1.0）推送至 audio.level（释放锁后再发布，杜绝死锁）。
5. 支持 VB-Cable 通路探测 `probe_vbcable_status()` 与 440Hz 测试音注入 `play_test_tone()`。
6. 支持 release_stream_when_idle=True 在空闲时彻底释放音频流，与 SayAll 遥控器交替使用零冲突。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any

import numpy as np
import sounddevice as sd

from mouse_voice.core.events import EventBus

logger = logging.getLogger(__name__)

# HostAPI 稳定性优先级（越小越优先）
_HOSTAPI_PRIORITY: dict[str, int] = {
    "mme": 0,
    "windows wasapi": 1,
    "windows directsound": 2,
    "windows wdm-ks": 3,
}

# RMS 上报最小间隔（秒），约 50ms
_LEVEL_PUBLISH_INTERVAL_SEC = 0.05


class _DualMethod:
    """允许方法同时以 `Class.method(...)` 和 `instance.method(...)` 方式调用。"""

    def __init__(self, func: Any) -> None:
        self._func = func

    def __get__(self, obj: Any, objtype: type | None = None) -> Any:
        target = obj if obj is not None else objtype

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return self._func(target, *args, **kwargs)

        return wrapper


@dataclass(frozen=True, slots=True)
class OutputDeviceCandidate:
    """候选输出设备信息。"""

    index: int
    name: str
    hostapi_index: int
    hostapi_name: str
    max_output_channels: int
    default_samplerate: int
    is_fallback: bool = False


class _HighPassFilter80Hz:
    """纯 numpy 80Hz 一阶 RC 高通滤波器（跨帧保持 prev_x / prev_y，零咔嗒声）。"""

    def __init__(self, sample_rate: int = 16000, cutoff_hz: float = 80.0) -> None:
        self.sample_rate = max(1000, int(sample_rate))
        self.cutoff_hz = float(cutoff_hz)
        rc = 1.0 / (2.0 * math.pi * self.cutoff_hz)
        dt = 1.0 / float(self.sample_rate)
        self.alpha: float = rc / (rc + dt)
        self._prev_x: float = 0.0
        self._prev_y: float = 0.0

        # 预计算 128 点分块系数，避免长缓冲区指数下溢
        self._chunk_size = 128
        idx = np.arange(self._chunk_size, dtype=np.float64)
        self._pow_a = self.alpha ** (idx + 1)
        self._inv_pow_a = self.alpha ** (-idx)

    def reset(self) -> None:
        self._prev_x = 0.0
        self._prev_y = 0.0

    def process(self, x_f32: np.ndarray) -> np.ndarray:
        n = x_f32.size
        if n == 0:
            return x_f32

        x64 = x_f32.astype(np.float64, copy=False)
        out = np.empty(n, dtype=np.float32)
        prev_x = self._prev_x
        prev_y = self._prev_y
        cs = self._chunk_size

        for start in range(0, n, cs):
            end = min(start + cs, n)
            chunk = x64[start:end]
            m = end - start
            diffs = np.empty(m, dtype=np.float64)
            diffs[0] = chunk[0] - prev_x
            if m > 1:
                diffs[1:] = chunk[1:] - chunk[:-1]
            # y[k] = alpha^(k+1) * (prev_y + sum_{j=0..k} diffs[j] / alpha^j)
            acc = prev_y + np.cumsum(diffs * self._inv_pow_a[:m])
            y_chunk = acc * self._pow_a[:m]
            out[start:end] = y_chunk.astype(np.float32)
            prev_x = float(chunk[-1])
            prev_y = float(y_chunk[-1])

        self._prev_x = prev_x
        self._prev_y = prev_y
        return out


class _SoftVoiceAGC:
    """柔和人声自动增益（Soft AGC）与 tanh 软拐点防削波限幅器。"""

    def __init__(
        self,
        *,
        target_rms: float = 0.18,
        noise_gate: float = 0.008,
        min_gain: float = 0.6,
        max_gain: float = 3.0,
        attack_coeff: float = 0.35,
        release_coeff: float = 0.06,
        knee_threshold: float = 0.90,
    ) -> None:
        self.target_rms = float(target_rms)
        self.noise_gate = float(noise_gate)
        self.min_gain = float(min_gain)
        self.max_gain = float(max_gain)
        self.attack_coeff = float(attack_coeff)
        self.release_coeff = float(release_coeff)
        self.knee_threshold = float(knee_threshold)
        self._current_gain: float = 1.0

    @property
    def current_gain(self) -> float:
        return self._current_gain

    def reset(self) -> None:
        self._current_gain = 1.0

    def process_agc(self, norm_f32: np.ndarray) -> np.ndarray:
        """基于帧 RMS 平滑包络应用人声 AGC（噪声门限 0.008 以下绝不放大底噪）。"""
        n = norm_f32.size
        if n == 0:
            return norm_f32

        frame_rms = float(np.sqrt(np.mean(norm_f32 * norm_f32)))
        prev_gain = self._current_gain

        if frame_rms < self.noise_gate:
            # 噪声门限以下绝不放大底噪：若此前有放大增益则缓慢回落至 1.0，否则保持
            if prev_gain > 1.0:
                new_gain = prev_gain + self.release_coeff * (1.0 - prev_gain)
                new_gain = max(1.0, new_gain)
            else:
                new_gain = prev_gain
        else:
            desired_gain = self.target_rms / max(frame_rms, 1e-6)
            desired_gain = max(self.min_gain, min(self.max_gain, desired_gain))
            coeff = self.attack_coeff if desired_gain < prev_gain else self.release_coeff
            new_gain = prev_gain + coeff * (desired_gain - prev_gain)
            new_gain = max(self.min_gain, min(self.max_gain, new_gain))

        self._current_gain = new_gain
        if n == 1 or abs(new_gain - prev_gain) < 1e-6:
            return norm_f32 * np.float32(new_gain)
        ramp = np.linspace(prev_gain, new_gain, n, dtype=np.float32)
        return norm_f32 * ramp

    def soft_limit(self, norm_f32: np.ndarray) -> np.ndarray:
        """在 |x| > 0.90 区域施加 C1 连续的 tanh 软拐点压缩，防止爆音削波。"""
        if norm_f32.size == 0:
            return norm_f32
        knee = self.knee_threshold
        ceiling = 0.995
        headroom = max(1e-4, ceiling - knee)
        abs_x = np.abs(norm_f32)
        mask = abs_x > knee
        if not np.any(mask):
            return norm_f32
        out = norm_f32.copy()
        excess = (abs_x[mask] - knee) / headroom
        out[mask] = np.sign(norm_f32[mask]) * (knee + headroom * np.tanh(excess))
        return out


class _LinearResampler:
    """轻量级有状态线性重采样器（纯 numpy，保持跨帧首尾连续，避免帧边界咔嗒声）。"""

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self._last_sample: float | None = None
        self._phase: float = 0.0  # 相对当前输入缓冲起点的时间偏移（单位：源采样点）

    def reset(self) -> None:
        self._last_sample = None
        self._phase = 0.0

    def process(self, mono_f32: np.ndarray) -> np.ndarray:
        if self.src_rate == self.dst_rate or mono_f32.size == 0:
            return mono_f32

        step = self.src_rate / float(self.dst_rate)
        n = mono_f32.size

        if self._last_sample is None:
            # 首帧从 index 0 开始插值
            buf = mono_f32
            positions = np.arange(self._phase, n - 1e-9, step, dtype=np.float64)
            if positions.size == 0:
                self._last_sample = float(mono_f32[-1])
                self._phase = max(0.0, self._phase - n)
                return np.empty(0, dtype=np.float32)
            idx0 = np.floor(positions).astype(np.int64)
            idx1 = np.minimum(idx0 + 1, n - 1)
            frac = (positions - idx0).astype(np.float32)
            out = buf[idx0] * (1.0 - frac) + buf[idx1] * frac
            self._phase = float(positions[-1] + step - n)
            self._last_sample = float(mono_f32[-1])
            return out.astype(np.float32, copy=False)

        # 拼接上一帧尾采样点（位于索引 0），当前帧位于索引 1..n
        buf = np.empty(n + 1, dtype=np.float32)
        buf[0] = self._last_sample
        buf[1:] = mono_f32

        # _phase 对应相对当前帧起点(buf[1])的偏移，因此映射到 buf 坐标需 +1.0
        start_pos = self._phase + 1.0
        positions = np.arange(start_pos, n + 1.0 - 1e-9, step, dtype=np.float64)
        if positions.size == 0:
            self._last_sample = float(mono_f32[-1])
            self._phase = max(0.0, self._phase - n)
            return np.empty(0, dtype=np.float32)

        idx0 = np.clip(np.floor(positions).astype(np.int64), 0, n)
        idx1 = np.minimum(idx0 + 1, n)
        frac = (positions - idx0).astype(np.float32)
        out = buf[idx0] * (1.0 - frac) + buf[idx1] * frac

        # 更新下一帧起点偏移
        self._phase = float((positions[-1] + step) - (n + 1.0))
        self._last_sample = float(mono_f32[-1])
        return out.astype(np.float32, copy=False)


class CableAudioSink:
    """将 16kHz int16 PCM 经前端增强后实时注入 VB-Cable 虚拟音频输入端。"""

    def __init__(
        self,
        event_bus: EventBus | None = None,
        config: dict[str, Any] | None = None,
        *,
        device_keyword: str | None = None,
        sample_rate: int | None = None,
        channels: int | None = None,
        gain: float | None = None,
        highpass_enabled: bool | None = None,
        agc_enabled: bool | None = None,
        release_stream_when_idle: bool | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._lock = threading.RLock()

        audio_cfg = (config or {}).get("audio", {}) if isinstance(config, dict) else {}
        self._device_keyword: str = str(
            device_keyword
            if device_keyword is not None
            else audio_cfg.get("output_device_keyword", "CABLE Input")
        ).strip()
        self._sample_rate: int = int(
            sample_rate if sample_rate is not None else audio_cfg.get("sample_rate", 16000)
        )
        self._channels: int = int(
            channels if channels is not None else audio_cfg.get("channels", 1)
        )
        self._gain: float = max(
            0.0,
            float(gain if gain is not None else audio_cfg.get("gain", 1.5)),
        )
        self._highpass_enabled: bool = bool(
            highpass_enabled
            if highpass_enabled is not None
            else audio_cfg.get("highpass_enabled", True)
        )
        self._agc_enabled: bool = bool(
            agc_enabled
            if agc_enabled is not None
            else audio_cfg.get("agc_enabled", True)
        )
        self._release_stream_when_idle: bool = bool(
            release_stream_when_idle
            if release_stream_when_idle is not None
            else audio_cfg.get("release_stream_when_idle", True)
        )

        # 语音前端处理流水线（纯 numpy 零延迟）
        self._highpass = _HighPassFilter80Hz(sample_rate=self._sample_rate, cutoff_hz=80.0)
        self._agc = _SoftVoiceAGC()

        # 当前打开的音频流状态
        self._stream: sd.RawOutputStream | None = None
        self._active_device: OutputDeviceCandidate | None = None
        self._stream_samplerate: int = self._sample_rate
        self._stream_channels: int = self._channels
        self._resampler: _LinearResampler | None = None

        # RMS 节流状态（~50ms 窗口）
        self._rms_sq_sum: float = 0.0
        self._rms_count: int = 0
        self._last_level_ts: float = 0.0

        self._unsub_config = (
            self._event_bus.subscribe("config.updated", self._on_config_updated)
            if self._event_bus is not None
            else None
        )

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._stream is not None and bool(self._stream.active)

    @property
    def active_device(self) -> OutputDeviceCandidate | None:
        with self._lock:
            return self._active_device

    @property
    def device_keyword(self) -> str:
        with self._lock:
            return self._device_keyword

    @property
    def gain(self) -> float:
        with self._lock:
            return self._gain

    @gain.setter
    def gain(self, value: float) -> None:
        with self._lock:
            self._gain = max(0.0, float(value))

    @property
    def highpass_enabled(self) -> bool:
        with self._lock:
            return self._highpass_enabled

    @highpass_enabled.setter
    def highpass_enabled(self, value: bool) -> None:
        with self._lock:
            self._highpass_enabled = bool(value)

    @property
    def agc_enabled(self) -> bool:
        with self._lock:
            return self._agc_enabled

    @agc_enabled.setter
    def agc_enabled(self, value: bool) -> None:
        with self._lock:
            self._agc_enabled = bool(value)

    def _reset_dsp_locked(self) -> None:
        self._highpass.reset()
        self._agc.reset()

    def _process_frontend_locked(self, samples_i16_f32: np.ndarray) -> np.ndarray:
        """执行 80Hz 高通 -> Soft AGC -> 用户增益 -> tanh 软拐点限幅，返回 int16 标度 float32。"""
        if samples_i16_f32.size == 0:
            return samples_i16_f32

        norm = samples_i16_f32 * np.float32(1.0 / 32768.0)

        if self._highpass_enabled:
            norm = self._highpass.process(norm)

        if self._agc_enabled:
            norm = self._agc.process_agc(norm)

        if self._gain != 1.0:
            norm = norm * np.float32(self._gain)

        if self._agc_enabled:
            norm = self._agc.soft_limit(norm)

        out = norm * np.float32(32768.0)
        np.clip(out, -32768.0, 32767.0, out=out)
        return out

    def process_pcm_frame(self, pcm16: bytes) -> np.ndarray:
        """对一帧 int16 PCM 执行前端增强（80Hz 高通 + Soft AGC + 增益 + 软限幅），返回 int16 数组。"""
        if not pcm16:
            return np.empty(0, dtype=np.int16)
        if len(pcm16) % 2 != 0:
            raise ValueError(f"int16 PCM 字节长度必须为偶数，实际={len(pcm16)}")
        with self._lock:
            samples = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)
            processed = self._process_frontend_locked(samples)
            return processed.astype(np.int16)

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        cfg = payload.get("config")
        if not isinstance(cfg, dict):
            return
        audio_cfg = cfg.get("audio")
        if not isinstance(audio_cfg, dict):
            return

        need_reopen = False
        with self._lock:
            if "gain" in audio_cfg:
                try:
                    self._gain = max(0.0, float(audio_cfg["gain"]))
                except (TypeError, ValueError):
                    pass

            if "highpass_enabled" in audio_cfg:
                new_hp = bool(audio_cfg["highpass_enabled"])
                if new_hp != self._highpass_enabled:
                    self._highpass_enabled = new_hp
                    self._highpass.reset()

            if "agc_enabled" in audio_cfg:
                new_agc = bool(audio_cfg["agc_enabled"])
                if new_agc != self._agc_enabled:
                    self._agc_enabled = new_agc
                    self._agc.reset()

            if "release_stream_when_idle" in audio_cfg:
                self._release_stream_when_idle = bool(audio_cfg["release_stream_when_idle"])

            new_kw = str(audio_cfg.get("output_device_keyword", self._device_keyword)).strip()
            if new_kw and new_kw != self._device_keyword:
                self._device_keyword = new_kw
                need_reopen = True

            if "sample_rate" in audio_cfg:
                try:
                    new_sr = int(audio_cfg["sample_rate"])
                    if new_sr > 0 and new_sr != self._sample_rate:
                        self._sample_rate = new_sr
                        self._highpass = _HighPassFilter80Hz(sample_rate=new_sr, cutoff_hz=80.0)
                        need_reopen = True
                except (TypeError, ValueError):
                    pass

            if "channels" in audio_cfg:
                try:
                    new_ch = int(audio_cfg["channels"])
                    if new_ch in (1, 2) and new_ch != self._channels:
                        self._channels = new_ch
                        need_reopen = True
                except (TypeError, ValueError):
                    pass

            if need_reopen and self._stream is not None:
                logger.info("音频配置已变更，重新关闭旧流以便下次按新配置打开")
                self._close_stream_locked()

    @staticmethod
    def list_candidate_devices(keyword: str = "CABLE Input") -> list[OutputDeviceCandidate]:
        """按关键字枚举并按 HostAPI 稳定性排序的候选输出设备列表。

        当 keyword 为 VB-Cable 系列（如 "CABLE Input"）时，会将同虚拟线的
        "CABLE In 16ch" 作为次级兜底候选附加在主候选之后，防止主端点被独占占用时无法出声。
        """
        kw = keyword.strip().lower()
        if not kw:
            return []

        hostapis = sd.query_hostapis()
        devices = sd.query_devices()

        primary: list[OutputDeviceCandidate] = []
        fallback: list[OutputDeviceCandidate] = []
        allow_vbcable_16ch_fallback = ("cable" in kw) and ("16ch" not in kw)

        for idx, dev in enumerate(devices):
            max_out = int(dev.get("max_output_channels", 0) or 0)
            if max_out <= 0:
                continue

            name = str(dev.get("name", ""))
            name_lower = name.lower()
            ha_idx = int(dev.get("hostapi", 0))
            ha_name = (
                str(hostapis[ha_idx].get("name", ""))
                if 0 <= ha_idx < len(hostapis)
                else "unknown"
            )
            default_sr = int(round(float(dev.get("default_samplerate", 48000.0) or 48000.0)))

            if kw in name_lower:
                primary.append(
                    OutputDeviceCandidate(
                        index=idx,
                        name=name,
                        hostapi_index=ha_idx,
                        hostapi_name=ha_name,
                        max_output_channels=max_out,
                        default_samplerate=default_sr,
                        is_fallback=False,
                    )
                )
            elif allow_vbcable_16ch_fallback and "cable in 16ch" in name_lower:
                fallback.append(
                    OutputDeviceCandidate(
                        index=idx,
                        name=name,
                        hostapi_index=ha_idx,
                        hostapi_name=ha_name,
                        max_output_channels=max_out,
                        default_samplerate=default_sr,
                        is_fallback=True,
                    )
                )

        def sort_key(item: OutputDeviceCandidate) -> tuple[int, int]:
            prio = _HOSTAPI_PRIORITY.get(item.hostapi_name.lower(), 99)
            return (prio, item.index)

        primary.sort(key=sort_key)
        fallback.sort(key=sort_key)
        return primary + fallback

    def find_output_device(self, keyword: str | None = None) -> OutputDeviceCandidate | None:
        """返回首个匹配关键字（含首选 HostAPI）的输出设备。"""
        kw = keyword if keyword is not None else self._device_keyword
        candidates = self.list_candidate_devices(kw)
        return candidates[0] if candidates else None

    @_DualMethod
    def probe_vbcable_status(
        owner: Any,
        keyword: str | None = None,
    ) -> dict[str, Any]:
        """探测本机 VB-Cable 安装与默认录音设备状态（支持类方法与实例方法两种调用）。"""
        is_instance = isinstance(owner, CableAudioSink)
        if is_instance:
            with owner._lock:
                kw = keyword if keyword is not None else owner._device_keyword
                active_dev = owner._active_device
                stream_open = owner._stream is not None and bool(owner._stream.active)
                sample_rate = owner._stream_samplerate if stream_open else owner._sample_rate
        else:
            kw = keyword if keyword is not None else "CABLE Input"
            active_dev = None
            stream_open = False
            sample_rate = 16000

        try:
            candidates = CableAudioSink.list_candidate_devices(kw)
        except Exception:
            logger.debug("枚举 VB-Cable 候选设备失败", exc_info=True)
            candidates = []

        default_input_name = ""
        try:
            in_dev = sd.query_devices(kind="input")
            if isinstance(in_dev, dict):
                default_input_name = str(in_dev.get("name", "") or "")
        except Exception:
            logger.debug("查询系统默认录音设备失败", exc_info=True)

        selected = active_dev or (candidates[0] if candidates else None)
        active_endpoint_name = selected.name if selected is not None else ""
        is_fallback_16ch = bool(
            selected.is_fallback or ("16ch" in active_endpoint_name.lower())
        ) if selected is not None else False

        return {
            "installed": len(candidates) > 0,
            "keyword": kw,
            "candidates": [
                {
                    "index": c.index,
                    "name": c.name,
                    "hostapi_name": c.hostapi_name,
                    "max_output_channels": c.max_output_channels,
                    "default_samplerate": c.default_samplerate,
                    "is_fallback": c.is_fallback,
                }
                for c in candidates
            ],
            "active_endpoint_name": active_endpoint_name,
            "is_fallback_16ch": is_fallback_16ch,
            "is_stream_open": stream_open,
            "default_input_name": default_input_name,
            "default_input_is_cable": "cable output" in default_input_name.lower(),
            "sample_rate": int(sample_rate),
        }

    def play_test_tone(
        self,
        *,
        duration_sec: float = 0.25,
        freq_hz: float = 440.0,
        amplitude: float = 0.18,
    ) -> bool:
        """向 VB-Cable 注入 0.25s 轻柔 440Hz 正弦检测音并关闭流（绝不修改系统默认输出设备）。"""
        dur = max(0.05, min(2.0, float(duration_sec)))
        amp = max(0.01, min(0.5, float(amplitude)))
        sr = self._sample_rate
        total_samples = max(1, int(round(sr * dur)))

        t = np.arange(total_samples, dtype=np.float32) / float(sr)
        wave = np.sin(2.0 * math.pi * float(freq_hz) * t).astype(np.float32)

        # 10ms 淡入淡出包络，避免检测音起止咔嗒声
        fade_len = min(total_samples // 4, max(1, int(sr * 0.01)))
        if fade_len > 1:
            ramp = np.linspace(0.0, 1.0, fade_len, dtype=np.float32)
            wave[:fade_len] *= ramp
            wave[-fade_len:] *= ramp[::-1]

        pcm_all = np.clip(wave * amp * 32767.0, -32768.0, 32767.0).astype(np.int16)
        chunk_samples = max(160, int(sr * 0.02))  # 20ms 分块

        try:
            self.open()
            for start in range(0, total_samples, chunk_samples):
                chunk_bytes = pcm_all[start : start + chunk_samples].tobytes()
                self.write(chunk_bytes)
            return True
        except Exception:
            logger.warning("VB-Cable 测试音注入失败", exc_info=True)
            return False
        finally:
            try:
                self.close()
            except Exception:
                pass

    def _build_open_attempts(
        self, candidate: OutputDeviceCandidate
    ) -> list[tuple[int, int, Any]]:
        """为单个候选设备生成由优到次的 (samplerate, channels, extra_settings) 尝试组合。"""
        is_wasapi = "wasapi" in candidate.hostapi_name.lower()
        target_sr = self._sample_rate
        default_sr = candidate.default_samplerate
        target_ch = min(self._channels, candidate.max_output_channels)
        stereo_ch = min(2, candidate.max_output_channels)

        attempts: list[tuple[int, int, Any]] = []
        seen: set[tuple[int, int, bool]] = set()

        def add(sr: int, ch: int, use_auto_convert: bool) -> None:
            if sr <= 0 or ch <= 0:
                return
            key = (sr, ch, use_auto_convert)
            if key in seen:
                return
            seen.add(key)
            extra = sd.WasapiSettings(auto_convert=True) if (is_wasapi and use_auto_convert) else None
            attempts.append((sr, ch, extra))

        if is_wasapi:
            # WASAPI 优先启用 auto_convert 支持直接 16kHz，再回退设备原生采样率
            add(target_sr, target_ch, True)
            add(default_sr, target_ch, True)
            add(default_sr, target_ch, False)
            if stereo_ch != target_ch:
                add(default_sr, stereo_ch, True)
                add(default_sr, stereo_ch, False)
        else:
            # MME / DirectSound 优先 16kHz 单声道零重采样，再回退默认采样率与双声道
            add(target_sr, target_ch, False)
            add(default_sr, target_ch, False)
            if stereo_ch != target_ch:
                add(target_sr, stereo_ch, False)
                add(default_sr, stereo_ch, False)

        return attempts

    def open(self) -> OutputDeviceCandidate:
        """打开目标虚拟音频输出流（幂等，若已打开则直接复用并重置前端滤波器状态）。"""
        with self._lock:
            if self._stream is not None and self._stream.active and self._active_device is not None:
                return self._active_device

            self._close_stream_locked()
            self._reset_dsp_locked()
            candidates = self.list_candidate_devices(self._device_keyword)
            if not candidates:
                raise RuntimeError(
                    f"未找到包含关键字 {self._device_keyword!r} 的音频输出设备（请确认已安装 VB-Cable）"
                )

            errors: list[str] = []
            for cand in candidates:
                for sr, ch, extra in self._build_open_attempts(cand):
                    stream: sd.RawOutputStream | None = None
                    try:
                        stream = sd.RawOutputStream(
                            device=cand.index,
                            samplerate=sr,
                            channels=ch,
                            dtype="int16",
                            blocksize=0,
                            latency="low",
                            extra_settings=extra,
                        )
                        stream.start()
                        self._stream = stream
                        self._active_device = cand
                        self._stream_samplerate = sr
                        self._stream_channels = ch
                        self._resampler = (
                            _LinearResampler(self._sample_rate, sr)
                            if sr != self._sample_rate
                            else None
                        )
                        self._reset_level_window_locked()

                        if cand.is_fallback:
                            logger.warning(
                                "主输出设备 %r 不可用或被占用，已自动回退到同虚拟声卡端点: "
                                "[%d] %s (%s) sr=%d ch=%d",
                                self._device_keyword,
                                cand.index,
                                cand.name,
                                cand.hostapi_name,
                                sr,
                                ch,
                            )
                        else:
                            logger.info(
                                "已打开虚拟麦克风输出流: [%d] %s (%s) sr=%d ch=%d",
                                cand.index,
                                cand.name,
                                cand.hostapi_name,
                                sr,
                                ch,
                            )
                        return cand
                    except Exception as exc:
                        errors.append(
                            f"[{cand.index}] {cand.name} ({cand.hostapi_name}) "
                            f"sr={sr} ch={ch}: {exc}"
                        )
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                pass

            detail = "\n  - ".join(errors[-6:])
            raise RuntimeError(
                f"无法打开关键字 {self._device_keyword!r} 对应的音频输出设备，已尝试 {len(errors)} 种组合:\n  - {detail}"
            )

    def write(self, pcm16: bytes) -> None:
        """写入 int16 PCM 字节流，自动应用 80Hz 高通、Soft AGC、增益限幅、RMS 统计与必要重采样。"""
        if not pcm16:
            return
        if len(pcm16) % 2 != 0:
            raise ValueError(f"int16 PCM 字节长度必须为偶数，实际={len(pcm16)}")

        level_to_publish: float | None = None
        with self._lock:
            if self._stream is None or not self._stream.active:
                self.open()

            assert self._stream is not None
            raw_samples = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)

            # 80Hz 去底噪高通 + 柔和人声 AGC + 用户增益 + tanh 软限幅
            samples = self._process_frontend_locked(raw_samples)

            # 累积窗口能量并按 ~50ms 节流计算 audio.level（在释放锁后再发布，避免 AB-BA 死锁）
            level_to_publish = self._accumulate_level_locked(samples)

            # 采样率转换（仅在底层流采样率与输入采样率不同时触发）
            out_f32 = samples
            if self._resampler is not None:
                if self._channels == 1:
                    out_f32 = self._resampler.process(out_f32)
                else:
                    # 多声道输入降为单声道后再重采样
                    mono = out_f32.reshape(-1, self._channels).mean(axis=1)
                    out_f32 = self._resampler.process(mono)

            if out_f32.size > 0:
                np.clip(out_f32, -32768.0, 32767.0, out=out_f32)
                out_i16 = out_f32.astype(np.int16)

                # 声道扩展（例如单声道输入 -> 双声道输出设备）
                if self._stream_channels > 1 and (self._channels == 1 or self._resampler is not None):
                    out_i16 = np.repeat(out_i16[:, None], self._stream_channels, axis=1).reshape(-1)

                try:
                    self._stream.write(out_i16.tobytes())
                except Exception as exc:
                    logger.warning("写入虚拟麦克风音频流失败，尝试自动重建流: %s", exc)
                    self._close_stream_locked()
                    self.open()
                    assert self._stream is not None
                    self._stream.write(out_i16.tobytes())

        if level_to_publish is not None:
            self._publish_level(level_to_publish)

    def close(self) -> None:
        """结束当前语音推流；重置前端滤波状态，当 release_stream_when_idle=True 时立即释放句柄。"""
        with self._lock:
            self._reset_level_window_locked()
            self._reset_dsp_locked()
            if self._resampler is not None:
                self._resampler.reset()
            if self._release_stream_when_idle:
                self._close_stream_locked()

        self._publish_level(0.0)

    def force_close(self) -> None:
        """无条件释放音频流并取消事件订阅（程序退出时调用）。"""
        if self._unsub_config is not None:
            try:
                self._unsub_config()
            except Exception:
                pass
            self._unsub_config = None

        with self._lock:
            self._reset_level_window_locked()
            self._reset_dsp_locked()
            self._close_stream_locked()

        self._publish_level(0.0)

    def _close_stream_locked(self) -> None:
        stream = self._stream
        self._stream = None
        self._active_device = None
        if self._resampler is not None:
            self._resampler.reset()
            self._resampler = None

        if stream is not None:
            try:
                if stream.active:
                    stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def _reset_level_window_locked(self) -> None:
        self._rms_sq_sum = 0.0
        self._rms_count = 0
        self._last_level_ts = 0.0

    def _accumulate_level_locked(self, samples: np.ndarray) -> float | None:
        if self._event_bus is None or samples.size == 0:
            return None

        self._rms_sq_sum += float(np.dot(samples, samples))
        self._rms_count += int(samples.size)

        now = time.monotonic()
        if self._last_level_ts == 0.0:
            self._last_level_ts = now
            return None

        if (now - self._last_level_ts) >= _LEVEL_PUBLISH_INTERVAL_SEC and self._rms_count > 0:
            rms_raw = math.sqrt(self._rms_sq_sum / self._rms_count)
            rms_norm = min(1.0, max(0.0, rms_raw / 32768.0))
            self._rms_sq_sum = 0.0
            self._rms_count = 0
            self._last_level_ts = now
            return rms_norm
        return None

    def _publish_level(self, rms: float) -> None:
        if self._event_bus is not None:
            self._event_bus.publish("audio.level", {"rms": round(rms, 4)})

    def __enter__(self) -> CableAudioSink:
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
