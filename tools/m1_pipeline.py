"""M1：把鼠标麦克风变成系统麦克风（最小可用）。

链路：BLE 采集 40B 帧 -> 32 位解码子进程 -> 16kHz PCM -> CABLE In 16ch

用法：
  python tools/m1_pipeline.py            # 采集并实时播放，Ctrl+C 停止
  python tools/m1_pipeline.py --seconds 20

验收：运行期间用系统「录音机」录一段，应能听到鼠标麦克风收到的声音。
"""
import argparse
import asyncio
import collections
import pathlib
import struct
import subprocess
import sys
import threading
import time

import numpy as np
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
HERE = pathlib.Path(__file__).parent
PY32 = HERE / "py32" / "python.exe"
DECODE_SVC = HERE / "decode_service.py"

PKT = 40
SAMPLES = 320
BATCH = 1                 # 逐帧解码：单帧仅 0.067ms，实时性优先
OUT_DEVICE = 8            # CABLE In 16ch (MME)
OUT_CHANNELS = 2
OUT_RATE = 16000


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return (b"\xfe\xdc\xba" + w1.to_bytes(2, "big")
            + len(body).to_bytes(2, "big") + body + b"\xef")


class DecoderService:
    """32 位常驻解码子进程。"""

    def __init__(self):
        self.proc = subprocess.Popen(
            [str(PY32), str(DECODE_SVC)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=None, bufsize=0)  # stderr 继承，避免管道堆积阻塞
        print("  等待解码服务就绪…", flush=True)
        n = self._read_u32(timeout=10)
        if n is None:
            err = self.proc.stderr.read(500).decode("utf-8", "ignore")
            raise RuntimeError(f"解码服务启动失败: {err}")
        self._lock = threading.Lock()
        print("✓ 解码服务就绪（32 位）", flush=True)

    def _read_u32(self, timeout=None):
        head = self.proc.stdout.read(4)
        if not head or len(head) < 4:
            return None
        return struct.unpack("<I", head)[0]

    def decode(self, frames):
        """frames: list[bytes(40)] -> bytes(PCM int16) 或 None"""
        with self._lock:
            payload = b"".join(frames)
            try:
                self.proc.stdin.write(struct.pack("<I", len(frames)) + payload)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                return None
            n = self._read_u32()
            if n is None:
                return None
            if n == 0:
                return b""
            data = self.proc.stdout.read(n)
            return data if data and len(data) == n else None

    def close(self):
        try:
            self.proc.stdin.write(struct.pack("<I", 0))
            self.proc.stdin.flush()
        except Exception:
            pass
        try:
            self.proc.terminate()
        except Exception:
            pass


class Player:
    """把 PCM 写入虚拟声卡。缓冲不足时补静音，避免欠载爆音。

    注意：sounddevice 必须延迟到 BLE 连接建立之后再导入，
    否则 PortAudio 会把 COM apartment 改成 MTA，导致 WinRT GATT 死锁。
    """

    def __init__(self, device=OUT_DEVICE, channels=OUT_CHANNELS, rate=OUT_RATE):
        import sounddevice as sd
        self.sd = sd
        self.buf = collections.deque()
        self.lock = threading.Lock()
        self.underruns = 0
        self.played = 0        # 实际播放的 PCM 样本数（不含补零）
        self.padded = 0        # 补零样本数
        self.started = False
        self.prefill = 15      # 预缓冲 15 帧（300ms）再开播，避免起始断续
        self.src_peak = 0      # 送进来的 PCM 峰值（判断源是否静音）
        self.src_frames = 0
        self.stream = sd.OutputStream(
            device=device, channels=channels, samplerate=rate,
            dtype="int16", blocksize=SAMPLES, callback=self._cb)

    def _cb(self, outdata, frames, time_info, status):
        with self.lock:
            chunks = []
            need = frames
            while need > 0 and self.buf:
                c = self.buf[0]
                if len(c) > need:
                    chunks.append(c[:need])
                    self.buf[0] = c[need:]
                    self.played += need
                    need = 0
                else:
                    chunks.append(c)
                    self.buf.popleft()
                    self.played += len(c)
                    need -= len(c)
        if need > 0:
            if self.started:
                self.underruns += 1
            self.padded += need
            chunks.append(np.zeros(need, dtype=np.int16))
        arr = np.concatenate(chunks) if chunks else np.zeros(frames, dtype=np.int16)
        outdata[:, 0] = arr
        if outdata.shape[1] > 1:
            outdata[:, 1] = arr

    def push(self, pcm_bytes):
        if not pcm_bytes:
            return
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).copy()
        self.src_peak = max(self.src_peak, int(np.max(np.abs(arr))) if arr.size else 0)
        self.src_frames += 1
        start_now = False
        with self.lock:
            self.buf.append(arr)
            if not self.started and len(self.buf) >= self.prefill:
                self.started = True
                start_now = True
        if start_now:
            self.stream.start()

    def close(self):
        try:
            if self.started:
                self.stream.stop()
        except Exception:
            pass
        try:
            self.stream.close()
        except Exception:
            pass


async def collect(seconds):
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    print("  正在连接 BLE…", flush=True)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        raise RuntimeError("取不到设备对象")
    print(f"  已连接 {dev.name}，枚举服务…", flush=True)
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        raise RuntimeError("未找到 AF00（官方软件占用或设备休眠）")
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if not (wr and nt):
        raise RuntimeError("AF05/AF06 缺失：官方软件可能占用，或需重启蓝牙服务")

    async def send(frame):
        w = DataWriter()
        w.write_bytes(frame)
        return await wr.write_value_with_result_async(w.detach_buffer())

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)

    # BLE 就绪后再碰音频栈（PortAudio 初始化会改变 COM apartment，必须在 WinRT 之后）
    print("  启动解码服务与播放流…", flush=True)
    decoder = DecoderService()
    player = Player()
    print(f"  播放: {player.sd.query_devices(OUT_DEVICE)['name']} "
          f"ch={OUT_CHANNELS} rate={OUT_RATE}", flush=True)

    pending = []
    frames = collections.Counter()

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            frames["audio"] += 1
            pending.append(p[9:-1])
            if len(pending) >= BATCH:
                pcm = decoder.decode(list(pending))
                pending.clear()
                if pcm:
                    player.push(pcm)
        elif p[:3] == b"\xfe\xdc\xba" and len(p) >= 9:
            op = int.from_bytes(p[3:5], "big") & 0xFF
            if op == 0x0E:
                print("  ● 设备上报：说完了", flush=True)

    nt.add_value_changed(on_notify)

    # 自检
    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.0)
    print("✓ 已订阅，启动语音会话…", flush=True)
    await send(build(0xD0, b"\x01"))

    print(f">>> 开始采集 {seconds:.0f} 秒，对着鼠标说话（Ctrl+C 提前结束）<<<", flush=True)
    try:
        if seconds > 0:
            await asyncio.sleep(seconds)
        else:
            while True:
                await asyncio.sleep(1)
                print(f"  采集 {frames['audio']} 帧…", flush=True)
    finally:
        await send(build(0xD1))
        await asyncio.sleep(0.2)
        dev.close()
        player.close()
        decoder.close()

    dur = frames["audio"] * 0.02
    print(f"\n采集结束：{frames['audio']} 帧 -> {dur:.2f}s", flush=True)
    print(f"播放统计: 实际播放 {player.played} 样本 ({player.played/OUT_RATE:.2f}s), "
          f"补零 {player.padded} 样本, 欠载 {player.underruns} 次", flush=True)
    print(f"源数据: {player.src_frames} 块, 峰值 {player.src_peak} "
          f"({'⚠ 静音' if player.src_peak < 100 else '有音频'})", flush=True)
    return frames["audio"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=15.0,
                    help="采集时长，0 表示一直跑")
    args = ap.parse_args()

    if not PY32.exists():
        print(f"缺少 32 位 Python: {PY32}")
        return 1

    print(f"目标输出: CABLE In 16ch (dev={OUT_DEVICE}) ch={OUT_CHANNELS} rate={OUT_RATE}")

    try:
        asyncio.run(collect(args.seconds))
    except KeyboardInterrupt:
        print("\n已中断")
    except Exception as e:
        print(f"✗ {type(e).__name__}: {e}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
