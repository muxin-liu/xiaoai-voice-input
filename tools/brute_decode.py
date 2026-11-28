"""穷举解码参数，找出能解出非静音的组合。

背景：
  - 每包 50B，数据区 40B，p[9] 恒为 0x18
  - 数据首字节集中在 0x18/0x3b/0x40，非均匀分布 -> 未加密
  - Speex(WB/16k) 解码时长对得上但波形全 0 -> 参数不符

穷举维度：编码器 × 采样率/mode × 数据切分起点 × 长度
判据：解出样本数接近期望（20ms/包）且峰值显著非零
"""
import json
import pathlib
import struct

import av
import numpy as np

CAPS = sorted((pathlib.Path(__file__).parent / "capture").glob("cap_*.json"))


def speex_header(rate, mode, frame_size):
    return (b"Speex   " + b"1.2.0".ljust(20, b"\x00")
            + struct.pack("<13i", 1, 80, rate, mode, 4, 1, -1,
                          frame_size, 0, 1, 0, 0, 0))


def opus_head(rate, channels=1, pre_skip=312):
    return (b"OpusHead" + bytes([1, channels]) + struct.pack("<H", pre_skip)
            + struct.pack("<I", rate) + struct.pack("<h", 0) + bytes([0]))


def cuts(p):
    """返回 (名称, 数据) 候选切分。"""
    body = p[9:-1]  # 40B
    return [
        ("b0-40", body),
        ("b1-40", body[1:]),
        ("b0-24", body[:24]),
        ("b1-25", body[1:25]),
        ("b0-39", body[:39]),
        ("b1-39", body[1:39]),
        ("tail24", body[-24:]),
    ]


def decode(codec, extradata, rate, packets, cut_name):
    try:
        ctx = av.CodecContext.create(codec, "r")
    except Exception:
        return None
    try:
        if extradata:
            ctx.extradata = extradata
        ctx.sample_rate = rate
    except Exception:
        pass
    frames = 0
    pcm = []
    for p in packets:
        data = dict(cuts(p))[cut_name]
        if not data:
            continue
        try:
            for f in ctx.decode(av.Packet(data)):
                arr = f.to_ndarray().reshape(-1)
                pcm.append(arr)
                frames += 1
        except Exception:
            pass
    if not pcm:
        return None
    return np.concatenate(pcm)


def main():
    cap = CAPS[-1]
    pkts = [bytes.fromhex(h) for h in json.loads(cap.read_text("utf-8"))["packets"]]
    audio = [p for p in pkts if len(p) > 12 and p[8] == 0xD0]
    expect = len(audio) * 0.02
    print(f"{cap.name}  {len(audio)} 包  期望时长 {expect:.2f}s")
    print("=" * 92)
    print(f"{'codec':<6}{'rate':<7}{'mode':<5}{'cut':<8}{'dur':>8}{'rms':>10}{'peak':>7}{'frames':>8}")
    print("-" * 92)

    hits = []
    for rate, mode, fs in ((8000, 0, 160), (16000, 1, 320), (32000, 2, 640)):
        extra = speex_header(rate, mode, fs)
        for cut in ("b0-40", "b1-40", "b0-24", "b1-25", "b1-39", "tail24", "b0-39"):
            pcm = decode("speex", extra, rate, audio, cut)
            if pcm is None:
                continue
            rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
            peak = int(np.max(np.abs(pcm))) if len(pcm) else 0
            dur = len(pcm) / rate
            mark = ""
            if peak > 200 and 0.5 * expect < dur < 2 * expect:
                mark = "  <=="
                hits.append((rms, "speex", rate, mode, cut))
            print(f"{'speex':<6}{rate:<7}{mode:<5}{cut:<8}{dur:8.2f}{rms:10.1f}{peak:7d}"
                  f"{0:8d}{mark}")

    for rate in (8000, 16000, 24000, 48000):
        extra = opus_head(rate)
        for cut in ("b0-40", "b1-40", "b0-24", "b1-25", "b1-39", "tail24"):
            pcm = decode("opus", extra, rate, audio, cut)
            if pcm is None:
                continue
            rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
            peak = int(np.max(np.abs(pcm))) if len(pcm) else 0
            dur = len(pcm) / rate
            mark = ""
            if peak > 200 and 0.5 * expect < dur < 2 * expect:
                mark = "  <== 命中"
                hits.append((rms, "opus", rate, 0, cut))
            print(f"{'opus':<6}{rate:<7}{'-':<5}{cut:<8}{dur:8.2f}{rms:10.1f}{peak:7d}"
                  f"{0:8d}{mark}")

    print("=" * 92)
    if hits:
        hits.sort(reverse=True)
        print(f"命中 {len(hits)} 组，最优: {hits[0]}")
    else:
        print("无命中：没有任何组合能解出非静音波形。")
        print("下一步应转向获取厂商解码参数（hook 官方软件 / 分析 asc_lib.dll）。")


if __name__ == "__main__":
    main()
