"""枚举小爱鼠标的 GATT 服务与特征，验证 AF00 是否可直接访问。

不需要官方软件运行。用于确认：
  1. 设备是否允许第三方进程建立 GATT 会话
  2. AF00 下有哪些 characteristic、各自的读写/通知属性
"""
import asyncio
import sys

from bleak import BleakClient, BleakScanner

MAC = "FC:14:99:E5:40:3C"


def shorten(uuid: str) -> str:
    u = uuid.lower()
    if u.startswith("0000") and u.endswith("-0000-1000-8000-00805f9b34fb"):
        return "0x" + u[4:8].upper()
    if u.startswith("0000") and u.endswith("-0000-1000-8000-00805f9b34fb"):
        return "0x" + u[4:8].upper()
    return uuid


async def main():
    # BLE HID 设备被 Windows 连上后通常停止广播，扫描不到；
    # 但已配对设备仍可按地址直连（复用现有链路）。
    target = MAC
    print(f"扫描 {MAC} …", flush=True)
    try:
        dev = await BleakScanner.find_device_by_address(MAC, timeout=8.0)
        if dev is not None:
            print(f"广播可见: {dev.name}  rssi={dev.rssi}", flush=True)
            target = dev
        else:
            print("未在广播中发现（已连接设备不广播属正常），改为按地址直连。", flush=True)
    except Exception as e:
        print(f"扫描异常（继续直连）: {e}", flush=True)

    try:
        async with BleakClient(target, timeout=25.0) as client:
            print(f"已连接: {client.is_connected}", flush=True)
            print("=" * 74)
            for service in client.services:
                print(f"[Service] {shorten(service.uuid)}  {service.description}")
                for ch in service.characteristics:
                    props = ",".join(ch.properties)
                    print(f"    └─ {shorten(ch.uuid):<10} [{props}]  {ch.description}")
            print("=" * 74)
            print("GATT 会话建立成功：第三方进程可以直接访问这些服务。")
    except Exception as e:
        print(f"连接/枚举失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
