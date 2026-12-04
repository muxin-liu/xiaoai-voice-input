"""手势标定采集：引导朝 4 个方向各滑 N 次，记录真实位移向量，统计角度分布。

用法：
    python tools/gesture_calibrate.py [每方向次数，默认 5]

输出：
    - 控制台：每方向的平均向量、角度均值±标准差、长度范围
    - gesture_calib.json：原始向量 + 统计，供分类器适配使用

采集期间所有动作被禁用（不注入任何按键），只记录不执行。
"""

import asyncio
import json
import math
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
REPS = int(sys.argv[1]) if len(sys.argv) > 1 else 5
DIRECTIONS = ([sys.argv[2]] if len(sys.argv) > 2
              else ["right", "left", "up", "down"])   # 屏幕坐标：up = dy<0
CN = {"right": "右", "left": "左", "up": "上", "down": "下"}


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return (b"\xfe\xdc\xba" + w1.to_bytes(2, "big")
            + len(body).to_bytes(2, "big") + body + b"\xef")


async def main():
    # 标定模式：所有动作禁用（none），只记录向量
    cfg = {k: "none" for k in ("tap", "up", "down", "left", "right")}
    cfg["debug_events"] = 60
    cfg["timeout_ms"] = 4000          # 慢速划需要更长窗口
    eng = gesture.GestureEngine(config=cfg)
    eng.start()

    samples = {d: [] for d in DIRECTIONS}
    pending = {"dir": None, "got": None}

    def on_fire(direction, spec):
        # 记录本次手势的净位移向量（fire 后 _dx/_dy 不再变化）
        pending["got"] = (eng._dx, eng._dy)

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
        print("没有 AF00")
        return 1
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if wr is None or nt is None:
        print("AF05/AF06 缺失，请动一下鼠标重试")
        return 1

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            return
        if p[:3] == b"\xfe\xdc\xba" and len(p) >= 11:
            op = int.from_bytes(p[3:5], "big") & 0xFF
            if op == 0x40:
                body = p[7:-1]
                if len(body) >= 3 and body[1] == 0xC9 and body[2] == 1:
                    eng.open_window()

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    w = DataWriter()
    w.write_bytes(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await wr.write_value_with_result_async(w.detach_buffer())

    print("-" * 66)
    if len(DIRECTIONS) == 1 and REPS <= 2:
        print("★ 对照实验：按完翻译键后【立刻快速】向目标方向划一整下")
        print("  （关键：快！不要停顿——模拟此前 20 次标定的划法）")
    else:
        print(f"标定采集开始：每个方向 {REPS} 次，共 {REPS * 4} 次手势。")
        print("每次：按一下翻译键 → 立刻朝目标方向自然地划一下（正常力度/幅度）。")
    print("期间不会注入任何按键，只记录。", flush=True)
    print("-" * 66, flush=True)

    for d in DIRECTIONS:
        for i in range(REPS):
            pending["got"] = None
            print(f"\n>>> 第 {i + 1}/{REPS} 次：请朝【{CN[d]}】划 "
                  f"（按翻译键后向{CN[d]}移动）", flush=True)
            while pending["got"] is None:
                await asyncio.sleep(0.05)
            v = pending["got"]
            samples[d].append(v)
            ang = math.degrees(math.atan2(v[1], v[0]))
            ln = math.hypot(*v)
            print(f"    收到 dx={v[0]:+d} dy={v[1]:+d}  "
                  f"角度={ang:+7.1f}° 长度={ln:.0f}", flush=True)
            await asyncio.sleep(0.4)   # 防抖，等下一次按键

    eng.stop()
    dev.close()

    # ---- 统计 ----
    print("\n" + "=" * 66)
    print("标定结果：")
    stats = {}
    for d in DIRECTIONS:
        vecs = samples[d]
        angs = [math.degrees(math.atan2(v[1], v[0])) for v in vecs]
        lens = [math.hypot(*v) for v in vecs]
        mean_ang = sum(angs) / len(angs)
        var = sum((a - mean_ang) ** 2 for a in angs) / len(angs)
        std = math.sqrt(var)
        mx = sum(v[0] for v in vecs) / len(vecs)
        my = sum(v[1] for v in vecs) / len(vecs)
        stats[d] = {"mean_vec": [round(mx), round(my)],
                    "mean_angle_deg": round(mean_ang, 1),
                    "std_deg": round(std, 1),
                    "len_min": round(min(lens)), "len_max": round(max(lens)),
                    "samples": vecs}
        print(f"  {CN[d]:>2}: 平均向量=({mx:+.0f},{my:+.0f}) "
              f"角度={mean_ang:+7.1f}°±{std:.1f}° "
              f"长度={min(lens):.0f}~{max(lens):.0f}")

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "gesture_calib.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(f"\n已保存 → {os.path.normpath(out)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已中断（已采集部分保留在上方输出）")
