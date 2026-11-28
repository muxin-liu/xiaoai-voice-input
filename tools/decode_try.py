"""尝试把采集到的包解码成 PCM，找出正确的数据切分方式。

思路：包结构与 Opus TOC 的推断存在矛盾（0x18 若为 TOC 对应 60ms 帧，
但实测 50 包/秒 = 20ms），因此穷举几种切分，用「能否解码 + 音频能量」
来反推真实结构。
"""
import json
import pathlib
import sys
import wave

import av
import numpy as np

CAP = sorted((pathlib.Path(__file__).parent / "capture").glob("cap_*.json"))[-1]


def extract(pkt: bytes, mode: str) -> bytes | None:
    """按不同假设取出一帧 Opus 数据。"""
    body = pkt[9:-1]          # 含首字节 0x18，40 字节
    if mode == "all40":
        return body
    if mode == "skip1":
        return body[1:]       # 39 字节
    if mode == "len24":
        return body[1:25]     # 按 0x18=24 取 24 字节
    if mode == "tail24":
        return body[-24:]
    if mode == "first24":
        return body[:24]
    return None


def decode_mode(packets, mode):
    frames = []
    ctx = av.CodecContext.create("opus", "r")
    ctx.sample_rate = 16000
    fails = 0
    for p in packets:
        data = extract(p, mode)
        if not data:
            continue
        try:
            for f in ctx.decode(av.Packet(data)):
                arr = f.to_ndarray()
                frames.append(arr.reshape(-1))
        except Exception:
            fails += 1
    if not frames:
        return None, fails
    pcm = np.concatenate(frames)
    return pcm, fails


def main():
    print(f"载入 {CAP.name}")
    raw = json.loads(CAP.read_text("utf-8"))["packets"]
    pkts = [bytes.fromhex(h) for h in raw]
    audio = [p for p in pkts if len(p) > 12 and p[8] == 0xD0]
    print(f"音频包 {len(audio)} 条，单包 {len(audio[0])} 字节")
    print("首包字节: " + " ".join(f"{b:02X}" for b in audio[0]))
    print("=" * 66)

    best = None
    for mode in ("all40", "skip1", "len24", "tail24", "first24"):
        try:
            pcm, fails = decode_mode(audio, mode)
        except Exception as e:
            print(f"{mode:<8} 解码器异常: {type(e).__name__}: {e}")
            continue
        if pcm is None:
            print(f"{mode:<8} 无输出（失败 {fails} 包）")
            continue
        rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
        peak = int(np.max(np.abs(pcm)))
        dur = len(pcm) / 16000
        print(f"{mode:<8} 样本={len(pcm):>7} ({dur:5.2f}s)  RMS={rms:8.1f}  峰值={peak:6d}  失败={fails}")
        if best is None or len(pcm) > len(best[1]):
            best = (mode, pcm)

    if best is None:
        print("全部切分都解不出来。")
        return 1

    mode, pcm = best
    out = pathlib.Path(__file__).parent / f"decoded_{mode}.wav"
    pcm16 = np.clip(pcm, -32768, 32767).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm16.tobytes())
    print("=" * 66)
    print(f"最佳切分: {mode} -> {out.name}  ({len(pcm)/16000:.2f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
