"""诊断输入法语音热键注入：看事件到系统层的形态，以及输入法是否响应。

用法：
  python test_ctrlwin.py            # 微信输入法：注入 左Ctrl+左Win
  python test_ctrlwin.py --doubao   # 豆包输入法：注入 长按右Alt

三轮对比（每轮按住 1.5 秒后释放）：
  0) 你手动按（基准）
  1) SendInput 注入，间隔 100ms
  2) SendInput 注入，间隔 200ms

声音提示：三声短哔+高长哔=该你按；低哔=别碰键盘（自动注入）。
请盯住输入法有没有弹语音条。
"""
import ctypes
import sys
import ctypes.wintypes as wt
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
PM_REMOVE = 0x0001

VK_LCONTROL = 0xA2
VK_LWIN = 0x5B
VK_RMENU = 0xA5
EXT = 0x0001
UP = 0x0002
LLKHF_INJECTED = 0x10
LLKHF_EXTENDED = 0x01

DOUBAO = "--doubao" in sys.argv
WATCHED = (VK_LCONTROL, VK_LWIN, 0xA3, 0x5C, VK_RMENU) if DOUBAO \
    else (VK_LCONTROL, VK_LWIN, 0xA3, 0x5C)


class KB(ctypes.Structure):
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


class KI(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    # x64 下 INPUT 必须是 40 字节（type 4 + 对齐 4 + union 32）。
    # pad 写 24 会让 sizeof=32，SendInput 直接返回 0（SayAll 调研踩过的坑）。
    _fields_ = [("ki", KI), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


def send(vk, up=False, ext=False):
    scan = user32.MapVirtualKeyW(vk, 0)
    i = INPUT()
    i.type = 1
    i.u.ki.wVk = vk
    i.u.ki.wScan = scan
    i.u.ki.dwFlags = (EXT if ext else 0) | (UP if up else 0)
    n = user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))
    if n != 1:
        print(f"    [警告] SendInput 返回 {n}（sizeof={ctypes.sizeof(INPUT)}）",
              flush=True)


def handle(nCode, wParam, lParam):
    if nCode == 0:
        kb = KB.from_address(lParam)
        if kb.vkCode in WATCHED:
            tag = EVT.get(wParam, "?")
            kinds = ["注入" if kb.flags & LLKHF_INJECTED else "物理"]
            if kb.flags & LLKHF_EXTENDED:
                kinds.append("扩展")
            print(f"    vk=0x{kb.vkCode:02X} scan=0x{kb.scanCode:02X} "
                  f"{tag:5} [{'/'.join(kinds)}] extra=0x{kb.dwExtraInfo:X}", flush=True)
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def pump(sec):
    m = wt.MSG()
    end = time.time() + sec
    while time.time() < end:
        while user32.PeekMessageW(ctypes.byref(m), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(m))
            user32.DispatchMessageW(ctypes.byref(m))
        time.sleep(0.01)


def inject(gap, hold=1.5):
    if DOUBAO:
        # 豆包：长按右Alt（extended key），hold 1.5s >> 150ms 门限
        send(VK_RMENU, ext=True)
        time.sleep(hold)
        send(VK_RMENU, up=True, ext=True)
        return
    send(VK_LCONTROL)
    time.sleep(gap)
    send(VK_LWIN, ext=True)
    time.sleep(hold)
    send(VK_LWIN, up=True, ext=True)
    time.sleep(0.05)
    send(VK_LCONTROL, up=True)


def _beep(freq, ms):
    import winsound
    winsound.Beep(freq, ms)


def main():
    proc = HOOKPROC(handle)
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
    if not hook:
        print("钩子失败")
        return 1

    print("=" * 68)
    if DOUBAO:
        print("豆包模式：请点进记事本（输入法显示豆包），然后开始。")
        round0 = "--- 第 0 轮：请你手动按住 右Alt 1.5 秒 ---"
    else:
        print("请点进记事本（输入法显示微信），然后开始。")
        round0 = "--- 第 0 轮：请你手动按住 左Ctrl+左Win 1.5 秒 ---"
    print("=" * 68, flush=True)

    # 第 0 轮：声音提示 = 三声短哔(倒计时) + 一声高长哔(现在按)
    print(f"\n{round0}", flush=True)
    for c in (3, 2, 1):
        print(f"  {c}…", flush=True)
        _beep(800, 200)
        pump(1.0)
    print("  >>> 请按 <<<", flush=True)
    _beep(1600, 800)
    pump(3.0)

    # 第 1/2 轮：声音提示 = 两声低哔(别碰键盘) 后自动注入
    for i, gap in enumerate((0.10, 0.20), 1):
        if DOUBAO:
            print(f"\n--- 第 {i} 轮：注入 长按右Alt ---", flush=True)
        else:
            print(f"\n--- 第 {i} 轮：注入 Ctrl→Win 间隔 {int(gap*1000)}ms ---",
                  flush=True)
        for c in (3, 2, 1):
            print(f"  {c}…", flush=True)
            _beep(400, 200)
            pump(1.0)
        print("  >>> 注入中 <<<", flush=True)
        _beep(1200, 300)
        inject(gap)
        pump(2.0)

    _beep(800, 300)
    _beep(1200, 300)
    user32.UnhookWindowsHookEx(hook)
    print("\n完成。请告诉我哪一轮弹了语音条。")


if __name__ == "__main__":
    main()
