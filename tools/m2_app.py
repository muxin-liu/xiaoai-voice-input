"""M2：按键控制的语音通道。

与 M1 的差别：
  - 不再固定时长采集，改为「按一下开始 / 再按一下停止」
  - 600ms 防抖（设备一次按压会连发两条上报）
  - 播放前乘增益，修 CABLE 输出音量偏低的问题
  - 3 秒收不到音频帧则自动回到待机（设备 VAD 超时后会停推流）

用法：python tools/m2_app.py   （需带 tkinter 的 Python，见 requirements.txt）
M3：托盘 + 主窗口 —— 左键托盘/菜单"显示主界面"开窗，右键菜单仅两项（显示主界面/退出）；
    三态图标 × 明暗两套，跟随系统深浅色。
M4：主窗换成 pywebview 三页界面（tools/ui_main.html，DESIGN.md §10），
    Python 侧通过 js_api 暴露状态与配置；webview 不可用时回退 tkinter 主窗。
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
import traceback
import winreg

import numpy as np
import pystray
from PIL import Image, ImageDraw
from winrt.windows.devices.bluetooth import BluetoothLEDevice
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
)
from winrt.windows.storage.streams import DataWriter

# 并行会话产出的两个混入模块（与本文件同目录）
from webapi_ext import WebApiExtMixin
from onboarding import OnboardingApi, list_cable_devices

ADDR = 0xFC1499E5403C
APP_NAME = "小爱语音输入"
def _res_dir():
    """资源目录：源码运行=本文件目录；打包后=PyInstaller 解包目录。"""
    if getattr(sys, "frozen", False):
        return pathlib.Path(getattr(sys, "_MEIPASS",
                                    pathlib.Path(sys.executable).parent))
    return pathlib.Path(__file__).parent


def _data_dir():
    """可写目录：config.json 放在 exe 同目录（便携，不写入临时解包目录）。"""
    if getattr(sys, "frozen", False):
        return pathlib.Path(sys.executable).parent
    return pathlib.Path(__file__).parent.parent


HERE = _res_dir()
DATA_DIR = _data_dir()
PY32 = HERE / "py32" / "python.exe"
DECODE_SVC = HERE / "decode_service.py"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "app.log"
_LOG_LOCK = threading.Lock()


def log(msg):
    """运行日志：窗口版没有控制台，出问题时可查看 exe 同目录的 app.log。
    带锁写入：按键线程/管线线程/网页线程并发写，无锁会丢行。"""
    try:
        with _LOG_LOCK:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 512 * 1024:
                LOG_PATH.replace(LOG_PATH.with_suffix(".log.1"))
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%m-%d %H:%M:%S ") + str(msg) + "\n")
    except Exception:
        pass
APP_ICON = HERE / "assets" / "brand" / "app.ico"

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
        self._lock = threading.Lock()
        self._restart_count = 0
        self._last_restart = 0.0
        self._spawn()

    def _spawn(self):
        self.proc = subprocess.Popen(
            [str(PY32), str(DECODE_SVC)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
            # 主程序是窗口版（无控制台），若不指定该标志，
            # 32 位 python.exe 会额外弹出一个控制台窗口
            creationflags=0x08000000)   # CREATE_NO_WINDOW
        if self._read_u32() is None:
            raise RuntimeError("解码服务启动失败")

    def _read_u32(self):
        h = self.proc.stdout.read(4)
        return struct.unpack("<I", h)[0] if h and len(h) == 4 else None

    def _restart(self):
        """崩溃（管道断/进程死）后拉起新实例。最多连续 3 次，防死循环。"""
        now = time.time()
        if now - self._last_restart < 10:
            self._restart_count += 1
        else:
            self._restart_count = 1
        self._last_restart = now
        if self._restart_count > 3:
            raise RuntimeError("解码服务连续崩溃，放弃重启")
        try:
            self.proc.kill()
        except Exception:
            pass
        self._spawn()
        print(f"  ↻ 解码服务已重启（第 {self._restart_count} 次）", flush=True)

    def decode(self, frames):
        with self._lock:
            for attempt in (0, 1):     # 崩溃则重启后重试一次
                try:
                    self.proc.stdin.write(
                        struct.pack("<I", len(frames)) + b"".join(frames))
                    self.proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    if attempt == 0:
                        self._restart()
                        continue
                    return None
                n = self._read_u32()
                if n is None:
                    # 进程死亡：read 返回空（写成功但对方已退出）
                    if attempt == 0:
                        self._restart()
                        continue
                    return None
                if n == 0:
                    return b""
                data = self.proc.stdout.read(n)
                if data and len(data) == n:
                    return data
                if attempt == 0:
                    self._restart()
                    continue
                return None
        return None

    def close(self):
        try:
            self.proc.stdin.write(struct.pack("<I", 0))
            self.proc.stdin.flush()
            self.proc.terminate()
        except Exception:
            pass


class Player:
    def __init__(self, gain=GAIN, device_name=OUT_DEVICE_NAME):
        import sounddevice as sd
        self.sd = sd
        self.device_name = device_name or OUT_DEVICE_NAME
        self.out_device = self._resolve_device()
        self.gain = gain
        self.cur_gain = gain
        self.buf = collections.deque()
        self.lock = threading.Lock()
        self.stream = None
        self.active = False
        self.frames_in = 0
        self.peak = 0
        print(f"[audio] 推流 → {self.device_name} (#{self.out_device})，"
              f"仅占用虚拟声卡播放侧，不改系统默认输出设备", flush=True)

    def set_device(self, name):
        """录音间隙切换语音输出设备（引导页选择后即时生效）。"""
        if self.active:
            return False
        self.device_name = name or OUT_DEVICE_NAME
        self.out_device = self._resolve_device()
        return True

    def _resolve_device(self):
        """按名字解析虚拟声卡：设备序号会随插拔/驱动变化，不能写死。"""
        want = (self.device_name or OUT_DEVICE_NAME).lower()
        try:
            for i, d in enumerate(self.sd.query_devices()):
                if (want in d["name"].lower()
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
    "out_device": OUT_DEVICE_NAME,  # 语音写入的虚拟声卡播放设备（引导页可选）
    "onboarded": False,         # 是否走完首次引导（决定启动时进引导还是主页面）
    "autostart": False,         # 开机自启（注册表 Run 键，设置页可切换）
    "theme": "auto",            # 外观：auto 跟随系统 / light / dark
    # 四向手势（翻译键 0xC9 按住 + 移动）：动作表持久化到 config.json
    "gesture": {
        "enabled": True,
        "timeout_ms": 1500,      # 手势窗时长；超时无滑动 = 点按
        "threshold_px": 40,      # 主轴位移阈值
        "tap": "key:Enter",      # 单纯按翻译键
        "up": "key:Ctrl+Z",
        "down": "key:Enter",     # Ctrl+Y 无实际意义，默认改为回车
        "left": "key:Ctrl+C",
        "right": "key:Ctrl+V",
        # 鼠标固件按翻译键时同时发 HID 小键盘回车（先于 BLE 到达），
        # 开启后由键盘钩子吞掉，避免"先出 Enter 再出快捷键"
        "suppress_hid_enter": True,
    },
}


def load_config():
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        merged = {**DEFAULT_CONFIG, **cfg}
        # gesture 是嵌套 dict：文件里只写了部分键时按默认补齐
        merged["gesture"] = {**DEFAULT_CONFIG["gesture"],
                             **(cfg.get("gesture") or {})}
        return merged
    except Exception:
        import copy
        return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg):
    """整份写回 config.json（保留中文，缩进 2）。"""
    try:
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return True
    except Exception as e:
        print(f"✗ 保存配置失败: {e}", flush=True)
        return False


def sync_autostart(enabled):
    """把开机自启同步到注册表 Run 键（当前 Python + 主脚本绝对路径）。"""
    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    name = APP_NAME
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key, 0,
                            winreg.KEY_SET_VALUE) as k:
            if enabled:
                if getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}"'          # 打包后直接启动 exe
                else:
                    cmd = f'"{sys.executable}" "{HERE / "m2_app.py"}"'
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
        return True
    except OSError as e:
        print(f"✗ 同步开机自启失败: {e}", flush=True)
        return False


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


# ===================== 托盘图标（品牌 logo + 三态） =====================
BRAND_PNG = HERE / "assets" / "brand" / "png"


def _brand_img(name):
    """读取品牌 PNG（不存在或损坏返回 None，交由旧矢量图标兜底）。"""
    p = BRAND_PNG / name
    try:
        return Image.open(p).convert("RGBA") if p.exists() else None
    except Exception:
        return None


def _tint(img, rgb, alpha=255):
    """用图像 alpha 当遮罩给单色 logo 上色（保留抗锯齿）。"""
    out = Image.new("RGBA", img.size, (*rgb, 0))
    a = img.split()[3]
    if alpha < 255:
        a = a.point(lambda v: int(v * alpha / 255))
    out.putalpha(a)
    return out


def _draw_icon_fallback(state, dark, pulse):
    """旧矢量图标：仅在品牌资源缺失时使用。"""
    fg = {
        "recording": (255, 122, 26),
        "disconnected": (139, 151, 168) if dark else (91, 120, 150),
        "idle": (230, 237, 243) if dark else (18, 60, 99),
    }[state]
    a = 178 if state == "disconnected" else 255
    if state == "recording":
        a = int(a * pulse)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rgba = (*fg, a)
    d.rounded_rectangle([14, 4, 50, 60], radius=16, outline=rgba, width=5)
    d.rounded_rectangle([30.2, 5, 33.8, 14], radius=1.8, fill=rgba)
    d.ellipse([28.2, 15.2, 35.8, 22], fill=rgba)
    for x0, y0, y1 in [(23.2, 34, 44), (29.4, 28, 47.5), (35.6, 32.5, 46)]:
        d.rounded_rectangle([x0, y0, x0 + 5, y1], radius=2.5, fill=rgba)
    if state == "disconnected":
        d.line([16, 56, 48, 10], fill=rgba, width=6)
    return img.resize((32, 32), Image.Resampling.LANCZOS)


def draw_icon(state, dark, pulse=1.0):
    """托盘图标：空闲=品牌彩色徽章；录音=橙色 logo + 呼吸；断连=灰 logo + 斜杠。"""
    if state == "idle":
        badge = _brand_img("logo-badge-64.png")
        if badge is not None:
            return badge.resize((32, 32), Image.Resampling.LANCZOS)
    mono = _brand_img("logo-mono-64.png")
    if mono is not None:
        if state == "recording":
            img = _tint(mono, (255, 122, 26), int(255 * pulse))
        else:
            col = (139, 151, 168) if dark else (91, 120, 150)
            img = _tint(mono, col, 178)
            d = ImageDraw.Draw(img)
            d.line([16, 56, 48, 10], fill=(*col, 178), width=6)   # 斜杠=形状通道
        return img.resize((32, 32), Image.Resampling.LANCZOS)
    return _draw_icon_fallback(state, dark, pulse)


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
        if APP_ICON.exists():
            try:
                self.root.iconbitmap(str(APP_ICON))
            except Exception:
                pass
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


# ===================== pywebview 主窗（M4，DESIGN.md §10） =====================
APP_VERSION = "0.6.11"


class WebApi(WebApiExtMixin, OnboardingApi):
    """暴露给前端的 js_api：状态查询 + 配置读写（运行在 pywebview 的调用线程）。

    两个混入类提供：
      - WebApiExtMixin（tools/webapi_ext.py）：手势参数热更新、录音统计
      - OnboardingApi（tools/onboarding.py）：环境体检、通信闪避修复、诊断信息
    """

    def __init__(self, app, tray, cfg):
        self.app = app
        self.tray = tray
        self.cfg = cfg

    def _onboarding_runtime(self):
        """供引导页判断主程序真实状态（非独立预览）。"""
        lp = self.app.loop
        pt = getattr(self.app, "pipeline_thread", None)
        return {
            "state": self.tray.state,
            "decoder": self.app.decoder is not None,
            "player": self.app.player is not None,
            "ime": self.cfg.get("ime", "wetype"),
            "mic": self._mic_tester().poll(),
            # 管线健康：线程死了/事件循环停了时按键无法调度（toggle 静默失效）
            "pipe_alive": pt is None or pt.is_alive(),
            "loop_ok": lp is not None and not lp.is_closed() and lp.is_running(),
        }

    def mic_test_poll(self):
        """回采快照 + 鼠标/语音键状态（引导页三项检查用）。"""
        r = self._mic_tester().poll()
        r["recording"] = self.app.state == "recording"
        r["mouse_ok"] = self.tray.state in ("idle", "recording")
        lk = getattr(self.app, "last_key", None)
        if lk:
            r["last_key"] = {0xC9: "翻译键", 0xCB: "语音键", 0xCC: "语音键"}.get(
                lk[0], f"按键 0x{lk[0]:02X}")
            r["key_age"] = round(time.time() - lk[1], 1)
        return r

    def audio_devices(self):
        """引导页「选择语音设备」：列出可播放的 CABLE 设备与当前选择。"""
        return {
            "ok": True,
            "devices": list_cable_devices(),
            "current": self.cfg.get("out_device") or OUT_DEVICE_NAME,
            "rec": "CABLE Output",     # 微信输入法需要手动指向这个录制侧
        }

    def select_audio_device(self, name):
        """切换语音写入的播放设备，写入 config 并热切换 Player。"""
        name = str(name or "").strip()
        if not any(d["name"] == name for d in list_cable_devices()):
            return {"ok": False, "error": "设备不存在或已移除"}
        if self.app.player and self.app.player.active:
            return {"ok": False, "error": "正在录音，请先停止再切换"}
        self.cfg["out_device"] = name
        if not save_config(self.cfg):
            return {"ok": False, "error": "保存 config.json 失败"}
        if self.app.player:
            self.app.player.set_device(name)
        return {"ok": True, "current": name}

    def mouse_info(self):
        """引导页「连接语音鼠标」的设备卡：名称/地址/连接状态。"""
        st = self.tray.state
        return {
            "ok": True,
            "name": "小米小爱鼠标",
            "addr": "FC:14:99:E5:40:3C",
            "state": st,
            "connected": st in ("idle", "recording"),
        }

    def key_probe_start(self):
        """开始等待控制按键（15 秒窗口）：期间按键只记录、不触发录音/手势。"""
        self.app.start_key_probe()
        return {"ok": True}

    def set_guide_step(self, step):
        """记录当前引导步骤：只有 mouse 步允许按键探测拦截。"""
        s = str(step or "")
        if s != self.app.guide_step:
            self.app.guide_step = s
            log(f"引导步骤：{s or '-'}")
        return {"ok": True}

    def mic_test_start(self):
        log("麦克风实测开始")
        return OnboardingApi.mic_test_start(self)

    def key_probe_poll(self):
        return self.app.key_probe_poll()

    def key_probe_stop(self):
        self.app.stop_key_probe()
        return {"ok": True}

    def get_status(self):
        a = self.app
        return {
            "state": self.tray.state,               # connecting/idle/recording/disconnected
            "gesture": a.gesture is not None,       # 手势引擎是否在跑
            "gesture_enabled": bool((a.gesture_cfg or {}).get("enabled", True)),
            "decoder": a.decoder is not None,
            "player": a.player is not None,
            "frames": a.total_frames,
            "version": APP_VERSION,
        }

    def get_config(self):
        return self.cfg

    def set_setting(self, key, value):
        if key == "gain":
            try:
                value = max(1.0, min(10.0, float(value)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "增益必须是数字"}
            self.cfg["gain"] = value
            if self.app.player:
                self.app.player.gain = value
                self.app.player.cur_gain = value
        elif key == "theme":
            value = str(value).lower()
            if value not in ("auto", "light", "dark"):
                return {"ok": False, "error": "外观只能是 auto/light/dark"}
            self.cfg["theme"] = value
        elif key == "autostart":
            value = bool(value)
            self.cfg["autostart"] = value
            if not sync_autostart(value):
                return {"ok": False, "error": "写注册表 Run 键失败"}
        elif key == "onboarded":
            value = bool(value)
            self.cfg["onboarded"] = value
        else:
            return {"ok": False, "error": f"未知设置项：{key}"}
        if not save_config(self.cfg):
            return {"ok": False, "error": "保存 config.json 失败"}
        return {"ok": True, "value": value}

    def set_gesture(self, key, value):
        """改手势动作表：校验 → 写 config → 热更新引擎（无需重启）。"""
        import gesture as g
        allowed = ("enabled", "tap", "up", "down", "left", "right")
        if key not in allowed:
            return {"ok": False, "error": f"未知手势项：{key}"}
        if key == "enabled":
            value = bool(value)
        else:
            value = str(value).strip()
            if value in ("none", "无", "key:none"):
                value = "none"
            elif not value.startswith("key:"):
                return {"ok": False, "error": "动作需以 key: 开头，如 key:Ctrl+Z"}
            else:
                parts = [p.strip() for p in value[4:].split("+") if p.strip()]
                if not parts:
                    return {"ok": False, "error": "动作为空"}
                bad = [p for p in parts if p.lower() not in g.VK]
                if bad:
                    return {"ok": False, "error": "未知按键名：" + "、".join(bad)}
        gcfg = self.cfg.setdefault("gesture", dict(DEFAULT_CONFIG["gesture"]))
        gcfg[key] = value
        if self.app.gesture:
            self.app.gesture.cfg[key] = value   # 引擎持独立副本，需同步热更新
        if not save_config(self.cfg):
            return {"ok": False, "error": "保存 config.json 失败"}
        return {"ok": True, "value": value}

    def check_update(self):
        return f"当前版本 v{APP_VERSION}（本地开发版，暂无更新源）"

    def quit(self):
        self.tray.request_stop()


class WebViewWindow:
    """M4 主窗：pywebview(WebView2) 三页界面。点 X = 隐藏到托盘；退出走托盘菜单。"""

    def __init__(self, tray, api):
        import webview
        self.tray = tray
        self._really_quit = False
        self.win = webview.create_window(
            APP_NAME,
            url=str(HERE / "ui_main.html"),
            js_api=api,
            width=1024, height=700, min_size=(900, 600),
            resizable=True,
        )
        # 关闭事件：真正退出时放行，否则取消关闭并隐藏到托盘
        self.win.events.closing += self._on_closing

    def _on_closing(self):
        if not self._really_quit:
            try:
                self.win.hide()
            except Exception:
                pass
            return False      # 取消关闭
        return True

    def _cmd_loop(self):
        """托盘命令 → 窗口（show=唤出，guide=切到引导页，quit=真正销毁退出）。"""
        while not getattr(self, "_dead", False):
            try:
                cmd = self.tray.cmdq.get(timeout=0.3)
            except queue.Empty:
                continue
            if cmd == "show":
                try:
                    self.win.show()
                except Exception:
                    pass
            elif cmd == "guide":
                # 主窗内的第 4 页：唤出窗口后切页（pywebview 隐藏窗 show() 不可靠，
                # 统一走已有主窗，避免独立体检窗的兼容性问题）
                try:
                    self.win.show()
                    self.win.evaluate_js(
                        "window.showPage && window.showPage('guide')")
                except Exception:
                    pass
            elif cmd == "quit":
                self._really_quit = True
                try:
                    self.win.destroy()
                except Exception:
                    pass
                return

    def run(self):
        threading.Thread(target=self._cmd_loop, daemon=True).start()
        import webview
        try:
            webview.start(icon=str(APP_ICON) if APP_ICON.exists() else None)
        finally:
            self._dead = True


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
        self.last_key = None        # (键码, 时间)：供引导页麦克风实测做诊断
        self.guide_step = ""        # 引导页当前步骤：只有 mouse 步才允许拦截按键
        self.loop = None
        self.send = None
        self.total_frames = 0
        self.alt_held = False
        self.d0_retries = 0
        self.tray = tray
        self.mute_guard = MuteGuard(self)
        self.gesture = None          # GestureEngine，main() 里回填
        self.gesture_cfg = {}        # config.json 的 gesture 段
        self.last_recording = None   # 上一轮录音统计 {"frames","peak"}，连接页展示
        self._probe = None           # 引导页「等待控制按键」的探测窗口

    def start_key_probe(self):
        """开启 15 秒按键探测：期间吞掉所有按键动作，只记录按了什么。"""
        self._probe = {"t0": time.time(), "keys": []}

    def key_probe_poll(self):
        p = self._probe
        if not p:
            return {"ok": False, "received": False, "keys": [], "elapsed": 0}
        elapsed = time.time() - p["t0"]
        if elapsed > 15 and not p.get("done"):
            self._probe = None
            return {"ok": False, "received": False, "keys": [], "elapsed": round(elapsed, 1)}
        return {"ok": True, "received": len(p["keys"]) > 0,
                "keys": list(p["keys"]), "elapsed": round(elapsed, 1)}

    def _probe_active(self):
        p = self._probe
        if not p or p.get("done"):
            return None
        if time.time() - p["t0"] > 15:
            self._probe = None
            return None
        return p

    def stop_key_probe(self):
        self._probe = None

    def _tray(self, state):
        if self.tray:
            self.tray.set_state(state)

    def on_key(self, key_id, st):
        if st != 1:
            return
        self.last_key = (key_id, time.time())
        probe = self._probe_active()
        if probe is not None and self.guide_step == "mouse":
            # 只在「连接语音鼠标」这一步拦截，其他步骤绝不吞按键
            label = {0xC9: "翻译键", 0xCB: "语音键", 0xCC: "语音键"}.get(
                key_id, f"按键 0x{key_id:02X}")
            if label not in probe["keys"]:
                probe["keys"].append(label)
            probe["done"] = True
            log(f"探测收到 {label}")
            return
        if probe is not None:
            # 已离开该步骤：探测状态作废，正常处理按键
            self._probe = None
        if key_id == 0xC9:               # 翻译键 → 四向手势窗
            if self.gesture and self.gesture_cfg.get("enabled", True):
                self.gesture.open_window()
            return
        if key_id not in VOICE_KEYS:
            log(f"其他按键 0x{key_id:02X}（忽略）")
            return
        now = time.time()
        if now - self.last_press < DEBOUNCE:
            log(f"语音键防抖忽略（{now - self.last_press:.2f}s）")
            return
        self.last_press = now
        log(f"语音键 0x{key_id:02X} → toggle（state={self.state}）")
        self.toggle()

    def toggle(self):
        lp = self.loop
        how = ("None" if lp is None else
               "closed" if lp.is_closed() else
               "running" if lp.is_running() else "stopped")
        if lp is None or lp.is_closed() or not lp.is_running():
            # 管线中断/重连期间事件循环不可用：记录下来，避免"按键没反应"无从查起
            log(f"toggle 无法调度：事件循环 {how}（管线可能在重连）")
            return
        try:
            asyncio.run_coroutine_threadsafe(self._toggle_safe(), lp)
        except Exception:
            log("toggle 调度失败：\n" + traceback.format_exc())

    async def _toggle_safe(self):
        log(f"toggle 协程开始（state={self.state}）")
        try:
            await self._toggle_async()
        except Exception:
            log("toggle 异常：\n" + traceback.format_exc())

    async def _toggle_async(self):
        if self.state == "idle":
            # 冷却：0xD1 后设备要处理识别结果，太快再启动会被忽略
            gap = time.time() - self.last_stop
            if COOLDOWN - gap > 0.05:   # 留 50ms 容差，避免边界上误吞按键
                log(f"冷却中（还剩 {COOLDOWN - gap:.1f}s），忽略这次按键")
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
                    log(f"开始录音（第 {attempt + 1} 次启动成功，已按住 Ctrl+Win）")
                    return
                if attempt < RETRY - 1:
                    log(f"设备未推流，重试 {attempt + 1}/{RETRY - 1}")
                    await self.send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
                    await asyncio.sleep(0.3)
            log("多次尝试均无音频，停止本轮（建议唤醒/重启鼠标）")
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
            self.last_recording = {"frames": self.player.frames_in,
                                   "peak": int(self.player.peak)}
            self.player.stop()
            self.last_stop = time.time()
            self._tray("idle")
            log(f"停止录音（本轮 {self.player.frames_in} 帧，峰值 {self.player.peak}）")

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
    try:
        await _run_connected(app, dev, wr, nt)
    finally:
        # 连接后到退出的任何一步失败（含 BaseException）都必须释放资源，
        # 否则解码子进程残留、事件循环状态错乱（0.6.5 现场：子进程活着但线程没了）
        try:
            if app.state == "recording" and app.send:
                await app.send(build(0xD1))
        except BaseException:
            pass
        try:
            if app.player:
                app.player.stop()
        except BaseException:
            pass
        try:
            if app.decoder:
                app.decoder.close()
        except BaseException:
            pass
        try:
            dev.close()
        except BaseException:
            pass
        log("管线清理完成")


async def _run_connected(app, dev, wr, nt):
    """连接建立后的完整生命周期：初始化 → 注册通知 → 主循环。

    异常统一由 run() 的 finally 清理，这里不再各自收口。
    """
    async def send(frame):
        w = DataWriter()
        w.write_bytes(frame)
        return await wr.write_value_with_result_async(w.detach_buffer())

    app.loop = asyncio.get_running_loop()
    app.send = send

    print("  启动解码器与播放器…", flush=True)
    app.decoder = DecoderService()
    app.player = Player(device_name=(getattr(app, "cfg", {}) or {}).get(
        "out_device") or OUT_DEVICE_NAME)

    def on_notify(sender, ev):
        # WinRT 回调里的异常会被静默吞掉，这里统一捕获写日志，
        # 否则 toggle 调度失败这类问题在窗口版完全无从查起
        try:
            p = bytes(ev.characteristic_value)
        except Exception:
            p = bytes(memoryview(ev.characteristic_value))
        try:
            if len(p) == 50 and len(p) > 9 and p[8] == 0xD0:
                app.on_audio(p[9:-1])
            elif p[:3] == b"\xfe\xdc\xba" and len(p) >= 9:
                op = int.from_bytes(p[3:5], "big") & 0xFF
                if op == 0x40 and len(p) >= 11:
                    body = p[7:-1]
                    if len(body) >= 3:
                        app.on_key(body[1], body[2])
                elif op == 0x0E:
                    log("设备上报：说完了")
        except Exception:
            log("通知回调异常：\n" + traceback.format_exc())

    await nt.write_client_characteristic_configuration_descriptor_async(
        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY)
    nt.add_value_changed(on_notify)

    await send(build(0x02, (0xFFFFFFFF).to_bytes(4, "big")))
    await asyncio.sleep(1.0)
    app._tray("idle")
    log(f"管线就绪（loop id={id(app.loop)}）")

    while True:
        await asyncio.sleep(0.5)
        if app.tray and app.tray._stop.is_set():
            log("收到托盘退出指令，清理中…")
            break
        if app.state == "recording" and time.time() - app.last_frame > IDLE_TIMEOUT:
            # 设备端 VAD 判定"说完"后会停止推流——这不是会话结束，
            # 重发 0xD0 把流拉起来，录音状态与 Ctrl+Win 保持不变
            if app.d0_retries >= D0_MAX_RETRIES:
                log("续流多次失败，自动停止")
                app.toggle()
                continue
            app.d0_retries += 1
            log(f"设备停推（VAD），重发 0xD0 续流 {app.d0_retries}/{D0_MAX_RETRIES}")
            try:
                await app.send(build(0xD0, b"\x01"))
            except Exception:
                pass
            app.last_frame = time.time()  # 给设备 2.5s 响应窗口


def _init_console():
    """控制台版本统一 UTF-8，避免 ✓/✗ 在 GBK 终端里抛 UnicodeEncodeError。
    打包为窗口版时 stdout/stderr 为 None，直接跳过。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _single_instance():
    """打包版只允许一个实例：避免两个副本抢同一个蓝牙连接，
    导致新窗口被旧实例挡住、看起来像"打开还是旧软件"。"""
    if not getattr(sys, "frozen", False):
        return True
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW(None, False, "Local\\XiaoAiVoiceInput")
    if k32.GetLastError() == 183:       # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            None,
            "小爱语音输入已经在运行。\n\n"
            "请先在系统托盘右键旧图标选择「退出」，再重新打开。\n"
            "如果看不到窗口，可能是之前解压的旧副本还在后台运行。",
            APP_NAME, 0x40)
        return False
    return True


def main():
    _init_console()
    if not _single_instance():
        return 0
    cfg = load_config()
    if not PY32.exists():
        print(f"缺少 32 位 Python: {PY32}")
        return 1
    # 进程级 AppUserModelID：让任务栏按本应用聚合，并使用窗口图标
    # （不设的话任务栏会显示 python.exe 的图标）
    try:
        __import__("ctypes").windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "XiaoAi.VoiceInput.App")
    except Exception:
        pass
    print(f"  {APP_NAME} 启动", flush=True)
    print("  触发方式: Ctrl+Win 微信输入法", flush=True)
    sync_autostart(cfg.get("autostart", False))   # 与 config.json 保持一致

    tray = Tray(None, cfg)   # app 还没建；Tray 仅持引用，下面回填
    app = App(tray)
    app.cfg = cfg            # Player 启动时读取 out_device
    tray.app = app

    # 四向手势引擎（翻译键 0xC9 → 手势窗 → 动作表注入）
    app.gesture_cfg = cfg.get("gesture") or dict(DEFAULT_CONFIG["gesture"])
    if app.gesture_cfg.get("enabled", True):
        try:
            import gesture as _gesture
            app.gesture = _gesture.GestureEngine(config=app.gesture_cfg)
            app.gesture.start()
            print("  手势引擎已启动（翻译键按住+移动 → 四向动作）",
                  flush=True)
        except Exception as e:
            app.gesture = None
            print(f"⚠ 手势引擎启动失败（翻译键手势不可用）: {e}",
                  flush=True)

    # 托盘线程（BLE 连接期间就能看到"连接中"状态）
    threading.Thread(target=tray.run, daemon=True).start()
    # 录音期间解除通信闪避静音
    threading.Thread(target=app.mute_guard.run, daemon=True).start()

    # BLE/音频管线 → 后台线程（主线程留给 tkinter）
    def _pipeline():
        # 外层重连：断连/连接失败 → 清理状态 → 等 3s 重来，直到托盘退出
        # 最外层兜底：任何 BaseException（CancelledError 等）都不允许无声
        # 杀死线程——线程一死，事件循环停转，按键 toggle 静默失效，
        # 表现为「按语音键完全没反应」（0.6.5 现场：线程消失且无任何日志）
        attempt = 0
        try:
            while not tray._stop.is_set():
                try:
                    asyncio.run(run(app))
                    attempt = 0              # 正常结束（理论上只有退出时到这）
                except KeyboardInterrupt:
                    break
                except Exception as e:
                    log(f"管线中断 {type(e).__name__}: {e}")
                    log(traceback.format_exc())
                except BaseException as e:
                    log(f"管线线程异常 {type(e).__name__}: {e}")
                    log(traceback.format_exc())
                if tray._stop.is_set():
                    break
                attempt += 1
                tray.set_state("disconnected")
                # 断连时可能停在录音态：复位，避免重连后状态错乱
                app.state = "idle"
                app.alt_held = False
                wait = min(3 * attempt, 15)
                log(f"{wait}s 后重连（第 {attempt} 次）…")
                for _ in range(wait * 2):
                    if tray._stop.is_set():
                        return
                    time.sleep(0.5)
        except BaseException:
            log("管线线程退出：\n" + traceback.format_exc())
            try:
                tray.set_state("disconnected")
            except Exception:
                pass

    pt = threading.Thread(target=_pipeline, daemon=True)
    pt.start()
    app.pipeline_thread = pt          # 引导页体检查线程存活（pipe_alive）

    # 主窗口（主线程）：优先 pywebview 三页界面，不可用则回退 tkinter
    try:
        api = WebApi(app, tray, cfg)
        win = WebViewWindow(tray, api)
    except Exception as e:
        print(f"⚠ pywebview 主窗不可用（{e}），回退 tkinter 主窗", flush=True)
        win = MainWindow(tray, cfg)
    win.run()   # 阻塞到窗口销毁（退出按钮/菜单"退出"）

    # 清理：等管线收尾（0.5s 轮询内会看到 _stop 并 break）
    tray._stop.set()
    pt.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
