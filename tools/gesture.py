"""四向滑动手势引擎。

机制（2026-12-01 依据 20 条真实轨迹重新设计，回放验证 tools/gesture_sim.py）：
- GATT 按键 0xC9（翻译键）按下 → 打开手势窗（默认 1.5s），带 400ms 回溯种子
- 窗内 WH_MOUSE_LL 钩子累积鼠标位移，主轴 ≥ 40px → 触发方向并关窗
- 350ms 静默锁定：无窗内事件时，种子达阈值 → 触发种子方向（划动先于
  BLE 上报完成的场景）；种子不足 → tap-pending（放行光标、忽略后续移动、
  超时只出 tap —— 根治"按住不划却触发方向"）
- 超时无滑动 → 点按动作（tap）

动作格式："key:Enter" / "key:Ctrl+Z"（SendInput 注入）。
注意：微信输入法会过滤注入热键，动作表勿配 Ctrl+Win 类组合。

独立测试：python tools/test_gesture.py
"""

import collections
import ctypes
import threading
import time
from ctypes import wintypes

ct = ctypes
_user32 = ct.windll.user32
_kernel32 = ct.windll.kernel32


def _enable_dpi_awareness():
    """进程级 DPI 感知：必须在任何坐标 API 之前调用。

    否则 GetCursorPos 返回被缩放的逻辑坐标（150% 屏 = ÷1.5），
    而 WH_MOUSE_LL 的 pt 是物理坐标——两者相减得到的是
    “0.5×光标位置”常量，方向判定会被光标位置而非滑动主导。
    """
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ct.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if _user32.SetProcessDpiAwarenessContext(-4):   # PER_MONITOR_AWARE_V2
            return
    except (AttributeError, OSError):
        pass
    try:
        ct.windll.shcore.SetProcessDpiAwareness(2)      # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        _user32.SetProcessDPIAware()


_enable_dpi_awareness()


WH_MOUSE_LL = 14
WH_KEYBOARD_LL = 13
WM_MOUSEMOVE = 0x0200
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
VK_RETURN = 0x0D
LLKHF_EXTENDED = 0x01

# 回溯时，轨迹静止超过该毫秒数视为上一段运动已结束（划动前总要停一下按 key）
_QUIET_MS = 250
# 种子只回溯这么深：覆盖 BLE 通知延迟即可，再深会把定位鼠标的大范围移动算进来
_SEED_MS = 250
# 种子位移限幅：一次划动不超过 300px，超出部分视为无关定位移动
_SEED_CAP = 300
# 最新轨迹点距开窗超过该值 → 认为是按键前的定位移动（非手势），丢弃种子。
# 快划场景：开窗 = 按下 + BLE延迟(~200-300ms)，划动结束距开窗 = 延迟-划动耗时，
# 通常 ≤200ms；而"定位→停稳→按键"的定位结束更早，年龄 ≥ 延迟+停顿。
_SEED_RECENCY_MS = 200
# 方向触发后该秒数内的超时不再注入 tap：同一次按压的迟到上报/幽灵窗
# 会在方向之后补一个 Enter（用户实测"快捷键和 Enter 一起出现"）
TAP_LOCKOUT = 2.5
# 窗内累积位移超过该值视为"用户在划但没到阈值"，超时时跳过 tap——
# 慢速划动未达 40px 就超时会误注入 Enter（按住再移动 ≠ 单纯点按）
TAP_MOVE_FLOOR = 10
# 开窗后这么久内没有任何窗内鼠标事件 → 进入"静默锁定"判定：
#   种子 ≥ 阈值 → 触发种子方向（划动在 BLE 上报前已完成的场景）
#   种子 < 阈值 → tap-pending：放行光标、忽略后续移动、超时只出 tap
# 依据 2026-12-01 采集的 20 条真实轨迹（tools/gesture_sim.py 回放验证）：
#   真划动的窗内事件都在 350ms 内到达（多数在上报前就已开始）；
#   按住不划的样本运动都在 396ms 后（松键后手移开）——350ms 是分界。
QUIET_LOCK_MS = 350

# 回调类型（模块级，安装钩子的 argtypes 需要它）
HOOKPROC = ct.WINFUNCTYPE(ct.c_ssize_t, ct.c_int,
                          wintypes.WPARAM, wintypes.LPARAM)

# 豆包/微信等输入法会注入按键，其 LLKHF_INJECTED 标记在 flags 的 0x10 位

# x64 下必须声明签名：默认 restype=c_int 会把 64 位模块句柄截断，
# 导致 SetWindowsHookExW 拿到无效句柄直接失败。
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_user32.SetWindowsHookExW.argtypes = [ct.c_int, HOOKPROC,
                                      wintypes.HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = wintypes.HANDLE
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ct.c_int,
                                   wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = ct.c_ssize_t
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM]

DEFAULT_CONFIG = {
    "timeout_ms": 1500,
    "threshold_px": 40,
    "suppress_cursor": True,
    # BLE 按键通知有延迟：用户按完立刻划时，划动可能在开窗前已完成，
    # 窗口只看得到「收回」动作 → 方向反转。开窗时回溯这段时间的轨迹。
    "lookback_ms": 400,
    "tap": "key:Enter",
    "up": "key:Ctrl+Z",
    "down": "key:Enter",
    "left": "key:Ctrl+C",
    "right": "key:Ctrl+V",
    # 鼠标固件在按翻译键时会同时发一个 HID 小键盘回车（vk=0x0D + 扩展位）。
    # 它走系统键盘通道，比 BLE 私有协议快 200~300ms，表现为"先出 Enter
    # 再出快捷键"（2026-12-02 键盘钩子实测确认）。开启后吞掉它。
    # 代价：物理小键盘回车也会被吞（主键盘 Enter 不受影响）。
    "suppress_hid_enter": True,
}

VK = {
    "enter": 0x0D, "space": 0x20, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "a": 0x41, "b": 0x42, "c": 0x43, "d": 0x44, "e": 0x45,
    "f": 0x46, "g": 0x47, "h": 0x48, "i": 0x49, "j": 0x4A,
    "k": 0x4B, "l": 0x4C, "m": 0x4D, "n": 0x4E, "o": 0x4F,
    "p": 0x50, "q": 0x51, "r": 0x52, "s": 0x53, "t": 0x54,
    "u": 0x55, "v": 0x56, "w": 0x57, "x": 0x58, "y": 0x59, "z": 0x5A,
    "0": 0x30, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34,
    "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "9": 0x39,
    "ctrl": 0xA2, "lctrl": 0xA2, "rctrl": 0xA3,
    "shift": 0xA0, "lshift": 0xA0, "rshift": 0xA1,
    "alt": 0xA4, "lalt": 0xA4, "ralt": 0xA5,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
}
# 右修饰键 / Win / 方向键 / Delete 是扩展键，需 KEYEVENTF_EXTENDEDKEY
EXTENDED = {0x5B, 0x5C, 0xA3, 0xA5, 0x25, 0x26, 0x27, 0x28, 0x2E, 0x24, 0x23, 0x21, 0x22}


class _KEYBDINPUT(ct.Structure):
    _fields_ = [("wVk", ct.c_ushort), ("wScan", ct.c_ushort),
                ("dwFlags", ct.c_ulong), ("time", ct.c_ulong),
                ("dwExtraInfo", ct.c_size_t)]


class _U(ct.Union):
    # x64 下 INPUT 必须 40 字节；pad=32（与 m2_app 一致）
    _fields_ = [("ki", _KEYBDINPUT), ("pad", ct.c_byte * 32)]


class _INPUT(ct.Structure):
    _fields_ = [("type", ct.c_ulong), ("u", _U)]


class _MSLLHOOKSTRUCT(ct.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ct.c_size_t)]


class _KBDLLHOOKSTRUCT(ct.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ct.c_size_t)]


class _MSG(ct.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD), ("pt", wintypes.POINT)]


def _send(vk, up=False):
    scan = _user32.MapVirtualKeyW(vk, 0)
    flags = (0x0001 if vk in EXTENDED else 0) | (0x0002 if up else 0)
    inp = _INPUT()
    inp.type = 1
    inp.u.ki.wVk = vk
    inp.u.ki.wScan = scan
    inp.u.ki.dwFlags = flags
    return _user32.SendInput(1, ct.byref(inp), ct.sizeof(_INPUT))


def press_action(spec, log=print):
    """执行动作，如 'key:Ctrl+Z'。返回是否成功。"""
    if not spec or spec in ("none", "无"):
        return True
    if not spec.startswith("key:"):
        log(f"  ✗ 不支持的动作：{spec}")
        return False
    parts = [p.strip().lower() for p in spec[4:].split("+") if p.strip()]
    vks = []
    for p in parts:
        if p not in VK:
            log(f"  ✗ 未知按键名：{p}")
            return False
        vks.append(VK[p])
    for vk in vks:            # 依次按下：Ctrl → Z
        if _send(vk) != 1:
            log(f"  ✗ SendInput 下按下失败 vk=0x{vk:02X}")
        time.sleep(0.012)
    for vk in reversed(vks):  # 逆序抬起：Z → Ctrl
        if _send(vk, up=True) != 1:
            log(f"  ✗ SendInput 上抬起失败 vk=0x{vk:02X}")
        time.sleep(0.012)
    log(f"  → 注入 {spec} ✓（SendInput 已送达系统）")
    return True


class GestureEngine:
    """手势窗 + LL 鼠标钩子 + 方向分发。"""

    def __init__(self, config=None, log=print):
        self.cfg = dict(DEFAULT_CONFIG)
        if config:
            self.cfg.update(config)
        self.log = log
        self._lock = threading.Lock()
        self._active = False
        self._dx = 0
        self._dy = 0
        self._hist = collections.deque()   # 窗外轨迹 (t, x, y)，供开窗回溯
        self._last = None          # 上一个鼠标事件的屏幕坐标
        self._timer = None
        self._hook = None
        self._proc = None          # 防止回调对象被 GC
        self._kbd_hook = None
        self._kproc = None
        self._tid = None
        self._thread = None
        self.on_fire = None        # 回调：on_fire(direction, spec)，测试用
        self._t0 = 0.0
        self._evt = 0
        self._last_close = 0.0     # 上次关窗时刻（防抖基准）
        self._last_dir = 0.0       # 上次方向触发时刻（tap 锁定基准）
        self._seed = (0, 0)        # 开窗回溯种子（供静默锁定判定）
        self._quiet_timer = None   # 静默锁定计时器
        self._tap_pending = False  # tap-pending：已锁定，只等超时出 tap

    # ---------- 生命周期 ----------

    def start(self):
        self._thread = threading.Thread(target=self._run_hook, daemon=True,
                                        name="gesture-hook")
        self._thread.start()
        for _ in range(100):
            if self._hook is not None or self._failed:
                break
            time.sleep(0.02)
        if self._failed:
            raise OSError("SetWindowsHookExW(WH_MOUSE_LL) 失败")

    _failed = False

    def stop(self):
        if self._quiet_timer:
            self._quiet_timer.cancel()
        if self._hook:
            _user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        if self._kbd_hook:
            _user32.UnhookWindowsHookEx(self._kbd_hook)
            self._kbd_hook = None
        if self._tid:
            _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)

    def _run_hook(self):
        CMP = HOOKPROC
        engine = self

        def proc(nCode, wParam, lParam):
            try:
                if nCode >= 0 and wParam == WM_MOUSEMOVE:
                    info = ct.cast(lParam, ct.POINTER(_MSLLHOOKSTRUCT)).contents
                    with engine._lock:
                        active = engine._active
                        # tap-pending 时放行光标：用户松键后移开鼠标不该被锁
                        suppress = (active and not engine._tap_pending
                                    and engine.cfg["suppress_cursor"])
                    if active:
                        engine._accumulate(info.pt.x, info.pt.y)
                        if suppress:
                            return 1    # 吞掉：光标锁定
                    else:
                        # 窗外滚动记录轨迹：BLE 通知延迟时划动可能在开窗前
                        # 已完成，open_window 靠这段历史回溯累积起点
                        engine._record(info.pt.x, info.pt.y)
            except Exception as e:      # 回调内异常不能传播
                engine.log(f"  [gesture-hook] {e!r}")
            return _user32.CallNextHookEx(engine._hook or 0, nCode, wParam, lParam)

        self._proc = CMP(proc)
        self._tid = _kernel32.GetCurrentThreadId()
        hmod = _kernel32.GetModuleHandleW(None)
        self._hook = _user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc, hmod, 0)
        if not self._hook:
            self._failed = True
            self.log(f"  [gesture] 安装钩子失败，GetLastError="
                     f"{_kernel32.GetLastError()} (hmod={hmod!r})")
            return
        self.log("  [gesture] WH_MOUSE_LL 钩子已安装")
        if self.cfg.get("suppress_hid_enter", True):
            self._install_kbd_hook(hmod)
        msg = _MSG()
        while True:
            ret = _user32.GetMessageW(ct.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            _user32.TranslateMessage(ct.byref(msg))
            _user32.DispatchMessageW(ct.byref(msg))

    def _install_kbd_hook(self, hmod):
        """装 WH_KEYBOARD_LL，吞掉鼠标固件发的扩展回车（小键盘 Enter）。

        实测：按翻译键时鼠标固件同时发 HID vk=0x0D + LLKHF_EXTENDED，
        主键盘 Enter 不带扩展位，因此可区分。raw input 无法屏蔽，只能靠 LL 钩子。
        """
        engine = self
        _user32.SetWindowsHookExW.argtypes = [ct.c_int, HOOKPROC,
                                              wintypes.HINSTANCE, wintypes.DWORD]
        _user32.SetWindowsHookExW.restype = wintypes.HANDLE

        def kproc(nCode, wParam, lParam):
            try:
                if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN,
                                             WM_KEYUP, WM_SYSKEYUP):
                    info = ct.cast(lParam, ct.POINTER(_KBDLLHOOKSTRUCT)).contents
                    if (info.vkCode == VK_RETURN
                            and (info.flags & LLKHF_EXTENDED)):
                        return 1        # 吞掉：不传给任何应用
            except Exception as e:
                engine.log(f"  [gesture-kbd] {e!r}")
            return _user32.CallNextHookEx(engine._kbd_hook or 0, nCode,
                                          wParam, lParam)

        self._kproc = HOOKPROC(kproc)
        self._kbd_hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL,
                                                   self._kproc, hmod, 0)
        if self._kbd_hook:
            self.log("  [gesture] WH_KEYBOARD_LL 钩子已安装（屏蔽鼠标 HID 回车）")
        else:
            self.log(f"  [gesture] 键盘钩子安装失败，GetLastError="
                     f"{_kernel32.GetLastError()}（会多出 Enter）")

    # ---------- 手势窗 ----------

    def _record(self, x, y):
        """窗外滚动记录轨迹（钩子线程）。"""
        now = time.perf_counter()
        with self._lock:
            self._hist.append((now, x, y))
            cutoff = now - self.cfg["lookback_ms"] / 1000.0
            while self._hist and self._hist[0][0] < cutoff:
                self._hist.popleft()

    def _lookback_vector(self, now, x, y):
        """开窗时回溯窗外轨迹，返回最近一段连续运动的位移向量。

        场景：BLE 通知延迟，按键后立刻划的话，划动在开窗前就完成了，
        窗口只看得到收回动作 → 方向反转。这里从最新轨迹往回找
        最近一段连续运动（空档 ≤ _QUIET_MS），位移 = 当前位置 - 段起点。
        最近没动 / 只有零星抖动时返回 (0,0)，不影响正常手势。
        需持有 self._lock 调用。
        """
        h = self._hist
        if not h:
            return 0, 0
        age = (now - h[-1][0]) * 1000
        if age > _SEED_RECENCY_MS:
            return 0, 0            # 刚才没动：无需回溯
        # 只看最近 _SEED_MS 的轨迹，且从最新往回遇静止空档即止
        cut = now - _SEED_MS / 1000.0
        pts = [p for p in h if p[0] >= cut]
        if not pts:
            return 0, 0
        base = (pts[-1][1], pts[-1][2])
        for i in range(len(pts) - 1, 0, -1):
            if (pts[i][0] - pts[i - 1][0]) * 1000 > _QUIET_MS:
                base = (pts[i][1], pts[i][2])
                break
            base = (pts[i - 1][1], pts[i - 1][2])
        vx, vy = x - base[0], y - base[1]
        self.log(f"    [gesture] 回溯 age={age:.0f}ms raw=({vx:+d},{vy:+d})")
        cx = max(-_SEED_CAP, min(_SEED_CAP, vx))
        cy = max(-_SEED_CAP, min(_SEED_CAP, vy))
        if (cx, cy) != (vx, vy):   # 触发限幅时暴露原始值，便于诊断
            self.log(f"    [gesture] 回溯截幅=({cx:+d},{cy:+d})")
        return cx, cy

    def open_window(self):
        """0xC9 按下时调用（BLE 线程）。"""
        pt = wintypes.POINT()
        _user32.GetCursorPos(ct.byref(pt))
        now = time.perf_counter()
        with self._lock:
            # 防抖：设备一次按压连发两条 0xC9（m2_app DEBOUNCE 同源问题）。
            # 触发后迟到的第二条会开出"幽灵窗"，1.5s 超时误注入 tap。
            # 窗口进行中或关闭后 600ms 内的重复上报一律忽略。
            if self._active or now - self._last_close < 0.6:
                self.log("  [gesture] 忽略重复上报（窗口进行中或关窗<600ms）")
                return
            vx, vy = self._lookback_vector(now, pt.x, pt.y)
            self._active = True
            self._dx = vx           # 回溯种子：开窗前已完成的划动计入累积
            self._dy = vy
            self._evt = 0
            self._t0 = now
            self._last = (pt.x, pt.y)
            self._tap_pending = False
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self.cfg["timeout_ms"] / 1000.0,
                                          self._on_timeout)
            self._timer.daemon = True
            self._timer.start()
        self.log(f"  [gesture] 手势窗打开（{self.cfg['timeout_ms']}ms，"
                 f"移动鼠标测试四向）P0=({pt.x},{pt.y}) "
                 f"回溯种子=({vx:+d},{vy:+d})")
        # 静默锁定计时器：350ms 内无窗内事件 → 见 _on_quiet 判定。
        # 种子不立即触发（防止按键前的定位移动抢先开火）。
        self._seed = (vx, vy)
        if self._quiet_timer:
            self._quiet_timer.cancel()
        self._quiet_timer = threading.Timer(QUIET_LOCK_MS / 1000.0,
                                            self._on_quiet)
        self._quiet_timer.daemon = True
        self._quiet_timer.start()

    def _on_quiet(self):
        """开窗 350ms 无窗内事件：种子够大 = 划动已发生（等上报）→ 触发；
        种子不够 = 按住不划 → tap-pending（放行光标、忽略后续移动）。"""
        with self._lock:
            if not self._active or self._evt > 0:
                return            # 已关窗，或已有事件（走正常累积路径）
            sx, sy = self._dx, self._dy   # 无事件时 dx/dy 即种子
            thr = self.cfg["threshold_px"]
            if max(abs(sx), abs(sy)) >= thr:
                direction = ("right" if sx > 0 else "left") if \
                    abs(sx) >= abs(sy) else ("down" if sy > 0 else "up")
            else:
                direction = None
                self._tap_pending = True
        if direction:
            self.log(f"  [gesture] 静默锁定：种子 ({sx:+d},{sy:+d}) "
                     f"达阈值 → 触发 {direction}")
            self._fire(direction)
        else:
            self.log(f"  [gesture] 静默锁定：350ms 无移动且种子不足 "
                     f"({sx:+d},{sy:+d}) → tap-pending（等超时出 tap）")

    def _accumulate(self, x, y):
        """钩子线程内调用。"""
        with self._lock:
            if not self._active:
                return
            if self._tap_pending:
                return            # 已锁定：后续移动只放行不累积（松键后手移开）
            if self._evt == 0 and self._quiet_timer:
                self._quiet_timer.cancel()   # 首个事件到达 → 取消静默锁定
            lx, ly = self._last
            self._dx += x - lx
            self._dy += y - ly
            self._last = (x, y)
            dx, dy = self._dx, self._dy
            self._evt += 1
            n = self._evt
        # 原始事件采集（前 N 条）：用于分析共延迟、共合并、累积过程
        cap = self.cfg.get("debug_events", 0)
        if cap and n <= cap:
            dt = (time.perf_counter() - self._t0) * 1000
            self.log(f"    ev#{n} t=+{dt:6.1f}ms pt=({x},{y}) "
                     f"d=({x - lx:+d},{y - ly:+d}) acc=({dx:+d},{dy:+d})")
        thr = self.cfg["threshold_px"]
        if abs(dx) >= abs(dy):
            if abs(dx) >= thr:
                self._fire("right" if dx > 0 else "left")
        else:
            if abs(dy) >= thr:
                self._fire("down" if dy > 0 else "up")

    def _on_timeout(self):
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._last_close = time.perf_counter()
            dx, dy = self._dx, self._dy
            seed = self._seed
            pending = self._tap_pending
            self._tap_pending = False
            thr = self.cfg["threshold_px"]
            # 防护 3：种子曾达阈值但被窗内移动抵消（划动后收回）→ 不是点按
            canceled = (max(abs(seed[0]), abs(seed[1])) >= thr
                        and max(abs(dx), abs(dy)) < thr)
            # 防护 1：窗内有真实移动但没到阈值（慢划）→ 不是点按
            moving = (abs(dx) >= TAP_MOVE_FLOOR or abs(dy) >= TAP_MOVE_FLOOR)
            # 防护 2：刚触发过方向 → 幽灵窗超时不能补 Enter
            locked = time.perf_counter() - self._last_dir < TAP_LOCKOUT
        if pending:
            # 静默锁定为 tap-pending：窗内移动已被忽略，直接出 tap
            self.log("  [gesture] 超时（tap-pending）→ 点按动作")
            spec = self.cfg.get("tap")
            self._spawn_action(spec)
            self._notify("tap", spec)
            return
        if canceled:
            self.log(f"  [gesture] 超时：种子被窗内移动抵消 "
                     f"(seed={seed[0]:+d},{seed[1]:+d} → net={dx:+d},{dy:+d})"
                     f" → 跳过 tap")
            return
        if moving:
            self.log(f"  [gesture] 超时但窗内有移动 (dx={dx:+d}, dy={dy:+d}) "
                     f"→ 跳过 tap")
            return
        if locked:
            self.log("  [gesture] 超时但近期已触发方向 → 跳过 tap"
                     "（防幽灵窗补 Enter）")
            return
        self.log("  [gesture] 超时无滑动 → 点按动作")
        spec = self.cfg.get("tap")
        self._spawn_action(spec)
        self._notify("tap", spec)

    def _fire(self, direction):
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._last_close = time.perf_counter()
            self._last_dir = time.perf_counter()
            self._tap_pending = False
            if self._quiet_timer:
                self._quiet_timer.cancel()
            if self._timer:
                self._timer.cancel()
        dx, dy = self._dx, self._dy
        spec = self.cfg.get(direction)
        p = wintypes.POINT()
        _user32.GetCursorPos(ct.byref(p))
        self.log(f"  [gesture] 方向={direction} (dx={dx:+d}, dy={dy:+d}) → {spec}"
                 f"  P_fire=({p.x},{p.y})")
        self._spawn_action(spec)
        self._notify(direction, spec)

    def _notify(self, direction, spec):
        if self.on_fire:
            try:
                self.on_fire(direction, spec)
            except Exception:
                pass

    @staticmethod
    def _spawn_action(spec):
        # 注入放独立线程，避免在钩子回调里 sleep（Windows 会卸载慢钩子）
        threading.Thread(target=press_action, args=(spec,),
                         daemon=True, name="gesture-action").start()
