"""全量按键日志诊断：不筛选任何 vkCode，看 Win 键事件到底去哪了。

对比三组：
  1) 物理 Ctrl+Win（脚本提示你按）
  2) 注入 Ctrl+Win（hold 期间用 pump 不用 sleep，避免钩子超时）
  3) 只注入 Win（单独看 Win 是否被吞）
"""
import ctypes
import ctypes.wintypes as wt
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
PM_REMOVE = 0x0001
EXT, UP = 0x0001, 0x0002
LLKHF_INJECTED = 0x10


class KB(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD),
                ("flags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class KI(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("ki", KI), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


EVT = {WM_KEYDOWN: "DOWN", WM_KEYUP: "UP",
       WM_SYSKEYDOWN: "SDOWN", WM_SYSKEYUP: "SUP"}

HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]

count = [0]


def handle(nCode, wParam, lParam):
    if nCode == 0:
        kb = KB.from_address(lParam)
        tag = "[注入]" if kb.flags & LLKHF_INJECTED else "[物理]"
        ext = " EXT" if kb.flags & 1 else ""
        name = {0xA2: "LCtrl", 0xA3: "RCtrl", 0x5B: "LWin", 0x5C: "RWin",
                0xA4: "LAlt", 0xA5: "RAlt", 0x10: "Shift", 0x41: "A"
                }.get(kb.vkCode, "?")
        print(f"    ALL: vk=0x{kb.vkCode:02X}({name:5}) "
              f"{EVT.get(wParam, hex(wParam)):5} {tag}{ext}", flush=True)
        count[0] += 1
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def pump(sec):
    m = wt.MSG()
    end = time.time() + sec
    while time.time() < end:
        while user32.PeekMessageW(ctypes.byref(m), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(m))
            user32.DispatchMessageW(ctypes.byref(m))
        time.sleep(0.005)


def send(vk, up=False, ext=False):
    i = INPUT()
    i.type = 1
    i.u.ki.wVk = vk
    i.u.ki.wScan = user32.MapVirtualKeyW(vk, 0)
    i.u.ki.dwFlags = (EXT if ext else 0) | (UP if up else 0)
    n = user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))
    if n != 1:
        print(f"    [警告] SendInput vk=0x{vk:02X} 返回 {n}", flush=True)
    return n


proc = HOOKPROC(handle)
hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
print("钩子已安装（全量模式，不筛选按键）", flush=True)

# ---- 1) 物理按 ----
print("\n=== 第 1 组：请手动按住 左Ctrl+左Win 1 秒 ===", flush=True)
for c in (3, 2, 1):
    print(f"  {c}…", flush=True)
    pump(1.0)
print("  >>> 请按 <<<", flush=True)
pump(2.5)

# ---- 2) 注入 Ctrl+Win（hold 期间 pump，避免钩子饥饿超时）----
print("\n=== 第 2 组：注入 Ctrl+Win（hold 用 pump 保活）===", flush=True)
pump(1.0)
count[0] = 0
send(0xA2)              # Ctrl down
pump(0.10)
send(0x5B, ext=True)    # Win down
pump(1.0)               # 保持 1 秒，期间持续 pump
send(0x5B, up=True, ext=True)
pump(0.05)
send(0xA2, up=True)
pump(0.5)

# ---- 3) 只注入 Win ----
print("\n=== 第 3 组：单独注入 LWin 下+上 ===", flush=True)
send(0x5B, ext=True)
pump(0.2)
send(0x5B, up=True, ext=True)
pump(0.5)

user32.UnhookWindowsHookEx(hook)
print("\n完成。")
