"""对照实验：同一段录音里切出「静音段」和「说话段」，比较原始字节。

这个方法不依赖解码器是否正确 —— 直接看编码数据本身是否随声音变化。

流程：
  倒数 3 秒 -> 开始录音 12 秒
  前 3 秒保持安静，第 3 秒提示「现在说话」，后 9 秒说话

判据：
  两段字节统计明显不同 -> 音频真实在传（编码/加密正常），问题只在解码参数
  两段几乎一致         -> 数据与声音无关，方向需要重估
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
SILENT_SEC = 3
SPEECH_SEC = 9


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return b"\xfe\xdc\xba" + w1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body + b"\xef"


def entropy(data):
    if not data:
        return 0.0
    cnt = collections.Counter(data)
    n = len(data)
    return -sum((c / n) * math.log2(c / n) for c in cnt.values())


def decode_speex(audio, rate=16000, mode=1, fs=320, cut=1):
    hdr = (b"Speex   " + b"1.2.0".ljust(20, b"\x00")
           + struct.pack("<13i", 1, 80, rate, mode, 4, 1, -1, fs, 0, 1, 0, 0, 0))
    ctx = av.CodecContext.create("speex", "r")
    ctx.extradata = hdr
    ctx.sample_rate = rate
    out = []
    for p in audio:
        try:
            for f in ctx.decode(av.Packet(p[9:-1][cut:])):
                out.append(f.to_ndarray().reshape(-1))
        except Exception:
            pass
    return np.concatenate(out) if out else np.zeros(1, dtype=np.int16)


async def record():
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        return None
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        return None
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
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
        return await wr.write_value_with_result_async(w.detach_buffer())

    # 链路自检：先发信息查询，确认设备活着
    print("正在自检链路…", flush=True)
    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.2)
    if not packets:
        print("✗ 设备没有响应信息查询，说明连接未就绪。")
        print("  请动一下鼠标把它唤醒，然后重新运行本脚本。")
        dev.close()
        return None
    print(f"✓ 链路正常（自检收到 {len(packets)} 条应答）", flush=True)
    packets.clear()

    print("-" * 66, flush=True)
    for i in (3, 2, 1):
        print(f"  {i}…", flush=True)
        await asyncio.sleep(1)
    print(">>> 开始录音。前 3 秒请保持安静！<<<", flush=True)
    st = await send(build(0xD0, b"\x01"))
    print(f"    启动命令写入状态: {getattr(st, 'status', '?')}", flush=True)
    t0 = time.time()
    await asyncio.sleep(SILENT_SEC)
    print(">>> 现在开始说话！说 8~9 秒，随便说什么 <<<", flush=True)
    await asyncio.sleep(SPEECH_SEC)
    print(">>> 停止 <<<", flush=True)
    await send(build(0xD1))
    total = time.time() - t0
    await asyncio.sleep(0.3)
    dev.close()
    print(f"实际录制 {total:.1f}s，收到 {len(packets)} 条通知", flush=True)
    return packets


def analyze(packets):
    audio = [p for p in packets if len(p) > 12 and p[8] == 0xD0]
    if len(audio) < 20:
        print(f"音频包只有 {len(audio)} 个，设备几乎没发数据。收到的通知：")
        for p in packets[:8]:
            print("   " + p.hex())
        return 1

    n_sil = int(SILENT_SEC / 0.02)
    sil = audio[:n_sil]
    spk = audio[n_sil:]
    print("=" * 72)
    print(f"音频包 {len(audio)} 个 | 静音段 {len(sil)} 个 | 说话段 {len(spk)} 个")

    def stats(seg, tag):
        blob = b"".join(p[10:-1] for p in seg)
        ent = entropy(blob)
        uniq = len(set(blob))
        print(f"{tag}: {len(seg)} 包, {len(blob)} 字节, 熵={ent:.2f}, 不同字节值={uniq}")
        p10 = collections.Counter(p[10] for p in seg)
        print(f"    p[10] top5: {[(hex(k), v) for k, v in p10.most_common(5)]}")
        return blob

    b_sil = stats(sil, "静音段")
    b_spk = stats(spk, "说话段")

    # 字节级差异：同长度部分逐字节比较
    n = min(len(b_sil), len(b_spk))
    if n:
        a = np.frombuffer(b_sil[:n], dtype=np.uint8).astype(np.int16)
        b = np.frombuffer(b_spk[:n], dtype=np.uint8).astype(np.int16)
        diff = np.abs(a - b)
        same_ratio = float(np.mean(diff == 0))
        print(f"\n逐字节比较({n} 字节): 相同比例 {same_ratio*100:.1f}%, "
              f"平均绝对差 {diff.mean():.1f}")

    print("-" * 72)
    ps = decode_speex(sil)
    pk = decode_speex(spk)
    for name, pcm in (("静音段解码", ps), ("说话段解码", pk)):
        rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
        print(f"{name}: {len(pcm)/RATE:.2f}s RMS={rms:.1f} peak={int(np.max(np.abs(pcm)))}")

    print("=" * 72)
    rs = float(np.sqrt(np.mean(ps.astype(np.float64) ** 2)))
    rk = float(np.sqrt(np.mean(pk.astype(np.float64) ** 2)))
    if rk > rs * 3 and rk > 20:
        print("判定: 说话段能量显著高于静音段 -> 音频链路完全打通，解码正确")
    elif abs(entropy(b_spk) - entropy(b_sil)) > 0.05 or same_ratio < 0.5:
        print("判定: 数据随声音变化明显 -> 音频真实在传，但解码参数需调整")
    else:
        print("判定: 两段数据几乎一致 -> 声音没有进入数据，需重估假设")

    out = pathlib.Path(__file__).parent / f"cmp_{time.strftime('%H%M%S')}.wav"
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.clip(pk, -32768, 32767).astype(np.int16).tobytes())
    print(f"说话段已存 {out.name}")
    return 0


def main():
    packets = asyncio.run(record())
    if not packets:
        print("采集失败")
        return 1
    return analyze(packets)


if __name__ == "__main__":
    sys.exit(main())
