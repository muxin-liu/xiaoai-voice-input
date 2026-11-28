"""穷举 CABLE 设备的播放/录音组合，找出能真正跑通回环的那一对。

用法：python tools/find_cable.py
"""
import numpy as np
import sounddevice as sd

RATE = 44100
FREQ = 440
DUR = 1.0

OUT_CANDIDATES = [17, 7, 8, 21, 20]   # CABLE Input(DS), CABLE Input(MME), 16ch(MME), 16ch(WASAPI), CABLE Input(WASAPI)
IN_CANDIDATES = [11, 1, 24]           # CABLE Output(DS/MME/WASAPI)


def probe(out_dev, in_dev):
    t = np.arange(int(RATE * DUR)) / RATE
    sig = (0.3 * np.sin(2 * np.pi * FREQ * t)).astype(np.float32)
    pos = [0]
    rec = []

    def in_cb(indata, frames, ti, st):
        rec.append(indata[:, 0].copy())

    def out_cb(outdata, frames, ti, st):
        chunk = sig[pos[0]:pos[0] + frames]
        if len(chunk) < frames:
            chunk = np.pad(chunk, (0, frames - len(chunk)))
        outdata[:, 0] = chunk
        if outdata.shape[1] > 1:
            outdata[:, 1] = chunk
        pos[0] += frames

    out_ch = sd.query_devices(out_dev)["max_output_channels"]
    in_ch = sd.query_devices(in_dev)["max_input_channels"]
    # 声道数取小值，避免超限
    oc = min(2, out_ch)
    ic = min(2, in_ch) if in_ch <= 2 else 16

    ist = sd.InputStream(device=in_dev, samplerate=RATE, blocksize=1024,
                         dtype="float32", channels=ic, callback=in_cb)
    ost = sd.OutputStream(device=out_dev, samplerate=RATE, blocksize=1024,
                          dtype="float32", channels=oc, callback=out_cb)
    with ist, ost:
        sd.sleep(int(DUR * 1000) + 500)
    data = np.concatenate(rec) if rec else np.zeros(1, dtype=np.float32)
    rms = float(np.sqrt(np.mean(data ** 2)))
    return rms


def main():
    apis = sd.query_hostapis()
    print("候选组合探测中…\n")
    ok = []
    for o in OUT_CANDIDATES:
        for i in IN_CANDIDATES:
            try:
                oname = sd.query_devices(o)["name"][:26]
                iname = sd.query_devices(i)["name"][:26]
                rms = probe(o, i)
                mark = "✅" if rms > 0.01 else "  "
                print(f"{mark} out[{o}]:{oname:27} in[{i}]:{iname:27} rms={rms:.4f}")
                if rms > 0.01:
                    ok.append((o, i, rms))
            except Exception as e:
                print(f"   out[{o}] + in[{i}] 失败: {str(e)[:50]}")
    print()
    if ok:
        ok.sort(key=lambda x: -x[2])
        print(f"可用组合 {len(ok)} 个，最佳: out={ok[0][0]} in={ok[0][1]} rms={ok[0][2]:.4f}")
    else:
        print("没有可用组合 —— CABLE 设备被独占，需要退出占用程序（SayAll/豆包）后重试")


if __name__ == "__main__":
    main()
