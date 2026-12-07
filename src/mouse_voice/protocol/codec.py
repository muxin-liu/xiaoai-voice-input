"""小米小爱蓝牙语音鼠标 Opus 音频解码器（基于独立 libopus-0.dll）。

真机协议实测结论（见 docs/protocol.md）：
- 鼠标通过 0xAF06 推送的每帧音频固定 40 字节（20ms / 帧，50 包/秒）。
- 首字节恒为 0x18（炬芯/小爱自定义头），后续 39 字节为标准 Opus CELT-only
  Wideband (16 kHz / mono / 20 ms) 编码负载。
- 将首字节 0x18 替换为 RFC 6716 标准 TOC 字节 0xB8 后送入 libopus，即可解码出
  320 个 int16 采样点（640 字节 16kHz 单声道 PCM）。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

# 协议固定常量
RAW_FRAME_BYTES = 40
MOUSE_HEADER_BYTE = 0x18
OPUS_CELT_WB_20MS_MONO_TOC = 0xB8
OPUS_OK = 0
OPUS_RESET_STATE = 4028


def resolve_libopus_path(explicit_path: Path | str | None = None) -> Path:
    """定位 libopus-0.dll，兼容源码运行与 PyInstaller 打包（sys._MEIPASS）。"""
    if explicit_path is not None:
        candidate = Path(explicit_path).resolve()
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"指定的 libopus 动态库不存在: {candidate}")

    candidates: list[Path] = []

    # 1. PyInstaller 单文件 / 目录打包解压目录
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        base = Path(meipass)
        candidates.extend(
            [
                base / "mouse_voice" / "protocol" / "bin" / "libopus-0.dll",
                base / "protocol" / "bin" / "libopus-0.dll",
                base / "bin" / "libopus-0.dll",
                base / "libopus-0.dll",
            ]
        )

    # 2. 打包后的可执行文件同级目录
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend(
            [
                exe_dir / "mouse_voice" / "protocol" / "bin" / "libopus-0.dll",
                exe_dir / "bin" / "libopus-0.dll",
                exe_dir / "libopus-0.dll",
            ]
        )

    # 3. 源码目录：src/mouse_voice/protocol/bin/libopus-0.dll
    module_dir = Path(__file__).resolve().parent
    candidates.extend(
        [
            module_dir / "bin" / "libopus-0.dll",
            module_dir / "libopus-0.dll",
        ]
    )

    for path in candidates:
        if path.is_file():
            return path

    searched = "\n  - ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"未找到 libopus-0.dll，已搜索路径:\n  - {searched}")


def _load_libopus(dll_path: Path) -> ctypes.CDLL:
    """加载 libopus-0.dll 并配置标准 C 接口签名。"""
    lib = ctypes.CDLL(str(dll_path))

    lib.opus_get_version_string.argtypes = []
    lib.opus_get_version_string.restype = ctypes.c_char_p

    lib.opus_decoder_create.argtypes = [
        ctypes.c_int32,  # Fs (sample_rate)
        ctypes.c_int,  # channels
        ctypes.POINTER(ctypes.c_int),  # error
    ]
    lib.opus_decoder_create.restype = ctypes.c_void_p

    lib.opus_decode.argtypes = [
        ctypes.c_void_p,  # st
        ctypes.c_char_p,  # data (NULL for PLC)
        ctypes.c_int32,  # len
        ctypes.POINTER(ctypes.c_int16),  # pcm
        ctypes.c_int,  # frame_size (samples per channel)
        ctypes.c_int,  # decode_fec
    ]
    lib.opus_decode.restype = ctypes.c_int

    lib.opus_decoder_ctl.argtypes = [
        ctypes.c_void_p,  # st
        ctypes.c_int,  # request
    ]
    lib.opus_decoder_ctl.restype = ctypes.c_int

    lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_decoder_destroy.restype = None

    return lib


class OpusMouseDecoder:
    """小爱语音鼠标专用 Opus 解码器（线程安全，支持 PLC 与上下文管理）。"""

    def __init__(
        self,
        sample_rate: int = 16000,
        channels: int = 1,
        dll_path: Path | str | None = None,
    ) -> None:
        if sample_rate not in (8000, 12000, 16000, 24000, 48000):
            raise ValueError(f"不支持的 Opus 采样率: {sample_rate}")
        if channels not in (1, 2):
            raise ValueError(f"不支持的声道数: {channels}")

        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_samples = sample_rate * 20 // 1000  # 20ms: 16000Hz -> 320 samples
        self.frame_bytes = self.frame_samples * channels * 2  # int16 -> 640 bytes

        self._dll_path = resolve_libopus_path(dll_path)
        self._lib = _load_libopus(self._dll_path)
        self._lock = threading.Lock()
        self._decoder: int | None = None
        self._pcm_buf = (ctypes.c_int16 * (self.frame_samples * self.channels))()

        self._create_decoder()
        logger.debug(
            "OpusMouseDecoder 已初始化: version=%s sr=%d ch=%d dll=%s",
            self.version,
            self.sample_rate,
            self.channels,
            self._dll_path,
        )

    def _create_decoder(self) -> None:
        err = ctypes.c_int(0)
        st = self._lib.opus_decoder_create(self.sample_rate, self.channels, ctypes.byref(err))
        if not st or err.value != OPUS_OK:
            raise RuntimeError(f"opus_decoder_create 失败: error={err.value}")
        self._decoder = st

    @property
    def version(self) -> str:
        raw = self._lib.opus_get_version_string()
        return raw.decode("utf-8", errors="replace") if raw else "unknown"

    @property
    def is_closed(self) -> bool:
        return self._decoder is None

    def decode(self, raw40: bytes) -> bytes:
        """解码单帧 40 字节鼠标音频负载，返回 640 字节 int16 PCM（16kHz 单声道 20ms）。"""
        if not isinstance(raw40, (bytes, bytearray, memoryview)):
            raise TypeError(f"raw40 必须为字节类型，实际收到: {type(raw40).__name__}")

        raw_bytes = bytes(raw40)
        if len(raw_bytes) != RAW_FRAME_BYTES:
            raise ValueError(
                f"音频帧长度必须为 {RAW_FRAME_BYTES} 字节，实际收到 {len(raw_bytes)} 字节"
            )

        if raw_bytes[0] != MOUSE_HEADER_BYTE and raw_bytes[0] != OPUS_CELT_WB_20MS_MONO_TOC:
            logger.debug(
                "音频帧首字节非预期 0x18 (实际 0x%02X)，仍按规范替换为 0xB8",
                raw_bytes[0],
            )

        opus_packet = bytes([OPUS_CELT_WB_20MS_MONO_TOC]) + raw_bytes[1:]

        with self._lock:
            if self._decoder is None:
                raise RuntimeError("OpusMouseDecoder 已关闭，无法继续解码")

            decoded_samples = self._lib.opus_decode(
                self._decoder,
                opus_packet,
                len(opus_packet),
                self._pcm_buf,
                self.frame_samples,
                0,
            )
            if decoded_samples < 0:
                raise RuntimeError(f"opus_decode 解码失败，错误码={decoded_samples}")

            n_bytes = decoded_samples * self.channels * 2
            return ctypes.string_at(self._pcm_buf, n_bytes)

    def decode_plc(self) -> bytes:
        """执行 Opus 丢包隐藏（PLC），传 NULL 指针生成 20ms 过渡 PCM（640 字节）。"""
        with self._lock:
            if self._decoder is None:
                raise RuntimeError("OpusMouseDecoder 已关闭，无法执行 PLC")

            decoded_samples = self._lib.opus_decode(
                self._decoder,
                None,
                0,
                self._pcm_buf,
                self.frame_samples,
                0,
            )
            if decoded_samples < 0:
                raise RuntimeError(f"opus_decode PLC 失败，错误码={decoded_samples}")

            n_bytes = decoded_samples * self.channels * 2
            return ctypes.string_at(self._pcm_buf, n_bytes)

    def reset(self) -> None:
        """重置内部解码器状态（在每次开启新一轮语音推流前调用可消除残留帧影响）。"""
        with self._lock:
            if self._decoder is None:
                raise RuntimeError("OpusMouseDecoder 已关闭，无法重置")

            ret = self._lib.opus_decoder_ctl(self._decoder, OPUS_RESET_STATE)
            if ret != OPUS_OK:
                logger.warning("opus_decoder_ctl(OPUS_RESET_STATE) 返回 %d，重建解码器实例", ret)
                self._lib.opus_decoder_destroy(self._decoder)
                self._decoder = None
                self._create_decoder()

    def close(self) -> None:
        """释放底层 libopus 解码器内存（幂等）。"""
        with self._lock:
            if self._decoder is not None:
                try:
                    self._lib.opus_decoder_destroy(self._decoder)
                finally:
                    self._decoder = None

    def __enter__(self) -> OpusMouseDecoder:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
