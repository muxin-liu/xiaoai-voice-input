"""对照实验：物理按键 vs 三种注入方式，对比系统层看到的标志位。

请全程盯住豆包：每一轮开始时会打印提示。
  第 0 轮：请你本人按一次物理右 Alt（对照基准）
  第 1-3 轮：程序用三种方式注入右 Alt

关键看两点：
  1) 钩子打印的 [注入] / [物理] 标记
  2) 豆包对每种方式有没有弹语音条
"""
import ctypes
import ctypes.wintypes as wt
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
PM_REMOVE = 0x0001

VK_RMENU = 0xA5
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
LLKHF_EXTENDED = 0x01
LLKHF_INJECTED = 0x10
LLKHF_LOWER_IL = 0x02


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

EVT = {WM_KEYDOWN: "DOWN", WM_KEYUP: "UP",
       WM_SYSKEYDOWN: "SDOWN", WM_SYSKEYUP: "SUP"}
log = []


def handler(nCode, wParam, lParam):
    if nCode == 0:
        kb = KBDLLHOOKSTRUCT.from_address(lParam)
        tag = EVT.get(wParam, str(wParam))
        flags = []
        if kb.flags & LLKHF_INJECTED:
            flags.append("注入")
        else:
            flags.append("物理")
        if kb.flags & LLKHF_EXTENDED:
            flags.append("扩展")
        if kb.flags & LLKHF_LOWER_IL:
            flags.append("低权限")
        line = (f"    vk=0x{kb.vkCode:02X} scan=0x{kb.scanCode:02X} "
                f"{tag:5} [{'+'.join(flags)}]")
        log.append(line)
        print(line, flush=True)
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def pump(seconds):
    msg = wt.MSG()
    end = time.time() + seconds
    while time.time() < end:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)


def inject_keybd_event(hold=1.2):
    user32.keybd_event(VK_RMENU, 0x38, KEYEVENTF_EXTENDEDKEY, 0)
    time.sleep(hold)
    user32.keybd_event(VK_RMENU, 0x38, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    # x64 下 INPUT 必须 40 字节；pad=24 会让 SendInput 返回 0
    _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


def _send(vk, scan, flags):
    i = INPUT()
    i.type = 1
    i.u.ki.wVk = vk
    i.u.ki.wScan = scan
    i.u.ki.dwFlags = flags
    i.u.ki.time = 0
    i.u.ki.dwExtraInfo = 0
    user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))


def inject_sendinput_scan(hold=1.2):
    scan = user32.MapVirtualKeyW(VK_RMENU, 0)
    _send(VK_RMENU, scan, KEYEVENTF_EXTENDEDKEY)
    time.sleep(hold)
    _send(VK_RMENU, scan, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)


def inject_sendinput_vkonly(hold=1.2):
    _send(VK_RMENU, 0, KEYEVENTF_EXTENDEDKEY)
    time.sleep(hold)
    _send(VK_RMENU, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)


ROUNDS = [
    ("物理右 Alt（请你自己按一次，按住 1 秒）", None),
    ("注入方式1: keybd_event(scan=0x38)", inject_keybd_event),
    ("注入方式2: SendInput(真实扫描码)", inject_sendinput_scan),
    ("注入方式3: SendInput(scan=0)", inject_sendinput_vkonly),
]


def main():
    proc = HOOKPROC(handler)
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
    if not hook:
        print(f"钩子失败 err={ctypes.get_last_error()}")
        return 1

    print("=" * 70)
    print("请把光标放进记事本，确认豆包是当前输入法。")
    print("每一轮我都会倒计时，你只需要盯住豆包有没有弹语音条。")
    print("=" * 70, flush=True)

    for i, (name, fn) in enumerate(ROUNDS):
        print(f"\n--- 第 {i} 轮: {name} ---", flush=True)
        for c in (3, 2, 1):
            print(f"  {c}…", flush=True)
            pump(1.0)
        if fn is None:
            print("  >>> 现在请你按物理右 Alt，按住 1 秒后松开 <<<", flush=True)
            pump(3.0)
        else:
            print("  >>> 正在注入 <<<", flush=True)
            fn()
            pump(1.5)
        print("  本轮结束", flush=True)
        pump(1.0)

    user32.UnhookWindowsHookEx(hook)

    print("\n" + "=" * 70)
    print(f"共记录 {len(log)} 条按键事件：")
    for line in log:
        print(line)
    print("\n请对照：哪一轮豆包弹了语音条？")


if __name__ == "__main__":
    main()
