"""用 WinRT 直接按地址访问已配对 BLE 设备，枚举 GATT 服务与特征。

与 bleak 的区别：不依赖广播缓存，能从系统已配对记录直接取设备对象，
适合「已连接、不广播」的 BLE HID 设备。

用法：python tools/gatt_winrt.py [--listen 秒数]
"""
import argparse
import asyncio
import sys

from winrt.windows.devices.bluetooth import BluetoothLEDevice

ADDR = 0xFC1499E5403C

PROPS = {
    0x01: "Broadcast", 0x02: "Read", 0x04: "WriteNoResp", 0x08: "Write",
    0x10: "Notify", 0x20: "Indicate", 0x40: "AuthSignedWrite",
    0x80: "ReliableWrite", 0x100: "WritableAux",
}


def shorten(uuid) -> str:
    u = str(uuid).lower()
    suffix = "-0000-1000-8000-00805f9b34fb"
    if u.endswith(suffix) and u.startswith("0000"):
        return "0x" + u[4:8].upper()
    return u


def props_str(v: int) -> str:
    return "|".join(n for bit, n in PROPS.items() if v & bit) or "none"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=0, help="订阅通知并监听的秒数")
    args = ap.parse_args()

    print("请先动一下鼠标，让它保持唤醒…", flush=True)
    await asyncio.sleep(2)

    print(f"取设备对象 0x{ADDR:012X}", flush=True)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("失败：无法取到设备对象（可能未配对）。")
        return 1

    print(f"名称={dev.name!r}  连接状态={dev.connection_status}", flush=True)
    try:
        access = dev.device_access_information.current_status
        print(f"访问权限: {access}", flush=True)
    except Exception:
        pass

    try:
        result = await dev.get_gatt_services_async()
    except Exception as e:
        print(f"取服务失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(f"GATT 状态: {result.status}", flush=True)
    print("=" * 74)

    af00 = None
    for svc in result.services:
        print(f"[SERVICE] {shorten(svc.uuid)}")
        try:
            cres = await svc.get_characteristics_async()
        except Exception as e:
            print(f"    取特征失败: {e}")
            continue
        for ch in cres.characteristics:
            print(f"    {shorten(ch.uuid):<10} [{props_str(ch.characteristic_properties)}]")
            if shorten(svc.uuid) == "0xAF00":
                af00 = (svc, ch)

    print("=" * 74)
    if args.listen and af00:
        await listen_notifications(dev, af00[0], args.listen)
    dev.close()
    return 0


async def listen_notifications(dev, service, seconds):
    """订阅 AF00 下所有带 Notify 的特征，打印收到的数据。"""
    from winrt.windows.devices.bluetooth.genericattributeprofile import (
        GattClientCharacteristicConfigurationDescriptorValue,
    )

    cres = await service.get_characteristics_async()
    subs = []
    for ch in cres.characteristics:
        if ch.characteristic_properties & 0x10 or ch.characteristic_properties & 0x20:
            try:
                await ch.write_client_characteristic_configuration_descriptor_async(
                    GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
                )
            except Exception as e:
                print(f"订阅 {shorten(ch.uuid)} 失败: {e}")
                continue

            def make_handler(label):
                def handler(sender, args):
                    try:
                        buf = args.characteristic_value
                        try:
                            raw = bytes(buf)
                        except Exception:
                            raw = bytes(memoryview(buf))
                        hexs = " ".join(f"{b:02X}" for b in raw)
                        print(f"  <<< {label} {len(raw)}B: {hexs}", flush=True)
                    except Exception as e:
                        print(f"  <<< {label} 解析失败: {type(e).__name__}: {e}", flush=True)
                return handler

            ch.add_value_changed(make_handler(shorten(ch.uuid)))
            subs.append(ch)
            print(f"已订阅 {shorten(ch.uuid)}")

    print("-" * 74)
    print(f"监听 {seconds} 秒：现在按语音键 / 翻译键试试。")
    print("-" * 74, flush=True)
    await asyncio.sleep(seconds)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
