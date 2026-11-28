"""监听 AF06 上的非音频包（重点是 0x40 按键上报）。

音频数据包（OpCode 0x01）已被证实是密文，解不开；
但按键上报 / 状态通知通常走明文控制通道，不受加密影响。

用法：python tools/key_mma.py [秒数]
  运行后按语音键 / 翻译键 / 滚轮中键，观察是否出现非 0x01 的包。
"""
import asyncio
import sys

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C

NAMES = {
    0x01: "XM_DATA(音频)",
    0x02: "信息查询",
    0x0A: "通知通讯方式",
    0x40: "按键上报",
    0x41: "心跳",
    0xD0: "语音开始",
    0xD1: "语音停止",
    0xD2: "语音取消",
    0xD3: "长按通知",
}


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return b"\xfe\xdc\xba" + w1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body + b"\xef"


async def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备")
        return 1
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        print("没有 AF00")
        return 1
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")

    seen = []

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        # 音频数据包固定 50 字节且 p[8]==0xD0，其余一律原样打印
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            return
        if len(p) < 4:
            print(f"  [RAW] {len(p)}B  {p.hex(' ')}", flush=True)
            return
        has_pre = p[:3] == b"\xfe\xdc\xba"
        if has_pre and len(p) >= 9:
            w1 = int.from_bytes(p[3:5], "big")
            opcode = w1 & 0xFF
            tag = "CMD" if w1 & 0x8000 else "RSP"
            name = NAMES.get(opcode, f"0x{opcode:02X}")
            body = p[7:-1].hex(" ")
            print(f"  [{tag}] {name:<12} {len(p):3d}B  {body}", flush=True)
        else:
            print(f"  [RAW] {len(p):3d}B  {p.hex(' ')}", flush=True)
        seen.append(int.from_bytes(p[3:5], "big") & 0xFF if has_pre else -1)

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    # 自检
    w = DataWriter()
    w.write_bytes(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await wr.write_value_with_result_async(w.detach_buffer())
    await asyncio.sleep(1.0)

    print("-" * 66)
    print(f"监听 {secs:.0f} 秒。现在请依次：")
    print("  1) 按一下红色语音键（短按）")
    print("  2) 按一下侧面翻译键")
    print("  3) 按压滚轮（中键）")
    print("  4) 拨动滚轮左右")
    print("-" * 66, flush=True)

    await asyncio.sleep(secs)
    dev.close()

    print("-" * 66)
    audio = seen.count(0x01)
    others = [x for x in seen if x != 0x01]
    if others:
        print(f"捕获到控制类包 {len(others)} 条，OpCode: "
              + ", ".join(f"0x{x:02X}" for x in sorted(set(others))))
        if 0x40 in others:
            print("✅ 按键上报(0x40)是明文的 —— 轻量方案可行")
    else:
        print("没有捕获到任何控制类包。")
        print("可能原因：按键事件只在完成认证后上报，或走的是别的通道。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
