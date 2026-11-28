"""直接读取 1812 (HID over GATT) 的 Report 特征，绕开系统独占。

背景：
  COL03 是键盘集合，ReadFile 报 err=5（被 kbdhid 独占），RawInput 也收不到。
  但 BLE HID 的原始输入报告同时暴露在 GATT 的 1812 服务下（Report 特征 0x2A4D），
  可以直接订阅，看到设备真实发出的每一个 HID 报告。

  键盘类设备的按键天然是「按下+松开」成对上报，如果语音键伪装成键盘键，
  这里一定能看到 UP 事件。

用法：python tools/gatt_hid.py [秒数]
"""
import asyncio
import sys

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)

ADDR = 0xFC1499E5403C

PROPS = {0x01: "Broadcast", 0x02: "Read", 0x04: "WriteNoResp", 0x08: "Write",
         0x10: "Notify", 0x20: "Indicate", 0x40: "AuthSignedWrite",
         0x80: "ReliableWrite", 0x100: "WritableAux"}


def props_str(v):
    return "|".join(n for b, n in PROPS.items() if v & b) or "none"


def short(u):
    s = str(u).lower()
    if s.endswith("-0000-1000-8000-00805f9b34fb") and s.startswith("0000"):
        return "0x" + s[4:8].upper()
    return s


async def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 25.0
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备")
        return 1
    print(f"设备={dev.name!r} 连接={dev.connection_status}")

    res = await dev.get_gatt_services_async()
    hid_svc = None
    for s in res.services:
        if str(s.uuid).lower().startswith("00001812"):
            hid_svc = s
            break
    if hid_svc is None:
        print("没找到 1812 服务")
        return 1

    print("=" * 72)
    try:
        cres = await hid_svc.get_characteristics_async()
        print(f"1812 取特征状态: {cres.status}")
        chars = list(cres.characteristics)
        print(f"特征数量: {len(chars)}")
        for c in chars:
            print(f"  {short(c.uuid):<10} [{props_str(c.characteristic_properties)}] "
                  f"handle={getattr(c, 'attribute_handle', '?')}")
    except Exception as e:
        print(f"取特征失败: {type(e).__name__}: {e}")
        chars = []

    # 订阅所有 Report / Input Report
    subs = []
    for c in chars:
        u = short(c.uuid)
        if u not in ("0x2A4D", "0x2A22"):
            continue
        if not (c.characteristic_properties & 0x30):
            continue
        try:
            await c.write_client_characteristic_configuration_descriptor_async(
                GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)

            def handler(sender, ev, label=u):
                try:
                    p = bytes(ev.characteristic_value)
                except Exception:
                    p = bytes(memoryview(ev.characteristic_value))
                print(f"  >>> {label} {len(p)}B  {p.hex(' ')}", flush=True)

            c.add_value_changed(handler)
            subs.append(c)
            print(f"已订阅 {u}")
        except Exception as e:
            print(f"订阅 {u} 失败: {type(e).__name__}: {e}")

    print("=" * 72)
    if not subs:
        print("没有可订阅的 Report 特征。")
        print("可能原因：BLE HID 的 Report 需要加密/认证通道，普通 GATT client 拿不到。")
        dev.close()
        return 1

    print(f"监听 {secs:.0f} 秒。请按住语音键 2 秒后松开，重复 3 次；")
    print("期间动一下鼠标，确认能看到鼠标报告。")
    print("-" * 72, flush=True)
    await asyncio.sleep(secs)
    dev.close()
    print(f"结束，共订阅 {len(subs)} 个报告特征。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
