"""M2：按键控制的语音通道。

与 M1 的差别：
  - 不再固定时长采集，改为「按一下开始 / 再按一下停止」
  - 600ms 防抖（设备一次按压会连发两条上报）
  - 播放前乘增益，修 CABLE 输出音量偏低的问题
  - 3 秒收不到音频帧则自动回到待机（设备 VAD 超时后会停推流）

用法：python tools/m2_app.py   （需带 tkinter 的 Python，见 requirements.txt）
M3：托盘 + 主窗口 —— 左键托盘/菜单"显示主界面"开窗，右键菜单仅两项（显示主界面/退出）；
    三态图标 × 明暗两套，跟随系统深浅色。
"""
import asyncio
import collections
import ctypes
import json
import pathlib
import queue
import struct
import subprocess
import sys
import threading
import time
import winreg

import numpy as np
import pystray
from PIL import Image, ImageDraw
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

ADDR = 0xFC1499E5403C
APP_NAME = "小爱语音输入 (Trae)"   # 测试期后缀：与另一 Agent 的实例区分，正式版去掉
HERE = pathlib.Path(__file__).parent
PY32 = HERE / "py32" / "python.exe"
DECODE_SVC = HERE / "decode_service.py"
CONFIG_PATH = HERE.parent / "config.json"

OUT_DEVICE = 8                      # 仅作回退：优先按名字解析（序号会随插拔变化）
OUT_DEVICE_NAME = "CABLE In 16ch"   # 虚拟声卡的播放侧（我们写、WeType 从对侧读）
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


def ime_down():
    import time as _t
    # 微信输入法 WeType：按住 Ctrl+Win 唤起语音。
    # 关键：必须逐事件发送，两键间隔 >=80ms。
    # 单批零间隔发送会被 WeType 拒绝（真机不出字）。
    _send(VK_LCONTROL, extended=False)
    _t.sleep(0.10)
    _send(VK_LWIN, extended=True)


def ime_up():
    import time as _t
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
        self.out_device = self._resolve_device()
        self.gain = gain
        self.cur_gain = gain
        self.buf = collections.deque()
        self.lock = threading.Lock()
        self.stream = None
        self.active = False
        self.frames_in = 0
        self.peak = 0
        print(f"[audio] 推流 → {OUT_DEVICE_NAME} (#{self.out_device})，"
              f"仅占用虚拟声卡播放侧，不改系统默认输出设备", flush=True)

    def _resolve_device(self):
        """按名字解析虚拟声卡：设备序号会随插拔/驱动变化，不能写死。"""
        try:
            for i, d in enumerate(self.sd.query_devices()):
                if (OUT_DEVICE_NAME.lower() in d["name"].lower()
                        and d["max_output_channels"] >= OUT_CHANNELS):
                    return i
        except Exception:
            pass
        return OUT_DEVICE

    def start(self):
        if self.active:
            return
        with self.lock:
            self.buf.clear()
        self.stream = self.sd.OutputStream(
            device=self.out_device, channels=OUT_CHANNELS, samplerate=OUT_RATE,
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


# ===================== 配置（config.json） =====================
DEFAULT_CONFIG = {
    "ime": "wetype",            # 目前仅微信；后续可扩展其他输入法
    "gain": GAIN,
}


def load_config():
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return {**DEFAULT_CONFIG, **cfg}
    except Exception:
        return dict(DEFAULT_CONFIG)


# ===================== 系统深浅色检测 =====================
def system_dark():
    """读 SystemUsesLightTheme（0=深色）。托盘图标跟随任务栏用这个。"""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as k:
            return winreg.QueryValueEx(k, "SystemUsesLightTheme")[0] == 0
    except OSError:
        return False


def _watch_theme(on_change):
    """隐藏窗口监听 WM_SETTINGCHANGE（系统深浅色切换广播），失败则降级轮询。"""
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        WM_SETTINGCHANGE = 0x001A
        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
            wintypes.WPARAM, wintypes.LPARAM)

        class MSG(ctypes.Structure):   # wintypes 未必提供 MSG
            _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                        ("wParam", wintypes.WPARAM),
                        ("lParam", wintypes.LPARAM),
                        ("time", wintypes.DWORD), ("pt", wintypes.POINT)]

        class WNDCLASS(ctypes.Structure):
            _fields_ = [
                ("style", ctypes.c_uint), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HCURSOR),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        # 64 位下必须声明签名，否则句柄/返回值被截断成 32 位
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wintypes.HWND, wintypes.HMENU,
            wintypes.HINSTANCE, ctypes.c_void_p]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DefWindowProcW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

        def wndproc(hwnd, msg, wp, lp):
            if msg == WM_SETTINGCHANGE:
                try:
                    on_change()
                except Exception:
                    pass
            return user32.DefWindowProcW(hwnd, msg, wp, lp)

        proc = WNDPROC(wndproc)  # noqa: F841 —— 必须持有引用，防止被 GC
        wc = WNDCLASS()
        wc.lpfnWndProc = proc
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = "M2ThemeWatcher"
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(
            0, "M2ThemeWatcher", None, 0, 0, 0, 0, 0, None, None,
            wc.hInstance, None)
        if not hwnd:
            raise OSError("CreateWindowExW 失败")
        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception:
        # 降级：2 秒轮询注册表（切换主题最多延迟 2s，可接受）
        last = system_dark()
        while True:
            time.sleep(2.0)
            cur = system_dark()
            if cur != last:
                last = cur
                try:
                    on_change()
                except Exception:
                    pass


# ===================== 托盘图标（DESIGN.md §9.7） =====================
def draw_icon(state, dark, pulse=1.0):
    """64×64 画布 → 缩到 32×32 托盘标准尺寸。state: idle | recording | disconnected"""
    fg = {
        "recording": (255, 122, 26),                       # 橙 #FF7A1A
        "disconnected": (139, 151, 168) if dark else (91, 120, 150),
        "idle": (230, 237, 243) if dark else (18, 60, 99),
    }[state]
    a = 178 if state == "disconnected" else 255
    if state == "recording":
        a = int(a * pulse)  # 呼吸脉动走 alpha，比改 RGB 自然
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rgba = (*fg, a)
    d.rounded_rectangle([16, 6, 48, 58], radius=16, outline=rgba, width=5)
    d.line([32, 8, 32, 32], fill=rgba, width=5)
    d.ellipse([28, 16, 36, 24], fill=rgba)   # 滚轮 = currentColor
    if state == "disconnected":
        d.line([16, 56, 48, 10], fill=rgba, width=6)  # 斜杠 = 形状通道
    return img.resize((32, 32), Image.Resampling.LANCZOS)


class Tray:
    """M3 托盘：三态图标 + 极简菜单（左键=显示主界面，右键=显示主界面/退出）。"""

    STATE_TEXT = {
        "connecting": "连接中…",
        "idle": "待机（已连接）",
        "recording": "录音中",
        "disconnected": "断连",
    }

    def __init__(self, app, cfg):
        self.app = app
        self.cfg = cfg
        self.state = "connecting"
        self.dark = system_dark()
        self._pulse_phase = 0.0
        self._stop = threading.Event()
        self.cmdq = queue.Queue()   # 托盘线程 → 主窗口线程的命令通道
        self.icon = pystray.Icon(
            "xiaoai_voice_trae", draw_icon("idle", self.dark), APP_NAME,
            menu=self._build_menu())

    # ---------- 菜单（仅两项） ----------
    def _build_menu(self):
        M, Menu = pystray.MenuItem, pystray.Menu
        tray = self

        def show_window(icon, item):
            tray.cmdq.put("show")

        def quit_app(icon, item):
            tray.request_stop()

        return Menu(
            # default=True → 左键点击托盘图标直接触发"显示主界面"
            M("显示主界面", show_window, default=True),
            M("退出", quit_app),
        )

    def request_stop(self):
        """停止：置位退出事件 + 停托盘 + 通知主窗口销毁。可重复调用。"""
        self._stop.set()
        try:
            self.icon.stop()
        except Exception:
            pass
        self.cmdq.put("quit")

    # ---------- 状态与图标 ----------
    def set_state(self, state):
        if state != self.state:
            self.state = state
            self._update_icon()

    def _update_icon(self, pulse=1.0):
        try:
            self.icon.icon = draw_icon(
                "recording" if self.state == "recording" else
                "disconnected" if self.state == "disconnected" else "idle",
                self.dark, pulse)
        except Exception:
            pass

    def on_theme_change(self):
        self.dark = system_dark()
        self._update_icon()

    # ---------- 线程 ----------
    def _pulse_loop(self):
        """录音中图标呼吸（0.7s 半周期）。"""
        while not self._stop.wait(0.7):
            if self.state == "recording":
                self._pulse_phase = 1.0 - self._pulse_phase
                self._update_icon(pulse=0.55 + 0.45 * self._pulse_phase)

    def run(self):
        threading.Thread(target=_watch_theme,
                         args=(self.on_theme_change,), daemon=True).start()
        threading.Thread(target=self._pulse_loop, daemon=True).start()
        self.icon.run()  # 阻塞直到 icon.stop()


class MainWindow:
    """主窗口（极简）：状态指示 + 触发方式 + 退出。关闭窗口 = 隐藏到托盘。"""

    BG = {True: ("#12161B", "#E6EDF3", "#8B97A8"),   # dark: bg, fg, muted
          False: ("#FFFFFF", "#123C63", "#5B7896")}   # light
    DOT = {"idle": "#8B97A8", "recording": "#FF7A1A",
           "disconnected": "#8B97A8", "connecting": "#8B97A8"}

    def __init__(self, tray, cfg):
        import tkinter as tk
        self.tk = tk
        self.tray = tray
        self.cfg = cfg
        self._last_state = None
        self._last_dark = None

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("320x200")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.hide)  # 点 X = 隐藏到托盘

        pad = {"padx": 16, "pady": 6}
        self.hdr = tk.Label(self.root, text=APP_NAME,
                            font=("Segoe UI", 14, "bold"))
        self.hdr.pack(anchor="w", **pad)

        row = tk.Frame(self.root)
        row.pack(anchor="w", padx=16, pady=(0, 4))
        self.dot_c = tk.Canvas(row, width=12, height=12,
                               highlightthickness=0, bd=0)
        self.dot_c.pack(side="left", padx=(0, 8))
        self.dot = self.dot_c.create_oval(2, 2, 10, 10, fill="#8B97A8",
                                          outline="")
        self.status = tk.Label(row, text="连接中…", font=("Segoe UI", 11))
        self.status.pack(side="left")

        self.mode_lbl = tk.Label(self.root, text="触发方式",
                                 font=("Segoe UI", 10))
        self.mode_lbl.pack(anchor="w", padx=16, pady=(10, 0))
        # 目前仅微信输入法；其他输入法后续按同一触发接口扩展
        self.mode_val = tk.Label(self.root, text="微信输入法（Ctrl+Win）",
                                 font=("Segoe UI", 10))
        self.mode_val.pack(anchor="w", padx=28)

        tk.Button(self.root, text="退出", width=10,
                  command=self._on_quit).pack(side="right", padx=16, pady=12)

        self._apply_theme()
        self.root.after(200, self._poll)

    # ---------- 交互 ----------
    def _on_quit(self):
        self.tray.request_stop()

    def hide(self):
        self.root.withdraw()   # 隐藏，托盘还在

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    # ---------- 主题与状态刷新 ----------
    def _apply_theme(self, dark=None):
        dark = self.tray.dark if dark is None else dark
        bg, fg, muted = self.BG[dark]
        self.root.configure(bg=bg)
        for w in (self.hdr, self.status, self.mode_lbl, self.mode_val):
            w.configure(bg=bg, fg=fg)
        self._muted = muted

    def _poll(self):
        try:
            # 1) 托盘命令
            while True:
                cmd = self.tray.cmdq.get_nowait()
                if cmd == "show":
                    self.show()
                elif cmd == "quit":
                    self.root.destroy()
                    return
            # 2) 主题变化
            if self.tray.dark != self._last_dark:
                self._last_dark = self.tray.dark
                self._apply_theme()
            # 3) 状态变化
            st = self.tray.state
            if st != self._last_state:
                self._last_state = st
                self.status.configure(text=Tray.STATE_TEXT[st])
                self.dot_c.itemconfigure(self.dot, fill=self.DOT[st])
        except Exception:
            pass
        self.root.after(200, self._poll)

    def run(self):
        self.root.mainloop()


class MuteGuard:
    """录音期间解除通信闪避静音（微信输入法录音触发 Windows 闪避，
    会把其他应用会话静音，导致音乐/提示音中断——2026-11-29 真机实测：
    python/TMPThumbHD 会话被置 mute，解除后音乐不断）。"""

    INTERVAL = 0.2

    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()

    def run(self):
        # 后台线程必须自初始化 COM，否则 GetAllSessions 抛 0x800401F0
        # （CoE_NotInitialized），且会被下面的 except 吞掉变成静默空转
        ctypes.windll.ole32.CoInitialize(None)
        from pycaw.pycaw import AudioUtilities
        while not self._stop.wait(self.INTERVAL):
            if self.app.state != "recording":
                continue
            try:
                for s in AudioUtilities.GetAllSessions():
                    if not s.Process:
                        continue
                    try:
                        sav = s.SimpleAudioVolume
                        if sav.GetMute():
                            sav.SetMute(0, None)   # EventContext 可空
                    except Exception:
                        continue
            except Exception:
                pass


class App:
    def __init__(self, tray=None):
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
        self.tray = tray
        self.mute_guard = MuteGuard(self)

    def _tray(self, state):
        if self.tray:
            self.tray.set_state(state)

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
            if COOLDOWN - gap > 0.05:   # 留 50ms 容差，避免边界上误吞按键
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
                    self._tray("recording")
                    print(f"▶ 开始录音（第 {attempt + 1} 次启动成功，已按住 Ctrl+Win）", flush=True)
                    return
                if attempt < RETRY - 1:
                    print(f"  · 设备未推流，重试 {attempt + 1}/{RETRY - 1}", flush=True)
                    await self.send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
                    await asyncio.sleep(0.3)
            print("  ✗ 多次尝试均无音频。建议：开关鼠标电源，或重启蓝牙服务", flush=True)
            self.state = "idle"
            self._tray("idle")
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
            self._tray("idle")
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


async def _connect_gatt():
    """连接并取到 AF05/AF06。设备休眠/刚被占用是常见瞬态，失败则关句柄重试。"""
    last_err = "未知"
    for attempt in range(6):
        dev = None
        try:
            dev = await BluetoothLEDevice.from_bluetooth_address_async(ADDR)
            if dev is not None:
                res = await dev.get_gatt_services_async()
                af = next((s for s in res.services
                           if str(s.uuid).lower().startswith("0000af00")), None)
                if af is None:
                    last_err = "未找到 AF00（设备休眠或官方软件占用）"
                else:
                    ch = {str(c.uuid).lower()[4:8]: c
                          for c in (await af.get_characteristics_async()).characteristics}
                    wr, nt = ch.get("af05"), ch.get("af06")
                    if wr and nt:
                        return dev, wr, nt
                    last_err = "AF05/AF06 缺失（设备休眠或正被官方软件占用）"
            else:
                last_err = "取不到设备"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
        if attempt < 5:
            print(f"  · 连接未就绪（{last_err}），2s 后重试 {attempt + 1}/5"
                  f" —— 请动一下鼠标", flush=True)
            await asyncio.sleep(2.0)
    raise RuntimeError(f"连接失败：{last_err}")


async def run(app):
    print("请先动一下鼠标唤醒设备…", flush=True)
    await asyncio.sleep(1.5)

    dev, wr, nt = await _connect_gatt()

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
    app._tray("idle")
    print("✓ 就绪。按鼠标语音键开始 / 再按一次停止（Ctrl+C 退出）", flush=True)
    print("-" * 62, flush=True)

    try:
        while True:
            await asyncio.sleep(0.5)
            if app.tray and app.tray._stop.is_set():
                print("收到托盘退出指令，清理中…", flush=True)
                break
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
    cfg = load_config()
    if not PY32.exists():
        print(f"缺少 32 位 Python: {PY32}")
        return 1
    print(f"  {APP_NAME} 启动", flush=True)
    print("  触发方式: Ctrl+Win 微信输入法", flush=True)

    tray = Tray(None, cfg)   # app 还没建；Tray 仅持引用，下面回填
    app = App(tray)
    tray.app = app

    # 托盘线程（BLE 连接期间就能看到"连接中"状态）
    threading.Thread(target=tray.run, daemon=True).start()
    # 录音期间解除通信闪避静音
    threading.Thread(target=app.mute_guard.run, daemon=True).start()

    # BLE/音频管线 → 后台线程（主线程留给 tkinter）
    pipeline_err = []

    def _pipeline():
        try:
            asyncio.run(run(app))
        except KeyboardInterrupt:
            pass
        except Exception as e:
            pipeline_err.append(e)
            tray.set_state("disconnected")
            print(f"✗ {type(e).__name__}: {e}", flush=True)

    pt = threading.Thread(target=_pipeline, daemon=True)
    pt.start()

    # 主窗口（主线程）
    win = MainWindow(tray, cfg)
    win.run()   # 阻塞到窗口销毁（退出按钮/菜单"退出"）

    # 清理：等管线收尾（0.5s 轮询内会看到 _stop 并 break）
    tray._stop.set()
    pt.join(timeout=5)
    if pipeline_err:
        print("（管线错误，见上方日志）", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
