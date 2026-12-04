"""burst 分析：把每个样本拆成连续运动段（静止 ≤250ms 为界），看每段的方向/位移/时刻。

验证核心假设：划动可能在按键上报(t=0)之前完成（BLE 延迟竞态），
需要按"运动段"而非"按键前后窗口"来识别手势。
"""
import json
import pathlib

DATA = pathlib.Path(__file__).parent / "gesture_data.jsonl"
QUIET_MS = 250
WIN_LO, WIN_HI = -600, 1600        # 分析窗口
MIN_BURST_PX = 20                  # 小于该位移的段忽略（抖动）


def bursts(ev):
    """按静止空档切段，返回 [(t0, t1, dx, dy), ...]（窗口内）。"""
    pts = [e for e in ev if WIN_LO <= e[0] <= WIN_HI]
    if not pts:
        return []
    out, start, prev = [], pts[0], pts[0]
    for p in pts[1:]:
        if p[0] - prev[0] > QUIET_MS:
            out.append((start, prev))
            start = p
        prev = p
    out.append((start, prev))
    segs = []
    for a, b in out:
        dx, dy = b[1] - a[1], b[2] - a[2]
        if max(abs(dx), abs(dy)) < MIN_BURST_PX:
            continue
        segs.append((round(a[0]), round(b[0]), dx, dy))
    return segs


def axis(dx, dy):
    if abs(dx) >= abs(dy):
        return ("右" if dx > 0 else "左", max(abs(dx), abs(dy)))
    return ("下" if dy > 0 else "上", max(abs(dx), abs(dy)))


rows = [json.loads(l) for l in DATA.read_text(encoding="utf-8").splitlines()]
print(f"{'#':>3} {'dir':<6} | 运动段 (t0→t1 ms, dx,dy, 方向, 位移)")
print("-" * 88)
for i, r in enumerate(rows, 1):
    ev = r["events"]
    if not ev:
        print(f"{i:>3} {r['dir']:<6} | （无轨迹）")
        continue
    segs = bursts(ev)
    parts = []
    for t0, t1, dx, dy in segs:
        d, m = axis(dx, dy)
        # t0 < 0 = 划动在按键上报前就开始/完成
        parts.append(f"[{t0}→{t1} {dx:+d},{dy:+d} {d}{m}px]")
    print(f"{i:>3} {r['dir']:<6} | " + ("  ".join(parts) if parts else "（无运动段）"))

print("\n=== 关键：第一个运动段相对按键上报(t=0)的时刻 ===")
for i, r in enumerate(rows, 1):
    ev = r["events"]
    if not ev:
        continue
    segs = bursts(ev)
    if not segs:
        print(f"{i:>3} {r['dir']:<6} 无运动")
        continue
    t0 = segs[0][0]
    pos = "按键前" if t0 < -100 else ("按键后" if t0 > 100 else "同时")
    print(f"{i:>3} {r['dir']:<6} 首段起于 {t0:+5d}ms（{pos}）")
