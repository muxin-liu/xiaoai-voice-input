"""M1 端到端验证：一边跑采集播放，一边从 CABLE Output 录音。

用来确认「鼠标麦克风 -> CABLE -> 系统麦克风」整条链路的实际音质。

用法：python tools/m1_verify.py
  启动后倒数结束请说话，脚本会自动录下 CABLE Output 的声音并存 WAV。
"""
import pathlib
import subprocess
import sys
import time
import wave

import numpy as np
import sounddevice as sd

HERE = pathlib.Path(__file__).parent
IN_DEV = 1          # CABLE Output (MME)
IN_CH = 16
RATE = 16000
REC_SEC = 15


def main():
    print("启动采集管道（子进程）…", flush=True)
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "m1_pipeline.py"), "--seconds", "20"],
        cwd=str(HERE.parent))

    # 与采集并行录音：m1 约需 4 秒连上并开始推流，
    # 所以立刻开录，把前面的启动空档也录进来
    print(">>> 管道启动中，请立刻开始对着鼠标说话，连说 15 秒 <<<", flush=True)
    rec = []

    def cb(indata, frames, ti, status):
        rec.append(indata[:, 0].copy())

    try:
        with sd.InputStream(device=IN_DEV, channels=IN_CH, samplerate=RATE,
                            blocksize=320, dtype="int16", callback=cb):
            sd.sleep(REC_SEC * 1000)
    except Exception as e:
        print(f"录制失败: {type(e).__name__}: {e}")
        proc.terminate()
        return 1

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()

    if not rec:
        print("没录到数据")
        return 1
    data = np.concatenate(rec)
    rms = float(np.sqrt(np.mean(data.astype(np.float64) ** 2)))
    peak = int(np.max(np.abs(data)))
    print(f"\n录到 {len(data)} 样本 ({len(data)/RATE:.2f}s)  RMS={rms:.1f}  peak={peak}")

    out = HERE / f"m1_verify_{time.strftime('%H%M%S')}.wav"
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(data.astype(np.int16).tobytes())
    print(f"已保存: {out}")

    step = RATE // 2
    env = [int(np.abs(data[i:i + step]).mean()) for i in range(0, max(len(data) - step, 1), step)]
    print(f"包络(每0.5s): {env}")
    if peak > 1500:
        print("✅ CABLE Output 有实质音频 —— 鼠标麦克风已成为系统麦克风")
    else:
        print("⚠ 音量偏低，请确认说话时靠近鼠标，且系统默认录音设备是 CABLE Output")
    return 0


if __name__ == "__main__":
    sys.exit(main())
