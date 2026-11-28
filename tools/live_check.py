"""实时语音采集 + 立即解码，用于确认数据里到底有没有人声。

流程：
  1. 等 5 秒（准备时间）
  2. 发 0xD0 开始录音，采集 N 秒（默认 8）
  3. 发 0xD1 停止
  4. 尝试 Speex / Opus 解码，打印波形包络与熵

判定：
  - 包络出现明显起伏（几十/几百以上） -> 数据是真的，格式也对
  - 全程接近 0                      -> 要么没说话，要么数据需要解密
  - 熵值接近 8.0/字节                -> 高度随机，加密嫌疑大

用法：python tools/live_check.py [秒数]
"""
import asyncio
import collections
import math
import pathlib
import struct
import sys
import time
import wave

import av
import numpy as np
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
RATE = 16000


def build(opcode, params=b"", sn=1, want_resp=True):
    w1 = (1 << 15) | ((1 if want_resp else 0) << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return b"\xfe\xdc\xba" + w1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body + b"\xef"


def entropy(data: bytes) -> float:
    if not data:
        return 0.0
    cnt = collections.Counter(data)
    n = len(data)
    return -sum((c / n) * math.log2(c / n) for c in cnt.values())


async def record(secs):
    print("请先动一下鼠标保持唤醒…", flush=True)
    await asyncio.sleep(1.5)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备")
        return None
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        print("没有 AF00")
        return None
    ch = {str(c.uuid).lower()[4:8]: c for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")

    packets = []

    def on_notify(sender, ev):
        try:
            packets.append(bytes(ev.characteristic_value))
        except Exception:
            packets.append(bytes(memoryview(ev.characteristic_value)))

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    async def send(f):
        w = DataWriter()
        w.write_bytes(f)
        await wr.write_value_with_result_async(w.detach_buffer())

    for i in (3, 2, 1):
        print(f"  {i} 秒后开始，请准备说话…", flush=True)
        await asyncio.sleep(1)
    print(">>> 现在开始说！随便说什么，说满 5 秒 <<<", flush=True)
    t0 = time.time()
    await send(build(0xD0, b"\x01"))
    await asyncio.sleep(secs)
    await send(build(0xD1))
    elapsed = time.time() - t0
    await asyncio.sleep(0.3)
    dev.close()

    audio = [p for p in packets if len(p) > 12 and p[8] == 0xD0]
    print(f"请求 {secs:.0f}s，实收 {len(audio)} 包（{len(audio)*0.02:.2f}s）")
    if elapsed < secs - 0.5:
        print(f"注意：脚本等了 {elapsed:.1f}s，设备可能中途自行停止（VAD 静音判定）")
    return audio


def decode_speex(audio):
    hdr = (b"Speex   " + b"1.2.0".ljust(20, b"\x00")
           + struct.pack("<13i", 1, 80, RATE, 1, 4, 1, -1, 320, 0, 1, 0, 0, 0))
    ctx = av.CodecContext.create("speex", "r")
    ctx.extradata = hdr
    ctx.sample_rate = RATE
    out, fails = [], 0
    for p in audio:
        try:
            for f in ctx.decode(av.Packet(p[10:-1])):
                out.append(f.to_ndarray().reshape(-1))
        except Exception:
            fails += 1
    return (np.concatenate(out) if out else None), fails


def report(pcm, tag):
    dur = len(pcm) / RATE
    rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
    peak = int(np.max(np.abs(pcm)))
    step = RATE // 4  # 0.25s
    env = [int(np.abs(pcm[i:i + step]).mean()) for i in range(0, max(len(pcm) - step, 1), step)]
    print(f"\n[{tag}] 时长 {dur:.2f}s  RMS {rms:.1f}  峰值 {peak}")
    print(f"  包络(每0.25s): {env}")
    loud = sum(1 for v in env if v > 30)
    print(f"  有声片段: {loud}/{len(env)}")
    return rms, peak, loud


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 8.0
    audio = asyncio.run(record(secs))
    if not audio:
        print("没收到音频包")
        return 1

    payload = b"".join(p[10:-1] for p in audio)
    print(f"\n载荷 {len(payload)} 字节，香农熵 = {entropy(payload):.2f} bits/byte"
          f"（8.0 表示完全随机，加密或高压缩）")

    pcm, fails = decode_speex(audio)
    if pcm is None:
        print("Speex 解码无输出")
        return 1
    rms, peak, loud = report(pcm, "speex")
    print(f"  解码失败包: {fails}")

    out = pathlib.Path(__file__).parent / f"live_{time.strftime('%H%M%S')}.wav"
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.clip(pcm, -32768, 32767).astype(np.int16).tobytes())
    print(f"\n已保存 {out.name}")

    print("\n判定：")
    if loud >= 3:
        print("  ✅ 波形有明显起伏 —— 音频链路打通，格式正确")
    elif rms < 5:
        print("  ❌ 全静音。请确认刚才确实说话了；若确认说了，则数据需解密或格式另有所在")
    return 0


if __name__ == "__main__":
    sys.exit(main())
