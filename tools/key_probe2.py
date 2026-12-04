"""探测：按翻译键时系统是否收到额外按键（如 HID Enter）。

装 WH_KEYBOARD_LL，打印所有非鼠标按键（含我们注入的），
同时装 WH_MOUSE_LL 记录是否有移动。用法：
    python tools/key_probe2.py
按几次翻译键，观察是否出现 VK 0x0D (Enter)。
"""
import ctypes
import sys
import time
from ctypes import wintypes

ct = ctypes
u32 = ct.windll.user32
k32 = ct.windll.kernel32

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_MOUSEMOVE = 0x0200

HOOKPROC = ct.WINFUNCTYPE(ct.c_ssize_t, ct.c_int, wintypes.WPARAM, wintypes.LPARAM)
k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
k32.GetModuleHandleW.restype = wintypes.HMODULE
u32.SetWindowsHookExW.argtypes = [ct.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
u32.SetWindowsHookExW.restype = wintypes.HANDLE
u32.CallNextHookEx.argtypes = [wintypes.HANDLE, ct.c_int, wintypes.WPARAM, wintypes.LPARAM]
u32.CallNextHookEx.restype = ct.c_ssize_t


class KBDLLHOOKSTRUCT(ct.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ct.c_size_t)]


class MSLLHOOKSTRUCT(ct.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ct.c_size_t)]


class MSG(ct.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD), ("pt", wintypes.POINT)]


t0 = time.perf_counter()
last_move = [0.0, None]     # 最近移动时刻 / 坐标
proc_ref = []
hook_ref = []


def on_kbd(nCode, wParam, lParam):
    if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
        info = ct.cast(lParam, ct.POINTER(KBDLLHOOKSTRUCT)).contents
        dt = (time.perf_counter() - t0) * 1000
        gap = (time.perf_counter() - last_move[0]) * 1000
        print(f"  [KBD] t=+{dt:7.1f}ms vk=0x{info.vkCode:02X} "
              f"scan=0x{info.scanCode:02X} flags=0x{info.flags:02X} "
              f"（距上次鼠标移动 {gap:.0f}ms）", flush=True)
    return u32.CallNextHookEx(hook_ref[0] or 0, nCode, wParam, lParam)


def on_mouse(nCode, wParam, lParam):
    if nCode >= 0 and wParam == WM_MOUSEMOVE:
        info = ct.cast(lParam, ct.POINTER(MSLLHOOKSTRUCT)).contents
        last_move[0] = time.perf_counter()
        last_move[1] = (info.pt.x, info.pt.y)
    return u32.CallNextHookEx(hook_ref[0] or 0, nCode, wParam, lParam)


print("安装键盘/鼠标钩子…", flush=True)
kp = HOOKPROC(on_kbd)
mp = HOOKPROC(on_mouse)
proc_ref.extend([kp, mp])
hmod = k32.GetModuleHandleW(None)
hk = u32.SetWindowsHookExW(WH_KEYBOARD_LL, kp, hmod, 0)
hm = u32.SetWindowsHookExW(WH_MOUSE_LL, mp, hmod, 0)
hook_ref.append(hk)
if not hk:
    print("键盘钩子安装失败", flush=True)
    sys.exit(1)
print("就绪：现在按几次【翻译键】（不要按其他键），观察是否出现 vk=0x0D。",
      flush=True)
print("Ctrl+C 结束。", flush=True)
print("-" * 60, flush=True)

msg = MSG()
while u32.GetMessageW(ct.byref(msg), None, 0, 0) > 0:
    u32.TranslateMessage(ct.byref(msg))
    u32.DispatchMessageW(ct.byref(msg))
