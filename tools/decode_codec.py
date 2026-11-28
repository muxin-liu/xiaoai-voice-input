"""判定真实编码格式：Opus / Speex 各自带正确 extradata 去解码。

关键点：裸流解码如果没有 extradata，ffmpeg 会产出静音或垃圾数据，
表现为 RMS≈0——必须先构造 OpusHead / SpeexHeader。
"""
import json
import pathlib
import struct
import sys
import wave

import av
import numpy as np

CAP = sorted((pathlib.Path(__file__).parent / "capture").glob("cap_*.json"))[-1]
RATE = 16000


def opus_head(channels=1, pre_skip=312, rate=RATE):
    return (b"OpusHead" + bytes([1, channels])
            + struct.pack("<H", pre_skip)
            + struct.pack("<I", rate)
            + struct.pack("<h", 0) + bytes([0]))


def speex_header(rate=RATE, mode=1, frame_size=320):
    """Speex 80 字节头，全小端。mode: 0=nb 1=wb 2=uwb"""
    s = b"Speex   " + b"1.2.0".ljust(20, b"\x00")
    s += struct.pack("<13i", 1, 80, rate, mode, 4, 1, -1,
                     frame_size, 0, 1, 0, 0, 0)
    return s


def extract(pkt, mode):
    body = pkt[9:-1]  # 40 字节，首字节 0x18
    return {
        "all40": body,
        "skip1": body[1:],
        "first24": body[:24],
        "tail24": body[-24:],
    }.get(mode)


def try_codec(codec, extradata, packets, mode):
    try:
        ctx = av.CodecContext.create(codec, "r")
    except Exception as e:
        return None, -1, f"解码器不可用: {e}"
    try:
        if extradata:
            ctx.extradata = extradata
        ctx.sample_rate = RATE
    except Exception:
        pass
    frames, fails = [], 0
    for p in packets:
        d = extract(p, mode)
        if not d:
            continue
        try:
            for f in ctx.decode(av.Packet(d)):
                frames.append(f.to_ndarray().reshape(-1))
        except Exception:
            fails += 1
    if not frames:
        return None, fails, "无输出"
    return np.concatenate(frames), fails, ""


def main():
    raw = json.loads(CAP.read_text("utf-8"))["packets"]
    pkts = [bytes.fromhex(h) for h in raw]
    audio = [p for p in pkts if len(p) > 12 and p[8] == 0xD0]
    print(f"{CAP.name}: {len(audio)} 包，期望时长 {len(audio)*0.02:.2f}s")
    print("=" * 78)

    results = []
    for codec, extra in (("opus", opus_head()), ("speex", speex_header())):
        for mode in ("all40", "skip1", "first24", "tail24"):
            pcm, fails, note = try_codec(codec, extra, audio, mode)
            if pcm is None:
                print(f"{codec:<6} {mode:<8} {note} 失败={fails}")
                continue
            rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
            peak = int(np.max(np.abs(pcm)))
            dur = len(pcm) / RATE
            flag = "  <== 疑似正确" if rms > 100 else ""
            print(f"{codec:<6} {mode:<8} {dur:6.2f}s  RMS={rms:9.1f}  峰值={peak:6d}  "
                  f"失败={fails}{flag}")
            results.append((rms, codec, mode, pcm))

    if not results:
        print("全部失败")
        return 1

    results.sort(key=lambda x: x[0], reverse=True)
    rms, codec, mode, pcm = results[0]
    out = pathlib.Path(__file__).parent / f"decoded_{codec}_{mode}.wav"
    pcm16 = np.clip(pcm, -32768, 32767).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm16.tobytes())
    print("=" * 78)
    print(f"能量最高: {codec}/{mode} RMS={rms:.1f} -> {out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
