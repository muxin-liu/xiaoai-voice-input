"""采集小爱鼠标语音流的原始 Opus 包，存盘供离线分析。

流程：订阅 AF06 -> 发 0xD0 启动语音 -> 收集 N 秒 -> 发 0xD1 停止。
输出：tools/capture/<时间戳>.json（每个包的 hex）+ 结构统计。
"""
import asyncio
import json
import pathlib
import sys
import time
from collections import Counter

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
OUT_DIR = pathlib.Path(__file__).parent / "capture"


def build(opcode: int, params: bytes = b"", sn: int = 1, want_resp: bool = True) -> bytes:
    word1 = (1 << 15) | ((1 if want_resp else 0) << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    pkt = word1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body
    return b"\xfe\xdc\xba" + pkt + b"\xef"


async def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
    print("请先动一下鼠标保持唤醒…", flush=True)
    await asyncio.sleep(1.5)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备")
        return 1
    result = await dev.get_gatt_services_async()
    af00 = next((s for s in result.services
                 if str(s.uuid).lower().startswith("0000af00")), None)
    if af00 is None:
        print("没找到 AF00")
        return 1
    cres = await af00.get_characteristics_async()
    ch = {str(c.uuid).lower()[4:8]: c for c in cres.characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if not (wr and nt):
        print("AF05/AF06 缺失")
        return 1

    packets = []

    def on_notify(sender, ev):
        try:
            raw = bytes(ev.characteristic_value)
        except Exception:
            raw = bytes(memoryview(ev.characteristic_value))
        packets.append(raw)

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    async def send(frame):
        w = DataWriter()
        w.write_bytes(frame)
        await wr.write_value_with_result_async(w.detach_buffer())

    print(f"发送语音启动 0xD0，采集 {secs:.0f} 秒…", flush=True)
    await send(build(0xD0, b"\x01"))
    await asyncio.sleep(secs)
    print("发送语音停止 0xD1", flush=True)
    await send(build(0xD1))
    await asyncio.sleep(0.4)

    dev.close()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%H%M%S")
    out = OUT_DIR / f"cap_{stamp}.json"
    out.write_text(json.dumps({"packets": [p.hex() for p in packets]}), "utf-8")

    audio = [p for p in packets if len(p) > 12 and p[8] == 0xD0]
    print("=" * 66)
    print(f"总通知 {len(packets)} 条，其中音频包 {len(audio)} 条")
    if audio:
        dur = len(audio) * 0.02
        print(f"推算时长 {dur:.2f}s（按 20ms/包），包率 {len(audio)/dur:.1f}/s")
        print(f"包长分布: {dict(Counter(len(p) for p in audio))}")
        print(f"第 10 字节(疑似长度字段) 取值: "
              f"{dict(Counter(p[9] for p in audio).most_common(6))}")
        print(f"payload 实际长度: {len(audio[0]) - 11}")
    print(f"已保存: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
