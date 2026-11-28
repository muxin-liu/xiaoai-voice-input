"""M2：按键控制的语音通道。

与 M1 的差别：
  - 不再固定时长采集，改为「按一下开始 / 再按一下停止」
  - 600ms 防抖（设备一次按压会连发两条上报）
  - 播放前乘增益，修 CABLE 输出音量偏低的问题
  - 3 秒收不到音频帧则自动回到待机（设备 VAD 超时后会停推流）

用法：python tools/m2_app.py
"""
import asyncio
import collections
import pathlib
import struct
import subprocess
import sys
import threading
import time

import numpy as np
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
HERE = pathlib.Path(__file__).parent
PY32 = HERE / "py32" / "python.exe"
DECODE_SVC = HERE / "decode_service.py"

OUT_DEVICE = 8
OUT_CHANNELS = 2
OUT_RATE = 16000
SAMPLES = 320
GAIN = 5.0            # 有声帧的最大增益（补偿 CABLE 衰减）
AGC_TARGET = 16000.0  # AGC 目标峰值：小声帧放大、大声帧压缩
AGC_SMOOTH = 0.15     # 增益每帧逼近系数（20ms 帧 → 约 130ms 时间常数，防跳变）
NOISE_GATE = 250.0    # 峰值低于此视为底噪，不放大（否则 5 倍增益会放大环境噪声）
GAIN_MIN = 1.0
DEBOUNCE = 0.6
COOLDOWN = 1.5        # 0xD1 后设备要处理识别结果，期间不接受新的 0xD0
RETRY = 4             # 0xD0 重试次数
RETRY_GAP = 0.8
IDLE_TIMEOUT = 2.5    # 超过这么久没帧 = 设备 VAD 已停推，重发 0xD0 续流
D0_MAX_RETRIES = 3    # 连续续流失败上限，超了才放弃自动停止

VOICE_KEYS = (0xCB, 0xCC)

VK_RMENU = 0xA5
VK_LCONTROL = 0xA2
VK_LWIN = 0x5B
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
_user32 = __import__("ctypes").windll.user32


class _KEYBDINPUT(__import__("ctypes").Structure):
    _fields_ = [("wVk", __import__("ctypes").c_ushort),
                ("wScan", __import__("ctypes").c_ushort),
                ("dwFlags", __import__("ctypes").c_ulong),
                ("time", __import__("ctypes").c_ulong),
                ("dwExtraInfo", __import__("ctypes").c_size_t)]


class _U(__import__("ctypes").Union):
    # x64 下 INPUT 必须 40 字节；pad=24 会让 SendInput 返回 0
    _fields_ = [("ki", _KEYBDINPUT), ("pad", __import__("ctypes").c_byte * 32)]


class _INPUT(__import__("ctypes").Structure):
    _fields_ = [("type", __import__("ctypes").c_ulong), ("u", _U)]


def _send(vk, up=False, extended=False):
    """用 SendInput 发送单个按键事件（带真实扫描码）。"""
    ct = __import__("ctypes")
    scan = _user32.MapVirtualKeyW(vk, 0)
    flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | (KEYEVENTF_KEYUP if up else 0)
    inp = _INPUT()
    inp.type = 1
    inp.u.ki.wVk = vk
    inp.u.ki.wScan = scan
    inp.u.ki.dwFlags = flags
    inp.u.ki.time = 0
    inp.u.ki.dwExtraInfo = 0
    _user32.SendInput(1, ct.byref(inp), ct.sizeof(_INPUT))


IME_MODE = "wetype"   # wetype=Ctrl+Win（默认） / winh=Win+H（系统听写，对比识别率用）


def ime_down():
    import time as _t
    if IME_MODE == "winh":
        # 系统语音输入（Win+H）：按住两键直到录音结束
        _send(VK_LWIN, extended=True)
        _t.sleep(0.10)
        _send(0x48, extended=False)   # H
        return
    # 微信输入法 WeType：按住 Ctrl+Win 唤起语音。
    # 关键：必须逐事件发送，两键间隔 >=80ms。
    # 单批零间隔发送会被 WeType 拒绝（真机不出字）。
    _send(VK_LCONTROL, extended=False)
    _t.sleep(0.10)
    _send(VK_LWIN, extended=True)


def ime_up():
    import time as _t
    if IME_MODE == "winh":
        _send(0x48, up=True, extended=False)
        _t.sleep(0.05)
        _send(VK_LWIN, up=True, extended=True)
        return
    _send(VK_LWIN, up=True, extended=True)
    _t.sleep(0.05)
    _send(VK_LCONTROL, up=True, extended=False)


def build(opcode, params=b"", sn=1):
    w1 = (1 << 15) | (1 << 14) | (opcode & 0xFF)
    body = bytes([sn]) + params
    return (b"\xfe\xdc\xba" + w1.to_bytes(2, "big")
            + len(body).to_bytes(2, "big") + body + b"\xef")


class DecoderService:
    def __init__(self):
        self.proc = subprocess.Popen(
            [str(PY32), str(DECODE_SVC)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=None, bufsize=0)
        if self._read_u32() is None:
            raise RuntimeError("解码服务启动失败")
        self._lock = threading.Lock()

    def _read_u32(self):
        h = self.proc.stdout.read(4)
        return struct.unpack("<I", h)[0] if h and len(h) == 4 else None

    def decode(self, frames):
        with self._lock:
            try:
                self.proc.stdin.write(struct.pack("<I", len(frames)) + b"".join(frames))
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                return None
            n = self._read_u32()
            if n is None or n == 0:
                return b""
            data = self.proc.stdout.read(n)
            return data if data and len(data) == n else None

    def close(self):
        try:
            self.proc.stdin.write(struct.pack("<I", 0))
            self.proc.stdin.flush()
            self.proc.terminate()
        except Exception:
            pass


class Player:
    def __init__(self, gain=GAIN):
        import sounddevice as sd
        self.sd = sd
        self.gain = gain
        self.cur_gain = gain
        self.buf = collections.deque()
        self.lock = threading.Lock()
        self.stream = None
        self.active = False
        self.frames_in = 0
        self.peak = 0

    def start(self):
        if self.active:
            return
        with self.lock:
            self.buf.clear()
        self.stream = self.sd.OutputStream(
            device=OUT_DEVICE, channels=OUT_CHANNELS, samplerate=OUT_RATE,
            dtype="int16", blocksize=SAMPLES, callback=self._cb)
        self.stream.start()
        self.active = True
        self.frames_in = 0
        self.peak = 0
        self.cur_gain = self.gain

    def stop(self):
        if not self.active:
            return
        self.active = False
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass
        self.stream = None

    def _cb(self, outdata, frames, ti, status):
        chunks, need = [], frames
        with self.lock:
            while need > 0 and self.buf:
                c = self.buf[0]
                if len(c) > need:
                    chunks.append(c[:need])
                    self.buf[0] = c[need:]
                    need = 0
                else:
                    chunks.append(c)
                    self.buf.popleft()
                    need -= len(c)
        if need > 0:
            chunks.append(np.zeros(need, dtype=np.int16))
        arr = np.concatenate(chunks) if chunks else np.zeros(frames, dtype=np.int16)
        outdata[:, 0] = arr
        if outdata.shape[1] > 1:
            outdata[:, 1] = arr

    def push(self, pcm):
        if not pcm:
            return
        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        p = float(np.max(np.abs(arr))) if arr.size else 0
        self.peak = max(self.peak, int(p))
        if p < NOISE_GATE:
            # 噪声门：底噪帧直接透传，不放大环境噪声
            scale = 1.0
        else:
            # AGC：小声帧放大到目标峰值，大声帧压缩，增益平滑过渡防帧间跳变
            target = min(self.gain, AGC_TARGET / p)
            target = max(GAIN_MIN, target)
            self.cur_gain += (target - self.cur_gain) * AGC_SMOOTH
            scale = self.cur_gain
            if p * scale > 32767:   # 限幅兜底防削顶
                scale = 32767.0 / p
        arr = np.clip(arr * scale, -32767, 32767).astype(np.int16)
        self.frames_in += 1
        with self.lock:
            self.buf.append(arr)


class App:
    def __init__(self):
        self.decoder = None
        self.player = None
        self.state = "idle"
        self.last_press = 0.0
        self.last_stop = 0.0
        self.last_frame = 0.0
        self.loop = None
        self.send = None
        self.total_frames = 0
        self.alt_held = False
        self.d0_retries = 0

    def on_key(self, key_id, st):
        if st != 1:
            return
        if key_id not in VOICE_KEYS:
            print(f"  · 其他按键 0x{key_id:02X}（忽略）", flush=True)
            return
        now = time.time()
        if now - self.last_press < DEBOUNCE:
            return
        self.last_press = now
        self.toggle()

    def toggle(self):
        asyncio.run_coroutine_threadsafe(self._toggle_async(), self.loop)

    async def _toggle_async(self):
        if self.state == "idle":
            # 冷却：0xD1 后设备要处理识别结果，太快再启动会被忽略
            gap = time.time() - self.last_stop
            if gap < COOLDOWN:
                print(f"  · 冷却中（还剩 {COOLDOWN - gap:.1f}s），忽略这次按键", flush=True)
                return
            self.state = "recording"
            self.player.start()
            self.last_frame = time.time()
            base = self.total_frames
            for attempt in range(RETRY):
                await self.send(build(0xD0, b"\x01"))
                await asyncio.sleep(RETRY_GAP)
                if self.total_frames > base:
                    # 设备已开始推流，此刻再按住 Ctrl+Win，
                    # 保证微信输入法一进入录音就有声音，不会录到前面的空白
                    ime_down()
                    self.alt_held = True
                    print(f"▶ 开始录音（第 {attempt + 1} 次启动成功，已按住 Ctrl+Win）", flush=True)
                    return
                if attempt < RETRY - 1:
                    print(f"  · 设备未推流，重试 {attempt + 1}/{RETRY - 1}", flush=True)
                    await self.send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
                    await asyncio.sleep(0.3)
            print("  ✗ 多次尝试均无音频。建议：开关鼠标电源，或重启蓝牙服务", flush=True)
            self.state = "idle"
            self.player.stop()
            self.last_stop = time.time()
        else:
            self.state = "idle"
            # 先松开 Ctrl+Win（让微信输入法结束并上屏），再停设备推流
            if self.alt_held:
                ime_up()
                self.alt_held = False
            await asyncio.sleep(0.15)
            await self.send(build(0xD1))
            self.player.stop()
            self.last_stop = time.time()
            print(f"■ 停止录音（本轮 {self.player.frames_in} 帧，"
                  f"峰值 {self.player.peak}）", flush=True)

    def on_audio(self, frame_bytes):
        self.last_frame = time.time()
        self.total_frames += 1
        self.d0_retries = 0
        if self.state != "recording" or not self.player:
            return
        pcm = self.decoder.decode([frame_bytes])
        if pcm:
            self.player.push(pcm)


async def run(app):
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
    if dev is None:
        raise RuntimeError("取不到设备")
    res = await dev.get_gatt_services_async()
    af = next((s for s in res.services if str(s.uuid).lower().startswith("0000af00")), None)
    if af is None:
        raise RuntimeError("未找到 AF00：官方软件占用或设备休眠")
    ch = {str(c.uuid).lower()[4:8]: c
          for c in (await af.get_characteristics_async()).characteristics}
    wr, nt = ch.get("af05"), ch.get("af06")
    if not (wr and nt):
        raise RuntimeError("AF05/AF06 缺失")

    async def send(frame):
        w = DataWriter()
        w.write_bytes(frame)
        return await wr.write_value_with_result_async(w.detach_buffer())

    app.loop = asyncio.get_running_loop()
    app.send = send

    print("  启动解码器与播放器…", flush=True)
    app.decoder = DecoderService()
    app.player = Player()

    def on_notify(sender, ev):
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
            app.on_audio(p[9:-1])
        elif p[:3] == b"\xfe\xdc\xba" and len(p) >= 9:
            op = int.from_bytes(p[3:5], "big") & 0xFF
            if op == 0x40 and len(p) >= 11:
                body = p[7:-1]
                if len(body) >= 3:
                    app.on_key(body[1], body[2])
            elif op == 0x0E:
                print("  ● 设备上报：说完了", flush=True)

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.0)
    print("✓ 就绪。按鼠标语音键开始 / 再按一次停止（Ctrl+C 退出）", flush=True)
    print("-" * 62, flush=True)

    try:
        while True:
            await asyncio.sleep(0.5)
            if app.state == "recording" and time.time() - app.last_frame > IDLE_TIMEOUT:
                # 设备端 VAD 判定"说完"后会停止推流——这不是会话结束，
                # 重发 0xD0 把流拉起来，录音状态与 Ctrl+Win 保持不变
                if app.d0_retries >= D0_MAX_RETRIES:
                    print("  ✗ 续流多次失败，自动停止", flush=True)
                    app.toggle()
                    continue
                app.d0_retries += 1
                print(f"  ↻ 设备停推（VAD），重发 0xD0 续流 "
                      f"{app.d0_retries}/{D0_MAX_RETRIES}", flush=True)
                try:
                    await app.send(build(0xD0, b"\x01"))
                except Exception:
                    pass
                app.last_frame = time.time()  # 给设备 2.5s 响应窗口
    finally:
        if app.state == "recording":
            try:
                await send(build(0xD1))
            except Exception:
                pass
        app.player.stop()
        app.decoder.close()
        dev.close()


def main():
    global IME_MODE
    if "--ime" in sys.argv:
        i = sys.argv.index("--ime")
        if i + 1 < len(sys.argv) and sys.argv[i + 1] in ("wetype", "winh"):
            IME_MODE = sys.argv[i + 1]
    if not PY32.exists():
        print(f"缺少 32 位 Python: {PY32}")
        return 1
    print(f"  触发方式: {IME_MODE} "
          f"({'Ctrl+Win 微信输入法' if IME_MODE == 'wetype' else 'Win+H 系统听写'})",
          flush=True)
    app = App()
    try:
        asyncio.run(run(app))
    except KeyboardInterrupt:
        print("\n已退出")
    except Exception as e:
        print(f"✗ {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
