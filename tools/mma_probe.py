"""向 AF05 写入 MMA 命令，观察 AF06 的响应。

MMA 帧格式（文档 4 节）：
  word1(2B, 大端): bit15=1 命令 / bit14=1 需回应 / bit13-11 保留 /
                   bit8-10 app 类型(000=小爱) / bit0-7 OpCode
  len(2B, 大端):   后续数据长度（不含自身）
  Byte4:           OpCode SN
  Byte5+:          参数

流式封装（文档 5 节，可选）：0xFEDCBA + 包 + 0xEF

用法：python tools/mma_probe.py [--opcode 0x02] [--raw]
"""
import argparse
import asyncio
import sys

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
PREAMBLE = bytes([0xFE, 0xDC, 0xBA])
ENDCODE = bytes([0xEF])


def build_mma(opcode: int, params: bytes, sn: int = 1,
              want_resp: bool = True, app: int = 0, wrap: bool = True) -> bytes:
    word1 = (1 << 15) | ((1 if want_resp else 0) << 14) | ((app & 0x7) << 8) | (opcode & 0xFF)
    body = sn.to_bytes(1, "big") + params
    pkt = word1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body
    return (PREAMBLE + pkt + ENDCODE) if wrap else pkt


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--opcode", type=lambda s: int(s, 0), default=0x02)
    ap.add_argument("--mask", type=lambda s: int(s, 0), default=0xFFFFFFFF)
    ap.add_argument("--param", type=str, default=None, help="参数字节，如 01 或 '01 00'")
    ap.add_argument("--no-wrap", action="store_true", help="不加前导码/结束码")
    ap.add_argument("--wait", type=float, default=5.0)
    ap.add_argument("--max-print", type=int, default=25, help="最多打印多少条通知")
    args = ap.parse_args()

    print("请先动一下鼠标保持唤醒…", flush=True)
    await asyncio.sleep(2)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备对象")
        return 1
    print(f"设备={dev.name!r} 连接={dev.connection_status}")

    result = await dev.get_gatt_services_async()
    af00 = None
    for svc in result.services:
        if str(svc.uuid).lower().startswith("0000af00"):
            af00 = svc
            break
    if af00 is None:
        print("没找到 AF00 服务")
        return 1

    cres = await af00.get_characteristics_async()
    ch_map = {}
    for ch in cres.characteristics:
        ch_map[str(ch.uuid).lower()[4:8]] = ch
    write_ch, notify_ch = ch_map.get("af05"), ch_map.get("af06")
    if not write_ch:
        print("没找到 AF05")
        return 1

    received = []
    total_bytes = 0

    def on_notify(sender, ev):
        nonlocal total_bytes
        try:
            raw = bytes(ev.characteristic_value)
        except Exception:
            raw = bytes(memoryview(ev.characteristic_value))
        received.append(raw)
        total_bytes += len(raw)
        n = len(received)
        if n <= args.max_print:
            print(f"  <<< {len(raw)}B: " + " ".join(f"{b:02X}" for b in raw), flush=True)
        elif n == args.max_print + 1:
            print("  ... 后续只统计，不再逐条打印", flush=True)

    if notify_ch:
        await notify_ch.write_client_characteristic_configuration_descriptor_async(
            GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
        notify_ch.add_value_changed(on_notify)
        print("已订阅 AF06")

    if args.param:
        hexs = args.param.replace("0x", "").replace(",", " ").replace(" ", "")
        params = bytes.fromhex(hexs)
    else:
        params = args.mask.to_bytes(4, "big")

    frame = build_mma(args.opcode, params,
                      wrap=not args.no_wrap)
    print(f"发送 OpCode=0x{args.opcode:02X}  {len(frame)}B: "
          + " ".join(f"{b:02X}" for b in frame), flush=True)

    writer = DataWriter()
    writer.write_bytes(frame)
    buf = writer.detach_buffer()
    try:
        status = await write_ch.write_value_with_result_async(buf)
        print(f"写入结果: {status.status}")
    except Exception as e:
        print(f"写入异常: {type(e).__name__}: {e}", file=sys.stderr)

    print(f"等待响应 {args.wait:.0f} 秒…", flush=True)
    await asyncio.sleep(args.wait)

    print("-" * 60)
    if received:
        print(f"收到 {len(received)} 条响应：设备会应答，MMA 通道可用。")
    else:
        print("无任何响应：设备要求先完成认证，或命令格式不符。")
    dev.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
