"""端到端演示：采集鼠标麦克风 -> 厂商解码器解码 -> 输出 WAV。

流程：
  1. 通过 BLE GATT 触发语音会话并采集原始包
  2. 用 asc_lib.dll（32 位）解码成 PCM
  3. 写成 WAV 供试听

用法：python tools/voice_demo.py [秒数]
"""
import asyncio
import json
import pathlib
import shutil
import subprocess
import sys
import time
import wave

import numpy as np
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
TMP = pathlib.Path("C:/Temp")
HERE = pathlib.Path(__file__).parent


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return (b"\xfe\xdc\xba" + w1.to_bytes(2, "big")
            + len(body).to_bytes(2, "big") + body + b"\xef")


async def record(secs):
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        raise RuntimeError("取不到设备")
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        raise RuntimeError(
            "未找到 AF00 服务。常见原因：\n"
            "  1) 小爱鼠标官方软件正在运行，独占了连接 -> 请从托盘退出它\n"
            "  2) 鼠标休眠 -> 动一下鼠标后再试")
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if not (wr and nt):
        raise RuntimeError(
            "AF05/AF06 特征缺失（当前只拿到 %s）。\n"
            "  最可能的原因：官方软件正在运行并占用连接，请先退出它。" % list(ch.keys()))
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

    for i in (3, 2, 1):
        print(f"  {i}…", flush=True)
        await asyncio.sleep(1)

    # 链路自检：设备休眠时 0xD0 不会被响应，先确认它活着
    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.0)
    if not packets:
        raise RuntimeError(
            "设备没有响应信息查询，说明它已休眠。\n"
            "  请先动一下鼠标唤醒，然后立刻重新运行本脚本。")
    print(f"✓ 链路正常（自检收到 {len(packets)} 条）", flush=True)
    packets.clear()

    print(">>> 现在开始说话！说满 5~8 秒 <<<", flush=True)
    await send(build(0xD0, b"\x01"))
    await asyncio.sleep(secs)
    await send(build(0xD1))
    await asyncio.sleep(0.3)
    dev.close()

    audio = [p for p in packets if len(p) > 12 and p[8] == 0xD0]
    print(f"收到 {len(audio)} 个音频包（{len(audio)*0.02:.2f}s）", flush=True)
    return audio


def decode_with_vendor(audio):
    TMP.mkdir(exist_ok=True)
    # 注意：decode_all32.ps1 内硬编码读取 C:\Temp\full.bin
    binp = TMP / "full.bin"
    binp.write_bytes(b"".join(p[9:-1] for p in audio))
    old = TMP / "out.pcm"
    if old.exists():
        old.unlink()
    shutil.copy(HERE / "decode_all32.ps1", TMP / "decode_all32.ps1")
    ps32 = pathlib.Path(r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe")
    r = subprocess.run([str(ps32), "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(TMP / "decode_all32.ps1")],
                       capture_output=True, text=True, errors="ignore")
    for line in (r.stdout or "").splitlines():
        print("  " + line)
    pcm_path = TMP / "out.pcm"
    if not pcm_path.exists():
        raise RuntimeError("解码未产出 PCM")
    return np.frombuffer(pcm_path.read_bytes(), dtype=np.int16)


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 8.0
    audio = asyncio.run(record(secs))
    if len(audio) < 10:
        print("音频包太少，请动一下鼠标后重试")
        return 1

    print("解码中（调用厂商 asc_lib.dll）…", flush=True)
    pcm = decode_with_vendor(audio)
    if len(pcm) == 0:
        print("解码无输出")
        return 1

    dur = len(pcm) / 16000
    rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
    peak = int(np.max(np.abs(pcm)))
    print(f"\n解码结果: {dur:.2f}s  RMS={rms:.1f}  peak={peak}")

    out = HERE / f"voice_{time.strftime('%H%M%S')}.wav"
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    print(f"已保存: {out}")

    step = 8000
    env = [int(np.abs(pcm[i:i + step]).mean()) for i in range(0, max(len(pcm) - step, 1), step)]
    print(f"包络(每0.5s): {env}")
    if peak > 3000:
        print("✅ 波形峰值明显 -> 鼠标麦克风音频解码成功，可以听 WAV 确认")
    else:
        print("⚠ 峰值偏低，可能说话声音小或离鼠标较远")
    return 0


if __name__ == "__main__":
    sys.exit(main())
