"""四向手势独立测试：连 BLE，按住翻译键（0xC9）滑动，观察方向识别与注入。

用法：
    python tools/test_gesture.py
先动一下鼠标唤醒设备。Ctrl+C 结束。

预期日志：
    按下翻译键 → [gesture] 手势窗打开
    向某方向滑 ≥40px → [gesture] 方向=... → 注入 key:... ✓
    1.5s 内没滑 → 点按动作（默认 Enter）
期间光标应被锁定（移动不生效）。
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

import gesture

ADDR = 0xFC1499E5403C


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return (b"\xfe\xdc\xba" + w1.to_bytes(2, "big")
            + len(body).to_bytes(2, "big") + body + b"\xef")


async def main():
    # debug_events=25：手势窗内前 25 条鼠标事件逐条记录（时间戳/坐标/增量/累积）
    # 动作表按用户当前定义：左=复制 右=粘贴 上=撤销 下=空格 点按=回车
    eng = gesture.GestureEngine(config={
        "debug_events": 25,
        "left": "key:Ctrl+C",
        "right": "key:Ctrl+V",
        "up": "key:Ctrl+Z",
        "down": "key:Space",
        "tap": "key:Enter",
    }, log=lambda s: print(s, flush=True))   # 立即刷出，避免缓冲吞掉超时行
    eng.start()

    def on_fire(direction, spec):
        # 屏幕右下角闪 700ms：证明引擎已触发（与应用是否响应解耦）
        import threading
        import tkinter as tk

        def _toast():
            try:
                r = tk.Tk()
                r.overrideredirect(True)
                r.attributes("-topmost", True)
                sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
                r.geometry(f"+{sw - 300}+{sh - 130}")
                lbl = {"tap": "点按"}.get(direction, direction)
                tk.Label(r, text=f"▶ {lbl} → {spec}",
                         font=("Microsoft YaHei", 13, "bold"),
                         bg="#1B2129", fg="#FF7A1A",
                         padx=14, pady=8).pack()
                r.after(700, r.destroy)
                r.mainloop()
            except Exception:
                pass

        threading.Thread(target=_toast, daemon=True).start()

    eng.on_fire = on_fire

    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备")
        return 1
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        print("没有 AF00（可能被官方软件占用，或设备未唤醒）")
        return 1
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if wr is None or nt is None:
        print("AF05/AF06 缺失，设备可能在休眠，请动一下鼠标重试")
        return 1

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            return                      # 音频帧忽略
        if p[:3] == b"\xfe\xdc\xba" and len(p) >= 11:
            op = int.from_bytes(p[3:5], "big") & 0xFF
            if op == 0x40:
                body = p[7:-1]
                if len(body) >= 3:
                    kid, st = body[1], body[2]
                    tag = {0xC9: "翻译键", 0xCA: "翻译键(按住)",
                           0xCB: "语音键", 0xCC: "语音键(按住)"}.get(kid, f"0x{kid:02X}")
                    print(f"  [KEY] {tag} st={st}", flush=True)
                    if kid == 0xC9 and st == 1:
                        eng.open_window()

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    w = DataWriter()
    w.write_bytes(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await wr.write_value_with_result_async(w.detach_buffer())

    print("-" * 66)
    print("手势测试就绪。请按下面步骤严格验证（区分：引擎触发 vs 应用响应）：")
    print("  0) 打开记事本，打一串字（如：hello world），光标停在字后面")
    print("  1) 向上划   → 闪 [up → Ctrl+Z]，记事本应撤销（字变少）")
    print("  2) 向下划   → 闪 [down → Space]，记事本应插入一个空格")
    print("  3) 向左划   → 闪 [left → Ctrl+C]（复制当前选区/行）")
    print("  4) 向右划   → 闪 [right → Ctrl+V]，记事本应粘贴")
    print("  5) 按住翻译键不划 1.5s → 闪 [tap → Enter]，记事本应换行")
    print("  ★ 三个观察点：屏幕角标闪没闪 / 日志注入行 / 记事本有没有反应")
    print("Ctrl+C 结束。", flush=True)
    print("-" * 66, flush=True)

    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        eng.stop()
        dev.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已退出")
