"""用采集的真实轨迹回放，对比候选手势判定算法。

候选：
  A 旧版：开窗立即用种子判向（种子≥阈值立刻触发）
  B 现版：开窗带种子，首事件晚于 180ms 则种子作废
  C 新案：种子不作废也不立即触发，按"种子+窗内累积"净位移判向
  D 新案：同 C，但种子段必须"新鲜"（运动结束于上报前 150ms 内）才参与

指标：方向样本 → 触发对/错/未触发；none 样本 → 方向误触发数。
"""
import json
import pathlib

DATA = pathlib.Path(__file__).parent / "gesture_data.jsonl"
THR = 40
SEED_LOOKBACK_MS = 400
SEED_QUIET_MS = 250
SEED_RECENCY_MS = 200
SEED_CAP = 300
SEED_CONFIRM_B_MS = 180      # B 案
SEED_FRESH_MS = 150          # D 案

rows = [json.loads(l) for l in DATA.read_text(encoding="utf-8").splitlines()]


def lookback_seed(ev):
    """复刻 gesture._lookback_vector。返回 ((vx,vy), 段结束时刻ms)。"""
    pts = [e for e in ev if -SEED_LOOKBACK_MS <= e[0] <= 0]
    if not pts:
        return (0, 0), None
    if -pts[-1][0] > SEED_RECENCY_MS:
        return (0, 0), None
    base = (pts[-1][1], pts[-1][2])
    for i in range(len(pts) - 1, 0, -1):
        if pts[i][0] - pts[i - 1][0] > SEED_QUIET_MS:
            base = (pts[i][1], pts[i][2])
            break
        base = (pts[i - 1][1], pts[i - 1][2])
    vx = max(-SEED_CAP, min(SEED_CAP, pts[-1][1] - base[0]))
    vy = max(-SEED_CAP, min(SEED_CAP, pts[-1][2] - base[1]))
    return (vx, vy), pts[-1][0]     # 段结束 = 最新轨迹点时刻


def dir_of(dx, dy):
    if abs(dx) >= abs(dy):
        if abs(dx) >= THR:
            return "right" if dx > 0 else "left"
    elif abs(dy) >= THR:
        return "down" if dy > 0 else "up"
    return None


def simulate(ev, variant):
    """回放事件流 → (方向 or None, 是否tap)。"""
    seed, seg_end = lookback_seed(ev)
    sx, sy = seed
    pre = [e for e in ev if e[0] <= 0]
    evs = [e for e in ev if e[0] > 0]

    if variant == "A":
        d = dir_of(sx, sy)
        if d:
            return d, False
        dx, dy = sx, sy
    elif variant == "B":
        dx, dy = sx, sy
        if evs and evs[0][0] > SEED_CONFIRM_B_MS:
            dx, dy = 0, 0              # 种子作废
    elif variant == "C":
        dx, dy = sx, sy
    elif variant == "E":
        # 新案：350ms 静默锁定 —— 无窗内事件时，种子≥阈值 → 触发种子方向；
        # 否则进入 tap-pending（放行光标、忽略后续移动、超时出 tap）
        dx, dy = sx, sy
        if not evs or evs[0][0] > 350:
            if max(abs(sx), abs(sy)) >= THR:
                return dir_of(sx, sy), False
            return None, True
    else:                               # D
        fresh = seg_end is not None and seg_end >= -SEED_FRESH_MS
        dx, dy = (sx, sy) if fresh else (0, 0)

    if not evs:
        return None, max(abs(dx), abs(dy)) < 10

    if pre:
        px, py = pre[-1][1], pre[-1][2]
    else:
        px, py = evs[0][1], evs[0][2]
    for t, x, y in evs:
        dx += x - px
        dy += y - py
        px, py = x, y
        d = dir_of(dx, dy)
        if d:
            return d, False
    return None, max(abs(dx), abs(dy)) < 10


print(f"{'#':>3} {'label':<6} | {'A 旧':<10} {'B 现':<10} {'C 新':<10} "
      f"{'D 新鲜':<10} {'E 锁定':<10}")
print("-" * 72)
stat = {v: {"hit": 0, "miss": 0, "wrong": 0, "none_ok": 0, "none_bad": 0}
        for v in "ABCED"}
for i, r in enumerate(rows, 1):
    ev, label = r["events"], r["dir"]
    if not ev:
        continue
    cells = []
    for v in "ABCED":
        d, tap = simulate(ev, v)
        if label == "none":
            if d is None:
                stat[v]["none_ok"] += 1
                cells.append("—")
            else:
                stat[v]["none_bad"] += 1
                cells.append(f"✗{d[:2]}")
        else:
            if d is None:
                stat[v]["miss"] += 1
                cells.append("未触发")
            elif d == label:
                stat[v]["hit"] += 1
                cells.append(f"✓{d[:2]}")
            else:
                stat[v]["wrong"] += 1
                cells.append(f"✗{d[:2]}")
    print(f"{i:>3} {label:<6} | " + " ".join(f"{c:<10}" for c in cells))

print("\n=== 汇总 ===")
for v in "ABCED":
    s = stat[v]
    print(f"  {v}: 触发正确 {s['hit']:>2}  错方向 {s['wrong']:>2}  "
          f"未触发 {s['miss']:>2}  | none 未误触 {s['none_ok']}  误触 {s['none_bad']}")
