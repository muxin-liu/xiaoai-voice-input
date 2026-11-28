"""GATT 诊断：打印每个服务的特征读取状态，定位 AF00 读不到特征的原因。"""
import asyncio
import sys

from winrt.windows.devices.bluetooth import BluetoothLEDevice

ADDR = 0xFC1499E5403C
STATUS = {0: "Success", 1: "Unreachable", 2: "ProtocolError", 3: "AccessDenied"}


def short(u):
    s = str(u).lower()
    if s.endswith("-0000-1000-8000-00805f9b34fb") and s.startswith("0000"):
        return "0x" + s[4:8].upper()
    return s


async def main():
    print("请先动一下鼠标唤醒设备，然后 3 秒内观察…", flush=True)
    await asyncio.sleep(2)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备对象（未配对？）")
        return 1
    print(f"设备={dev.name!r}  connection_status={dev.connection_status} "
          f"(1=Connected 0=Disconnected)")
    try:
        print(f"访问权限={dev.device_access_information.current_status}")
    except Exception as e:
        print(f"访问权限读取失败: {e}")

    res = await dev.get_gatt_services_async()
    print(f"get_gatt_services status={res.status} ({STATUS.get(res.status, '?')})")
    print(f"服务数量: {len(list(res.services))}")
    print("=" * 66)

    for svc in res.services:
        line = f"[{short(svc.uuid)}]"
        try:
            cres = await svc.get_characteristics_async()
            st = STATUS.get(cres.status, cres.status)
            chars = list(cres.characteristics)
            line += f" status={cres.status}({st}) chars={len(chars)}"
            if chars:
                line += " -> " + ", ".join(short(c.uuid) for c in chars)
        except Exception as e:
            line += f" 读取异常: {type(e).__name__}: {e}"
        print(line)

    print("=" * 66)
    print("若 AF00 的 status=3(AccessDenied)，说明连接未就绪或被占用：")
    print("  - 确认官方软件已完全退出（任务管理器里没有 Mi Smart Mouse.exe）")
    print("  - 动一下鼠标保持唤醒后立刻重试")
    dev.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
