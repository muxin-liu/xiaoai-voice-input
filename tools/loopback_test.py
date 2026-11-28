"""验证 VB-Cable 回环：写入 CABLE Input，能否从 CABLE Output 读回。

这是路线一的基石——如果回环不通，把 PCM 送进虚拟麦克风就无从谈起。

用法：python tools/loopback_test.py
"""
import numpy as np
import sounddevice as sd

RATE = 44100
DUR = 1.5
FREQ = 440


def find_devices():
    """实测可用的组合：DirectSound 下 CABLE Input(2ch) / CABLE Output(16ch)。"""
    apis = sd.query_hostapis()
    out_dev = in_dev = None
    for i, d in enumerate(sd.query_devices()):
        if apis[d["hostapi"]]["name"] != "Windows DirectSound":
            continue
        if d["name"].startswith("CABLE Input") and out_dev is None:
            out_dev = i
        if d["name"].startswith("CABLE Output") and in_dev is None:
            in_dev = i
    return out_dev, in_dev


def main():
    out_dev, in_dev = find_devices()
    print(f"播放设备: [{out_dev}] {sd.query_devices(out_dev)['name']}")
    print(f"录音设备: [{in_dev}] {sd.query_devices(in_dev)['name']}")

    t = np.arange(int(RATE * DUR)) / RATE
    sig = (0.3 * np.sin(2 * np.pi * FREQ * t)).astype(np.float32)

    app = sd.query_hostapis()
    print(f"hostapi: out={app[sd.query_devices(out_dev)['hostapi']]['name']} "
          f"in={app[sd.query_devices(in_dev)['hostapi']]['name']}")

    pos = [0]
    rec = []

    def in_cb(indata, frames, time_info, status):
        rec.append(indata.copy())

    def out_cb(outdata, frames, time_info, status):
        chunk = sig[pos[0]:pos[0] + frames]
        if len(chunk) < frames:
            chunk = np.pad(chunk, (0, frames - len(chunk)))
        outdata[:, 0] = chunk
        if outdata.shape[1] > 1:
            outdata[:, 1] = chunk
        pos[0] += frames

    # WASAPI 不允许跨设备 duplex，用两个独立单向流
    IN_CH = 16
    try:
        istream = sd.InputStream(device=in_dev, samplerate=RATE, blocksize=1024,
                                 dtype="float32", channels=IN_CH, callback=in_cb)
        ostream = sd.OutputStream(device=out_dev, samplerate=RATE, blocksize=1024,
                                  dtype="float32", channels=2, callback=out_cb)
        with istream, ostream:
            sd.sleep(int(DUR * 1000) + 600)
    except Exception as e:
        print(f"流打开失败: {type(e).__name__}: {e}")
        return 1

    if not rec:
        print("没有录到数据")
        return 1
    data = np.concatenate(rec)
    ch = data[:, 0]
    rms = float(np.sqrt(np.mean(ch ** 2)))
    peak = float(np.max(np.abs(ch)))
    print(f"\n回环录到 {len(ch)} 样本 ({len(ch)/RATE:.2f}s)  RMS={rms:.4f}  peak={peak:.4f}")

    # 频谱峰值位置
    if rms > 0.001:
        spec = np.abs(np.fft.rfft(ch[:min(len(ch), 65536)]))
        freqs = np.fft.rfftfreq(min(len(ch), 65536), 1 / RATE)
        dom = float(freqs[int(np.argmax(spec))])
        print(f"主频峰值: {dom:.1f} Hz  (期望 {FREQ})")
        print("\n✅ 回环成功 —— VB-Cable 可作为虚拟麦克风输出")
    else:
        print("\n❌ 回环无信号 —— 检查 CABLE 设备是否被禁用，或独占模式冲突")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
