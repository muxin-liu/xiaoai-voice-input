"""诊断按下右 Alt 后豆包是否收到我们的按键注入。

做法：装低级键盘钩子监听系统层面的按键，同时自己注入一次右 Alt。
  - 钩子能看到带 [注入] 标记的 RAlt 事件 -> 注入成功，问题在豆包过滤
  - 钩子看不到任何事件                      -> 注入失败，标志位或 API 用错了

用法：python tools/diag_rightalt.py
"""
import ctypes
import ctypes.wintypes as wt
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
PM_REMOVE = 0x0001

VK_RMENU = 0xA5
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
LLKHF_INJECTED = 0x10


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD),
                ("flags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]

seen = []
EVT = {WM_KEYDOWN: "DOWN", WM_KEYUP: "UP", WM_SYSKEYDOWN: "SDOWN", WM_SYSKEYUP: "SUP"}


def handler(nCode, wParam, lParam):
    if nCode == 0:
        kb = KBDLLHOOKSTRUCT.from_address(lParam)
        if kb.vkCode == VK_RMENU or wParam in EVT:
            tag = EVT.get(wParam, str(wParam))
            inj = " [注入]" if kb.flags & LLKHF_INJECTED else " [物理]"
            ext = " 扩展键" if kb.flags & 0x01 else ""
            seen.append((tag, inj.strip(), ext.strip(), kb.scanCode))
            print(f"  捕获: {tag:6} vk=0x{kb.vkCode:02X} "
                  f"scan=0x{kb.scanCode:02X}{inj}{ext}", flush=True)
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def inject_ralt(hold=0.3):
    print("  注入 RAlt DOWN …", flush=True)
    user32.keybd_event(VK_RMENU, 0, KEYEVENTF_EXTENDEDKEY, 0)
    time.sleep(hold)
    print("  注入 RAlt UP …", flush=True)
    user32.keybd_event(VK_RMENU, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)


def inject_ralt_sendinput(hold=0.3):
    """备选：用 SendInput（部分输入法两者行为不同）。"""
    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                    ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                    ("dwExtraInfo", ctypes.c_size_t)]

    class _U(ctypes.Union):
        # x64 下 INPUT 必须 40 字节；pad=24 会让 SendInput 返回 0
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("u", _U)]

    def send(flags):
        i = INPUT()
        i.type = 1
        i.u.ki.wVk = VK_RMENU
        i.u.ki.wScan = 0
        i.u.ki.dwFlags = flags
        i.u.ki.time = 0
        i.u.ki.dwExtraInfo = 0
        user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))

    print("  [SendInput] DOWN …", flush=True)
    send(KEYEVENTF_EXTENDEDKEY)
    time.sleep(hold)
    print("  [SendInput] UP …", flush=True)
    send(KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)


def main():
    proc = HOOKPROC(handler)
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
    if not hook:
        print(f"钩子安装失败 err={ctypes.get_last_error()}")
        return 1

    print("=" * 66)
    print("请把光标放到记事本里，然后 3 秒后开始注入。")
    print("观察两点：1) 这里是否打印捕获；2) 豆包是否弹出语音条")
    print("=" * 66, flush=True)
    time.sleep(3)

    msg = wt.MSG()
    print("\n--- 方式1: keybd_event ---", flush=True)
    inject_ralt()
    end = time.time() + 1.5
    while time.time() < end:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

    print("\n--- 方式2: SendInput ---", flush=True)
    inject_ralt_sendinput()
    end = time.time() + 1.5
    while time.time() < end:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

    user32.UnhookWindowsHookEx(hook)

    print("\n" + "=" * 66)
    ralt = [s for s in seen if s[3] is not None]
    print(f"共捕获 {len(seen)} 个按键事件")
    if any("注入" in s[1] for s in seen):
        print("✅ 注入的按键到达了系统层")
        print("   -> 若豆包仍无反应，说明豆包过滤了注入事件（LLKHF_INJECTED）")
        print("   -> 需要改用 UI 自动化或虚拟 HID 设备")
    else:
        print("❌ 钩子没看到注入的按键")
        print("   -> 可能是权限问题（UIPI）或注入方式不对")


if __name__ == "__main__":
    main()
