"""分析 gesture_data.jsonl：提取每样本特征，验证"快甩 vs 慢拖 vs 不划"的可分性。

特征（窗口 = 按键前 500ms ~ 后 2500ms，t=0 为按键上报时刻）：
  pre   = 按键前 500ms 的位移向量（定位甩动在这）
  post  = 按键后 1500ms 的位移向量（真划动在这）
  post_max = 按键后任意时刻的峰值位移（取窗口内与起点的最大偏离）
  speed = post 位移 / 所用时间
"""
import json
import pathlib

DATA = pathlib.Path(__file__).parent / "gesture_data.jsonl"
PRE_CUT = -500      # t < 0 为按键前
POST_END = 1500     # 按键后 1.5s 内算划动


def vec(evts, lo, hi):
    """窗口 [lo,hi] 内首尾位移。"""
    pts = [e for e in evts if lo <= e[0] <= hi]
    if len(pts) < 2:
        return (0, 0), 0
    return (pts[-1][1] - pts[0][1], pts[-2 + 1][2] - pts[0][2]), len(pts)


def peak(evts, lo, hi, ref):
    """窗口内相对 ref 的最大轴向偏离。"""
    pts = [e for e in evts if lo <= e[0] <= hi]
    if not pts:
        return 0, 0
    dxs = [e[1] - ref[1] for e in pts]
    dys = [e[2] - ref[2] for e in pts]
    return max(dxs, key=abs), max(dys, key=abs)


rows = [json.loads(l) for l in DATA.read_text(encoding="utf-8").splitlines()]

print(f"{'#':>3} {'dir':<6} {'pts':>4} | {'pre(-500~0)':>14} | "
      f"{'post(0~1500)':>14} | {'peak dx,dy':>14} | 判定")
print("-" * 92)
for i, r in enumerate(rows, 1):
    ev = r["events"]
    d = r["dir"]
    if not ev:
        print(f"{i:>3} {d:<6} {0:>4} | （无轨迹）")
        continue
    # t=0 附近的参考点
    ref = min(ev, key=lambda e: abs(e[0]))
    pre, _ = vec(ev, PRE_CUT, 0)
    post, np_ = vec(ev, 0, POST_END)
    pkx, pky = peak(ev, 0, POST_END, ref)
    # 判定：post 主轴位移
    axis = "X" if abs(pkx) >= abs(pky) else "Y"
    mag = max(abs(pkx), abs(pky))
    print(f"{i:>3} {d:<6} {len(ev):>4} | {pre[0]:+5d},{pre[1]:+5d} | "
          f"{post[0]:+5d},{post[1]:+5d} | {pkx:+5d},{pky:+5d} | "
          f"{axis}{'+' if (pkx > 0 if axis == 'X' else pky > 0) else '-'} {mag}px")

# 分组统计：按键后峰值位移的分布
print("\n=== 按键后峰值位移（主轴）分组 ===")
from collections import defaultdict
g = defaultdict(list)
for r in rows:
    if not r["events"]:
        continue
    ev = r["events"]
    ref = min(ev, key=lambda e: abs(e[0]))
    pkx, pky = peak(ev, 0, POST_END, ref)
    g[r["dir"]].append(max(abs(pkx), abs(pky)))
for d in ("up", "down", "left", "right", "none"):
    if d in g:
        v = sorted(g[d])
        print(f"  {d:<6} n={len(v)}  {v}")
