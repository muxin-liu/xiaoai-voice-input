"""尝试用 GattDeviceService.FromIdAsync 直接打开 AF00（绕过 get_gatt_services_async 的锁）。"""
import asyncio
from winrt.windows.devices.bluetooth.genericattributeprofile import GattDeviceService
from winrt.windows.devices.enumeration import DeviceInformation

AF00_GUID = "0000af00-0000-1000-8000-00805f9b34fb"
AF06 = "0000af06-0000-1000-8000-00805f9b34fb"


async def main():
    # 方法 A：直接枚举 GattDeviceService 实例
    aqs = f"System.Devices.Aep.ServiceInterface:=\"{AF00_GUID}\""
    try:
        dev = await DeviceInformation.find_all_async(aqs)
        print(f"方法A 枚举到 {len(list(dev))} 个 AF00 服务实例")
        for d in list(dev)[:3]:
            print(f"  id={d.id[:60]}... name={d.name}")
            try:
                svc = await GattDeviceService.from_id_async(d.id)
                if svc:
                    chs = list((await svc.get_characteristics_async()).characteristics)
                    print(f"  ✅ 打开成功! 特征数={len(chs)}: "
                          f"{[str(c.uuid)[4:8] for c in chs]}")
                    svc.close()
                    return
                else:
                    print("  from_id_async 返回 None")
            except Exception as e:
                print(f"  打开失败: {type(e).__name__}: {e}")
    except Exception as e:
        print(f"方法A 异常: {type(e).__name__}: {e}")

    # 方法 B：通过设备 ID 拼服务路径
    print("\n方法B：BluetoothLEDevice 路径再试一次")
    from winrt.windows.devices.bluetooth import BluetoothLEDevice
    d = await BluetoothLEDevice.from_bluetooth_address_async(0xFC1499E5403C)
    if d:
        try:
            r = await d.get_gatt_services_async()
            for s in r.services:
                if "af00" in str(s.uuid):
                    print(f"  AF00 status={s.get_characteristics_async()}")
        except Exception as e:
            print(f"  {e}")
        d.close()


asyncio.run(main())
