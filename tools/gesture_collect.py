"""四向滑动数据采集：按住翻译键做划动，只记录原始轨迹，不注入任何按键。

用法：
    python tools/gesture_collect.py up,down,left,right,none 4
    （方向列表用逗号分隔；none = 按住不划，作为负样本；第二个参数是每方向次数）

数据追加写入 tools/gesture_data.jsonl，每行一个样本：
    {"dir": "up", "ts": "2026-12-01T12:00:00", "events": [[dt_ms, x, y], ...]}
    dt_ms 相对按键上报时刻（负值 = 按键前），覆盖按键前 500ms ~ 后 2500ms。

要点：
  - 光标不锁定、不注入按键，划动时鼠标正常移动，按你自然的速度划
  - 每个方向建议包含 快速甩动 和 慢速拖动 两种手法
  - none 样本：按住翻译键 ~1 秒不划（用于区分"定位甩动"与"划动"）

实现注意（踩过的坑）：
  - WH_MOUSE_LL 的安装与消息泵必须在同一线程，否则回调一条都进不来
  - 采集窗口期间的按键一律忽略（状态机 wait→capture→wait），防误计
"""

import asyncio
import collections
import ctypes
import datetime
import json
import pathlib
import sys
import threading
import time

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))

import gesture          # 导入即完成 DPI 感知；复用其钩子基建与常量
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
DATA = HERE / "gesture_data.jsonl"
PRE_MS, POST_MS = 500, 2500          # 每个样本截取的时间窗
BUF_KEEP = 5.0                       # 缓冲保留秒数
DEBOUNCE = 0.6

_label = {"none": "按住不划（~1s）"}


class Collector:
    def __init__(self):
        self.buf = collections.deque()      # (t, x, y) 全量轨迹
        self.lock = threading.Lock()
        self._proc = None
        self._hook = None
        self._ready = threading.Event()
        self._failed = False

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        if not self._ready.wait(2.0) or self._failed:
            raise OSError("WH_MOUSE_LL 安装失败")

    def _run(self):
        """安装钩子 + 泵消息：必须在同一线程（LL 钩子回调靠安装线程的消息循环）。"""
        col = self
        CMP = gesture.HOOKPROC

        def proc(nCode, wParam, lParam):
            if nCode >= 0 and wParam == gesture.WM_MOUSEMOVE:
                info = ctypes.cast(lParam, ctypes.POINTER(
                    gesture._MSLLHOOKSTRUCT)).contents
                now = time.perf_counter()
                with col.lock:
                    col.buf.append((now, info.pt.x, info.pt.y))
                    cutoff = now - BUF_KEEP
                    while col.buf and col.buf[0][0] < cutoff:
                        col.buf.popleft()
            return gesture._user32.CallNextHookEx(col._hook or 0, nCode,
                                                  wParam, lParam)

        self._proc = CMP(proc)
        hmod = gesture._kernel32.GetModuleHandleW(None)
        self._hook = gesture._user32.SetWindowsHookExW(
            gesture.WH_MOUSE_LL, self._proc, hmod, 0)
        if not self._hook:
            self._failed = True
            self._ready.set()
            return
        self._ready.set()
        msg = gesture._MSG()
        while True:
            ret = gesture._user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break

    def sample(self, t_press, direction):
        """截取按键前后窗口内的轨迹，落盘一行 JSON（在 executor 线程执行）。"""
        lo = t_press - PRE_MS / 1000.0
        hi = t_press + POST_MS / 1000.0
        time.sleep(hi - t_press)            # 等窗口走完再取数
        with self.lock:
            evs = [[round((t - t_press) * 1000, 1), x, y]
                   for (t, x, y) in self.buf if lo <= t <= hi]
        rec = {"dir": direction,
               "ts": datetime.datetime.now().isoformat(timespec="seconds"),
               "events": evs}
        with DATA.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return len(evs)


async def main():
    dirs = [d.strip().lower() for d in sys.argv[1].split(",") if d.strip()]
    n_per = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    for d in dirs:
        if d not in ("up", "down", "left", "right", "none"):
            print(f"未知方向：{d}", flush=True)
            return 1

    col = Collector()
    col.start()
    print("  [collect] 轨迹钩子已安装（不锁定光标、不注入按键）", flush=True)

    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        print("取不到设备", flush=True)
        return 1
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services
               if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        print("没有 AF00（设备休眠或被占用），动一下鼠标重试", flush=True)
        return 1
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if not wr or not nt:
        print("AF05/AF06 缺失", flush=True)
        return 1

    loop = asyncio.get_running_loop()
    plan = [(d, i + 1) for d in dirs for i in range(n_per)]
    total = len(plan)
    # 状态机：wait=等按键 → capture=采集中（忽略新按键）→ 回到 wait
    state = {"n": 0, "phase": "wait", "last": 0.0,
             "done": asyncio.Event()}

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            return
        if p[:3] == b"\xfe\xdc\xba" and len(p) >= 11:
            op = int.from_bytes(p[3:5], "big") & 0xFF
            if op == 0x40 and len(p) >= 11:
                body = p[7:-1]
                if len(body) >= 3 and body[1] == 0xC9 and body[2] == 1:
                    now = time.perf_counter()
                    if state["phase"] != "wait":
                        return                      # 采集中：忽略
                    if now - state["last"] < DEBOUNCE:
                        return                      # 双上报防抖
                    state["last"] = now
                    idx = state["n"]
                    if idx >= total:
                        return
                    d, _ = plan[idx]
                    state["n"] += 1
                    state["phase"] = "capture"
                    print(f"  ✓ 样本 {idx + 1}/{total} 已记录（{d}）",
                          flush=True)
                    asyncio.run_coroutine_threadsafe(_save(d, now), loop)

    async def _save(d, t_press):
        n = await loop.run_in_executor(None, col.sample, t_press, d)
        print(f"    · 落盘 {n} 条轨迹点", flush=True)
        state["phase"] = "wait"
        if state["n"] >= total:
            state["done"].set()

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    w = DataWriter()
    frame = b"\xfe\xdc\xba" + ((1 << 15) | (1 << 14) | 0x02).to_bytes(2, "big") \
        + (5).to_bytes(2, "big") + b"\x01" + (0xFFFFFFFF).to_bytes(4, "big") + b"\xef"
    w.write_bytes(frame)
    await wr.write_value_with_result_async(w.detach_buffer())

    print("-" * 62)
    print(f"采集计划：{' / '.join(dirs)} × {n_per} = {total} 个样本", flush=True)

    # 主循环：只负责提示，采样计数全部由 on_notify 状态机推进
    while state["n"] < total:
        idx = state["n"]
        d, _ = plan[idx]
        print(f"→ 第 {idx + 1}/{total} 个：按住翻译键，"
              f"【{d}】{_label.get(d, d)}", flush=True)
        await asyncio.sleep(0.5)            # 提示后稍候，防上一轮尾巴重叠
        while state["n"] == idx:
            await asyncio.sleep(0.2)
        while state["phase"] == "capture":  # 等本样本落盘
            await asyncio.sleep(0.2)
        print(flush=True)

    await state["done"].wait()
    print(f"\n采集完成：{DATA}", flush=True)
    try:
        dev.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已退出（已采的数据都在 gesture_data.jsonl）")
