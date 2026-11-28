"""模拟官方软件行为：收到语音键按下就自动发 0xD0 启动语音会话，
然后再观察松手时设备是否会发出「结束」信号。

背景：单独监听时只看到「按下」(cb 01)，从不出现「松开」。
假设：设备只有在语音会话被激活后才会在松手时上报结束。

用法：python tools/key_auto.py [秒数]
  按下语音键 -> 脚本自动启动语音 -> 说话 -> 松手 -> 观察是否出现结束信号
"""
import asyncio
import sys
import time

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C

NAMES = {
    0x01: "XM_DATA", 0x02: "信息查询", 0x0A: "通讯方式", 0x0F: "解除配对",
    0x40: "按键上报", 0x41: "心跳", 0xD0: "语音开始", 0xD1: "语音停止",
    0xD2: "语音取消", 0xD3: "长按通知",
}
KEY_NAMES = {0xCB: "语音键(短按)", 0xCC: "语音键(按住)",
             0xC9: "翻译键", 0xCF: "中键", 0xCE: "左拨", 0xCD: "右拨"}


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return b"\xfe\xdc\xba" + w1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body + b"\xef"


async def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备")
        return 1
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")

    loop = asyncio.get_running_loop()
    audio_count = [0]
    session_active = [False]
    t_start = time.time()

    async def send(frame):
        w = DataWriter()
        w.write_bytes(frame)
        return await wr.write_value_with_result_async(w.detach_buffer())

    def stamp():
        return f"{time.time() - t_start:6.2f}s"

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))

        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            audio_count[0] += 1
            return

        if p[:3] == b"\xfe\xdc\xba" and len(p) >= 9:
            w1 = int.from_bytes(p[3:5], "big")
            opcode = w1 & 0xFF
            tag = "CMD" if w1 & 0x8000 else "RSP"
            body = p[7:-1]
            name = NAMES.get(opcode, f"0x{opcode:02X}")
            extra = ""
            if opcode == 0x40 and len(body) >= 3:
                # body = [SN, 按键码, 状态]
                sn, code, state = body[0], body[1], body[2]
                extra = f"  <- {KEY_NAMES.get(code, hex(code))} " \
                        f"{'按下' if state == 1 else '松开' if state == 0 else f'状态{state}'}" \
                        f" (SN={sn})"
                if state == 1:
                    asyncio.run_coroutine_threadsafe(send(build(0xD0, b"\x01")), loop)
                    extra += " [发0xD0启动]"
                elif state == 0:
                    asyncio.run_coroutine_threadsafe(send(build(0xD1)), loop)
                    extra += " [发0xD1停止]"
            print(f"  [{stamp()}][{tag}] {name:<10} {len(p):3d}B  {body.hex(' ')}{extra}",
                  flush=True)
        else:
            print(f"  [{stamp()}][RAW] {len(p):3d}B  {p.hex(' ')}", flush=True)

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    # 自检
    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.0)

    print("-" * 74)
    print(f"监听 {secs:.0f} 秒。请这样做 3 次：")
    print("  按住红色语音键 2 秒，边说边松手，间隔 1 秒再重复")
    print("  （脚本会自动帮你启动语音会话，模拟官方软件的行为）")
    print("-" * 74, flush=True)

    await asyncio.sleep(secs)
    dev.close()

    print("-" * 74)
    print(f"音频包计数: {audio_count[0]}")
    print("如果出现了「松开」，说明设备会发释放信号，只是需要会话激活。")
    print("如果仍然只有「按下」，说明释放信号走的是别的通道。")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
