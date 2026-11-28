"""小爱鼠标语音键 -> 触发语音输入（不依赖官方软件、不需要驱动）。

工作原理：
  1. 直连 BLE GATT 的 AF00 服务（Windows 原生栈，无需厂商驱动）
  2. 订阅 AF06，监听 0x40 按键上报
  3. 检测到语音键（0xCB 短按 / 0xCC 按住）按下时，模拟快捷键唤起语音输入
  4. 收到 0x0E（设备 VAD 判定"说完了"）时收尾

用法：
  python tools/mouse_voice.py                  # 默认触发 Win+H 系统语音输入
  python tools/mouse_voice.py --trigger none   # 只打印按键事件，不触发（调试）
  python tools/mouse_voice.py --trigger alt    # 模拟按住右 Alt（配合豆包输入法）
  python tools/mouse_voice.py --trigger winh   # 模拟 Win+H
"""
import argparse
import asyncio
import ctypes
import sys
import time

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C

VK_LWIN = 0x5B
VK_H = 0x48
VK_RMENU = 0xA5

KEYEVENTF_KEYUP = 0x0002

KEY_NAMES = {0xCB: "语音键(短按)", 0xCC: "语音键(按住)", 0xC9: "翻译键",
             0xCF: "中键", 0xCE: "左拨", 0xCD: "右拨"}
VOICE_KEYS = (0xCB, 0xCC)


# ---------------- 键盘模拟 ----------------

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTunion(ctypes.Union):
    # x64 下 INPUT 必须 40 字节；pad=24 会让 SendInput 返回 0
    _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTunion)]


def _key(vk, up=False):
    inp = INPUT()
    inp.type = 1  # INPUT_KEYBOARD
    inp.u.ki.wVk = vk
    inp.u.ki.wScan = 0
    inp.u.ki.dwFlags = KEYEVENTF_KEYUP if up else 0
    inp.u.ki.time = 0
    inp.u.ki.dwExtraInfo = 0
    return inp


def send_keys(*seq):
    """seq 元素为 (vk, is_up)。"""
    arr = (INPUT * len(seq))(*[_key(vk, up) for vk, up in seq])
    ctypes.windll.user32.SendInput(len(seq), arr, ctypes.sizeof(INPUT))


def tap_win_h():
    send_keys((VK_LWIN, False), (VK_H, False), (VK_H, True), (VK_LWIN, True))


# ---------------- MMA ----------------

def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return b"\xfe\xdc\xba" + w1.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body + b"\xef"


def parse(p):
    if len(p) < 9 or p[:3] != b"\xfe\xdc\xba":
        return None
    w1 = int.from_bytes(p[3:5], "big")
    return {"opcode": w1 & 0xFF, "cmd": bool(w1 & 0x8000),
            "body": p[7:-1], "raw": p}


class Bridge:
    def __init__(self, trigger):
        self.trigger = trigger
        self.alt_held = False

    def on_key(self, code, state):
        name = KEY_NAMES.get(code, hex(code))
        if state == 1:
            print(f"  ↓ {name} 按下", flush=True)
            if code in VOICE_KEYS:
                self.start_voice()
        else:
            print(f"  ↑ {name} 松开", flush=True)

    def start_voice(self):
        if self.trigger == "none":
            print("    (调试模式，不触发)", flush=True)
            return
        if self.trigger == "winh":
            tap_win_h()
            print("    -> 已发送 Win+H", flush=True)
        elif self.trigger == "alt":
            if not self.alt_held:
                send_keys((VK_RMENU, False))
                self.alt_held = True
                print("    -> 已按住右 Alt", flush=True)

    def stop_voice(self):
        if self.trigger == "alt" and self.alt_held:
            send_keys((VK_RMENU, True))
            self.alt_held = False
            print("    -> 已松开右 Alt", flush=True)


async def session(bridge):
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        raise RuntimeError("取不到设备对象")
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        raise RuntimeError("未找到 AF00 服务")
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if not (wr and nt):
        raise RuntimeError("AF05/AF06 缺失")

    loop = asyncio.get_running_loop()

    async def send(frame):
        w = DataWriter()
        w.write_bytes(frame)
        return await wr.write_value_with_result_async(w.detach_buffer())

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            return  # 音频流（密文，忽略）
        info = parse(p)
        if not info:
            return
        op = info["opcode"]
        body = info["body"]
        if op == 0x40 and len(body) >= 3:
            bridge.on_key(body[1], body[2])
        elif op == 0x0E:
            print(f"  ● 设备上报: 说完了（0x0E {body.hex(' ')}）", flush=True)
            bridge.stop_voice()
            asyncio.run_coroutine_threadsafe(send(build(0xD1)), loop)

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    # 自检
    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.0)
    print(f"✓ 已连接 {dev.name}，监听中…（Ctrl+C 退出）", flush=True)
    print("-" * 64, flush=True)

    try:
        while True:
            await asyncio.sleep(1)
    finally:
        dev.close()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", choices=["winh", "alt", "none"], default="winh")
    args = ap.parse_args()

    mode_desc = {"winh": "模拟 Win+H（Windows 系统语音输入）",
                 "alt": "模拟按住右 Alt（豆包输入法）",
                 "none": "仅打印事件，不触发"}[args.trigger]
    print(f"触发方式: {mode_desc}")
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    bridge = Bridge(args.trigger)
    while True:
        try:
            await session(bridge)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"✗ {type(e).__name__}: {e}", flush=True)
            print("  3 秒后重连…", flush=True)
            await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已退出")
