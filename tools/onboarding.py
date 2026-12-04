"""环境体检逻辑（M4.5，DESIGN.md §9 / §10.3）。

分层：
  - 纯函数：check_* / run_checks / apply_ducking_fix / build_diagnostics，可直接单测
  - OnboardingApi：js_api mixin，前端调用入口；主窗集成时覆写 _onboarding_runtime

自动化边界（§10.3）：
  - 通信闪避：可一键写注册表修复（UserDuckingPreference=3）
  - CABLE / 默认录音设备 / 微信输入法：只检测、只引导，不做静默全局改动
  - 麦克风实测：本期占位，后续实现 CABLE 回采
"""
import ctypes
import datetime
import os
import platform
import sys
import threading
import time
import winreg
from ctypes import wintypes

# HKCU\Software\Microsoft\Multimedia\Audio\UserDuckingPreference
# 0=静音其他声音 1=降低 80% 2=降低 50% 3=不做任何操作（即关闭通信闪避）
DUCK_KEY = r"Software\Microsoft\Multimedia\Audio"
DUCK_VALUE = "UserDuckingPreference"
DUCK_OFF = 3

CABLE_PLAY = "CABLE In 16ch"     # 播放侧：我们把语音写进这里
CABLE_REC = "CABLE Output"       # 录制侧：微信输入法从这里取麦克风
CABLE_URL = "https://vb-audio.com/Cable/"
WETYPE_URL = "https://z.weixin.qq.com/"
# 微信输入法常见安装位置（覆盖按用户安装与按机器安装两种方式）
WETYPE_PATHS = (
    r"%LOCALAPPDATA%\Tencent\WeType",
    r"%LOCALAPPDATA%\Programs\WeType",
    r"%ProgramFiles%\Tencent\WeType",
    r"%ProgramFiles(x86)%\Tencent\WeType",
)

DUCK_TEXT = {
    0: "静音其他声音",
    1: "其他声音降低 80%",
    2: "其他声音降低 50%",
    3: "不压低其他声音",
}

STATE_TEXT = {
    "idle": "已连接（待机）",
    "recording": "已连接（录音中）",
    "connecting": "连接中…",
    "disconnected": "未连接",
}


def _item(tag, key, name, status, detail,
          action=None, action_label=None, url=None, preview=False):
    """统一体检项结构：status 只取 ok / warn / fail（颜色+形状双通道）。

    preview=True 表示「独立预览缺少主程序状态，无法判断」，前端会显示
    「预览模式」而不是「待处理」，避免被误认为真的异常。
    """
    return {
        "tag": tag,             # 左侧两字图标（等宽字体）
        "id": key,
        "name": name,
        "status": status,       # ok / warn / fail
        "detail": detail,
        "preview": preview,
        "action": action,       # fix_ducking / link / guide / test_mic / None
        "action_label": action_label,
        "url": url,
    }


# ===================== 真实检测 =====================
def read_ducking():
    """读 UserDuckingPreference；键或值不存在返回 None（系统默认会压低）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, DUCK_KEY) as k:
            return int(winreg.QueryValueEx(k, DUCK_VALUE)[0])
    except OSError:
        return None


def apply_ducking_fix():
    """写入 UserDuckingPreference=3，关闭通信闪避（用户点按钮即授权）。"""
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, DUCK_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, DUCK_VALUE, 0, winreg.REG_DWORD, DUCK_OFF)
        return {"ok": True, "value": DUCK_OFF, "message": "已关闭通信闪避"}
    except OSError as e:
        return {"ok": False, "error": f"写注册表失败：{e}"}


def list_devices():
    """用 sounddevice 枚举音频设备；失败返回空列表，不影响其他体检项。"""
    try:
        import sounddevice as sd
        return list(sd.query_devices())
    except Exception:
        return []


def _has_cable_output(devices):
    """是否存在可播放的 CABLE In 16ch（至少 2 声道）。"""
    for d in devices:
        if (CABLE_PLAY.lower() in str(d.get("name", "")).lower()
                and int(d.get("max_output_channels", 0)) >= 2):
            return True
    return False


def check_cable(devices=None):
    devs = list_devices() if devices is None else devices
    names = [str(d.get("name", "")) for d in devs]
    has_play = any(CABLE_PLAY.lower() in n.lower() for n in names)
    has_rec = any(CABLE_REC.lower() in n.lower() for n in names)
    if has_play and has_rec:
        return _item("AU", "cable", "CABLE 虚拟声卡", "ok",
                     f"{CABLE_PLAY} 与 {CABLE_REC} 均已就绪",
                     "link", "获取 VB-Cable", CABLE_URL)
    if has_play or has_rec:
        missing = CABLE_REC if has_play else CABLE_PLAY
        return _item("AU", "cable", "CABLE 虚拟声卡", "warn",
                     f"只找到一端，缺少 {missing}（重装 VB-Cable 后重启）",
                     "link", "获取 VB-Cable", CABLE_URL)
    return _item("AU", "cable", "CABLE 虚拟声卡", "fail",
                 "未找到 CABLE 设备，请先安装 VB-Audio Virtual Cable",
                 "link", "获取 VB-Cable", CABLE_URL)


def check_ducking():
    val = read_ducking()
    if val == DUCK_OFF:
        return _item("DK", "ducking", "通信闪避", "ok",
                     "已关闭：录音时不会压低音乐/视频声音")
    if val is None:
        cur = "未设置（系统默认会压低）"
    else:
        cur = DUCK_TEXT.get(val, f"未知取值 {val}")
    return _item("DK", "ducking", "通信闪避", "warn",
                 f"当前：{cur}，录音时其他应用声音会被压低",
                 "fix_ducking", "一键修复")


def check_mouse(runtime=None):
    """鼠标 BLE：不主动连设备，只用主程序上报的状态（预览模式给 warn）。"""
    state = (runtime or {}).get("state")
    if not state:
        return _item("BT", "mouse", "鼠标 BLE", "warn",
                     "独立预览模式：未接入主程序，无法判断连接状态",
                     preview=True)
    if state in ("idle", "recording"):
        return _item("BT", "mouse", "鼠标 BLE", "ok", STATE_TEXT[state])
    if state == "connecting":
        return _item("BT", "mouse", "鼠标 BLE", "warn",
                     "连接中… 动一下鼠标唤醒设备")
    return _item("BT", "mouse", "鼠标 BLE", "warn",
                 "未连接：动一下鼠标唤醒，稍等会自动重连")


def check_pipeline(runtime=None, devices=None):
    """解码服务 + 音频输出（CABLE 播放侧）是否就绪。"""
    devs = list_devices() if devices is None else devices
    audio_ok = _has_cable_output(devs)
    if runtime is None:
        return _item("DC", "pipeline", "解码服务与音频输出", "warn",
                     "独立预览模式：解码服务状态未知；CABLE 播放侧"
                     + ("可用" if audio_ok else "不可用"),
                     preview=True)
    missing = []
    if not runtime.get("decoder"):
        missing.append("解码服务未运行")
    if not runtime.get("player"):
        missing.append("播放器未启动")
    if not runtime.get("pipe_alive", True):
        missing.append("管线线程已退出（按键将无响应，等待自动重连）")
    if not runtime.get("loop_ok", True):
        missing.append("事件循环未运行（按键暂不可用，管线重连中）")
    if not audio_ok:
        missing.append("CABLE 播放设备不可用")
    if not missing:
        return _item("DC", "pipeline", "解码服务与音频输出", "ok",
                     "解码服务运行中，CABLE 播放侧可用")
    status = "fail" if (not runtime.get("decoder")
                        and not runtime.get("player")) else "warn"
    return _item("DC", "pipeline", "解码服务与音频输出", status,
                 "；".join(missing))


# ===================== 微信输入法检测 =====================
_IME_CACHE = {"at": 0.0, "value": None}


def _process_names():
    """枚举当前进程名（小写），失败返回空集合。

    用 Toolhelp32 快照而不是 tasklist：无控制台闪窗，几毫秒完成。
    """
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_char * 260)]

    names = set()
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)   # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return names
    try:
        e = PROCESSENTRY32()
        e.dwSize = ctypes.sizeof(PROCESSENTRY32)
        ok = k32.Process32First(snap, ctypes.byref(e))
        while ok:
            names.add(e.szExeFile.decode("mbcs", "ignore").lower())
            ok = k32.Process32Next(snap, ctypes.byref(e))
    except OSError:
        pass
    finally:
        k32.CloseHandle(snap)
    return names


def _wetype_installed():
    return any(os.path.isdir(os.path.expandvars(p)) for p in WETYPE_PATHS)


def ime_info(force=False):
    """检测微信输入法：安装目录 + 运行进程（20 秒缓存，避免每步都扫盘）。"""
    now = time.time()
    if not force and _IME_CACHE["value"] and now - _IME_CACHE["at"] < 20:
        return _IME_CACHE["value"]
    procs = _process_names()
    value = {
        "installed": _wetype_installed(),
        # WeType 常驻一组进程：wetype_server / wetype_service / wetype_renderer
        "running": any(p.startswith("wetype") for p in procs),
    }
    _IME_CACHE.update(at=now, value=value)
    return value


def check_ime(runtime=None):
    """微信输入法：真实检测安装 + 进程运行；热键由本应用配置保证（Ctrl+Win）。"""
    cfg_ime = (runtime or {}).get("ime", "wetype")
    info = ime_info()
    if cfg_ime != "wetype":
        return _item("IM", "ime", "输入法", "warn",
                     f"输入法配置为「{cfg_ime}」，本页按微信输入法检测",
                     "guide", "查看步骤")
    if info["installed"] and info["running"]:
        return _item("IM", "ime", "微信输入法", "ok",
                     "已检测到微信输入法（进程运行中），语音热键 Ctrl+Win 与本应用一致")
    if info["installed"]:
        return _item("IM", "ime", "微信输入法", "warn",
                     "已安装但进程未运行：切到微信输入法（或重启输入法）后再检测")
    return _item("IM", "ime", "微信输入法", "fail",
                 "未检测到微信输入法安装；装好后重新检测，或改用其他输入法",
                 "link", "获取微信输入法", WETYPE_URL)


# ===================== 麦克风实测（CABLE Output 回采） =====================
class MicTester:
    """打开 CABLE Output 录制侧做回采。

    真实验证链路：鼠标麦克风 → 解码 → 写入 CABLE In → CABLE Output 应能读到声音。
    用户按住鼠标语音键说话期间，这里能读到电平即证明整条链路通。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._stream = None
        self._peak = 0.0
        self._level = 0.0
        self._voiced = 0
        self._started = 0.0
        self._error = None

    def _find_device(self):
        try:
            import sounddevice as sd
            for i, d in enumerate(sd.query_devices()):
                if (CABLE_REC.lower() in str(d.get("name", "")).lower()
                        and int(d.get("max_input_channels", 0)) >= 1):
                    return i, d
        except Exception as e:
            self._error = f"枚举音频设备失败：{e}"
        return None, None

    def start(self):
        self.stop()
        with self._lock:
            self._peak = 0.0
            self._level = 0.0
            self._voiced = 0
            self._error = None
        idx, dev = self._find_device()
        if idx is None:
            self._error = self._error or f"未找到 {CABLE_REC} 录制设备"
            return {"ok": False, "error": self._error}
        try:
            import sounddevice as sd
            rate = int(dev.get("default_samplerate") or 48000)
            ch = min(2, int(dev.get("max_input_channels") or 1))
            self._stream = sd.InputStream(
                device=idx, channels=ch, samplerate=rate, dtype="float32",
                blocksize=512, callback=self._cb)
            self._stream.start()
            self._started = time.time()
            return {"ok": True, "device": str(dev.get("name", "")), "rate": rate}
        except Exception as e:
            self._error = f"打开 {CABLE_REC} 失败：{e}"
            self._stream = None
            return {"ok": False, "error": self._error}

    def _cb(self, indata, frames, time_info, status):
        try:
            p = float(abs(indata).max()) if getattr(indata, "size", 0) else 0.0
        except Exception:
            p = 0.0
        with self._lock:
            self._level = max(self._level * 0.72, p)   # 平滑衰减，UI 不抖
            if p > self._peak:
                self._peak = p
            if p >= 0.03:                              # 约 -30 dBFS 视为有声
                self._voiced += 1

    def poll(self):
        with self._lock:
            level, peak, voiced = self._level, self._peak, self._voiced
        elapsed = time.time() - self._started if self._started else 0.0
        return {
            "ok": True,
            "active": self._stream is not None,
            "level": round(min(1.0, level * 4), 3),   # 放大给 UI 显示
            "peak": round(peak, 3),
            "voiced": voiced,
            "elapsed": round(elapsed, 1),
            "passed": peak >= 0.05 or voiced >= 5,
            "error": self._error,
        }

    def stop(self):
        s, self._stream = self._stream, None
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        return {"ok": True}


def list_cable_devices():
    """列出可播放的 CABLE 语音设备（已去重），供引导页选择语音写入目标。

    同一台虚拟设备会在 MME / DirectSound / WASAPI 下重复出现，
    这里按设备名主体去重，每台只保留一次；本机通常是
    「CABLE In 16ch」与「CABLE Input」两条，选择其一即可。
    """
    try:
        import sounddevice as sd
        devs = list(sd.query_devices())
    except Exception:
        return []

    out, seen = [], set()
    for i, d in enumerate(devs):
        name = str(d.get("name", ""))
        low = name.lower()
        outs = int(d.get("max_output_channels", 0))
        if "cable" not in low or outs < 2:
            continue
        key = low.split("(")[0].strip()      # 去掉驱动后缀，按主体名称去重
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "idx": i, "name": name,
            "in": int(d.get("max_input_channels", 0)),
            "out": outs,
            "rate": int(d.get("default_samplerate") or 0),
            "role": "play",
        })
    # 16 声道版本更适合做语音写入，排在前面
    out.sort(key=lambda x: 0 if "16ch" in x["name"].lower() else 1)
    return out


def check_mic(runtime=None):
    """麦克风实测：由回采结果判定（未开始时给出操作提示）。"""
    if runtime is None:
        return _item("MC", "mic", "麦克风实测", "warn",
                     "独立预览模式：需在主程序里回采 CABLE Output", preview=True)
    m = runtime.get("mic") or {}
    if m.get("error") and not m.get("active"):
        return _item("MC", "mic", "麦克风实测", "fail", m["error"],
                     "test_mic", "重新开始实测")
    if m.get("passed"):
        return _item("MC", "mic", "麦克风实测", "ok",
                     f"已收到说话声（峰值 {int((m.get('peak') or 0) * 100)}%），整条链路有声")
    if not m.get("active"):
        return _item("MC", "mic", "麦克风实测", "warn",
                     f"点「开始实测」后按住鼠标语音键说一句话", "test_mic", "开始实测")
    return _item("MC", "mic", "麦克风实测", "warn",
                 f"正在等声音…（已等 {m.get('elapsed', 0)} 秒）按住鼠标语音键说话")


def run_checks(runtime=None, devices=None):
    """执行全部体检，返回有序列表；runtime 为 None 表示独立预览。"""
    devs = list_devices() if devices is None else devices
    return [
        check_cable(devs),
        check_ducking(),
        check_mouse(runtime),
        check_pipeline(runtime, devs),
        check_ime(runtime),
        check_mic(runtime),
    ]


# ===================== 诊断文本 =====================
def build_diagnostics(runtime=None):
    """拼装可一键复制的诊断信息（系统、设备列表、各体检项状态）。"""
    devs = list_devices()
    lines = [
        "小爱语音输入 · 环境诊断",
        "时间：" + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "系统：" + platform.platform(),
        "Python：" + sys.version.split()[0] + f" ({platform.architecture()[0]})",
        f"通信闪避 UserDuckingPreference：{read_ducking()}"
        f"（{DUCK_OFF}=关闭；未设置=系统默认压低）",
        "",
        "体检结果：",
    ]
    for c in run_checks(runtime, devs):
        lines.append(f"  [{c['status'].upper()}] {c['name']}：{c['detail']}")
    lines += ["", f"音频设备（共 {len(devs)} 个）："]
    if not devs:
        lines.append("  （sounddevice 枚举失败或没有设备）")
    for i, d in enumerate(devs):
        lines.append(
            f"  #{i} {d.get('name', '?')}  "
            f"in={d.get('max_input_channels', 0)} "
            f"out={d.get('max_output_channels', 0)} "
            f"rate={d.get('default_samplerate', '?')}")
    return "\n".join(lines)


# ===================== js_api mixin =====================
class OnboardingApi:
    """体检页的 js_api：主窗可直接多继承，前端调 run_checks / fix_ducking /
    test_mic / copy_diagnostics。主程序运行时状态通过覆写 _onboarding_runtime 提供。
    """

    def _onboarding_runtime(self):
        """返回 {"state", "decoder", "player"}；独立预览保持 None。"""
        return None

    def run_checks(self):
        return {"ok": True, "checks": run_checks(self._onboarding_runtime())}

    def fix_ducking(self):
        return apply_ducking_fix()

    def open_url(self, url):
        """用系统默认浏览器打开链接（如 VB-Cable 下载页）。

        pywebview 里 window.open 可能开在应用内窗口，这里统一交给系统浏览器。
        """
        import webbrowser
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")):
            return {"ok": False, "error": "仅支持 http(s) 链接"}
        try:
            webbrowser.open(u)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"打开浏览器失败：{e}"}

    def _mic_tester(self):
        """惰性持有回采器：整个进程共用一个，避免重复占用录制设备。"""
        t = getattr(self, "_mic_tester_obj", None)
        if t is None:
            t = MicTester()
            self._mic_tester_obj = t
        return t

    def mic_test_start(self):
        return self._mic_tester().start()

    def mic_test_poll(self):
        return self._mic_tester().poll()

    def mic_test_stop(self):
        return self._mic_tester().stop()

    def test_mic(self):
        """兼容旧调用：重新开始一次实测。"""
        return self._mic_tester().start()

    def ime_info(self):
        """前端「重新检测」用：强制刷新微信输入法检测。"""
        return ime_info(force=True)

    def copy_diagnostics(self):
        return {"ok": True,
                "text": build_diagnostics(self._onboarding_runtime())}
