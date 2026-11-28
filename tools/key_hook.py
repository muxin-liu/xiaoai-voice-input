"""低级键盘钩子：捕获所有键盘事件，包括被系统独占的 HID 键盘集合。

背景：
  - 小爱鼠标除鼠标集合外，还有 COL03（UsagePage 0x01 / Usage 0x06 键盘）
  - 该集合被 kbdhid 独占，ReadFile 打不开(err=5)，RawInput 也收不到
  - 但 WH_KEYBOARD_LL 是系统级钩子，能看到最终投递的按键
  - 语音键/翻译键的「按下→松开」很可能就映射在这里

用法：python tools/key_hook.py [秒数]
  运行后按住语音键 2 秒松开，重复 3 次。
  如果看到非常规按键码 -> 就是它。
"""
import ctypes
import ctypes.wintypes as wt
import sys
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
PM_REMOVE = 0x0001

EVT = {WM_KEYDOWN: "DOWN", WM_KEYUP: "UP  ",
       WM_SYSKEYDOWN: "SDOWN", WM_SYSKEYUP: "SUP "}


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)

user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
kernel32.GetModuleHandleW.restype = wt.HMODULE

t0 = time.time()
count = 0


def make_handler(verbose):
    def handler(nCode, wParam, lParam):
        global count
        if nCode == 0:
            kb = KBDLLHOOKSTRUCT.from_address(lParam)
            if wParam in EVT:
                count += 1
                # flags bit4 = injected；bit0 = extended
                tag = EVT[wParam]
                mark = ""
                if kb.flags & 0x10:
                    mark = " [注入]"
                print(f"  [{time.time()-t0:6.2f}s] {tag:6} vk=0x{kb.vkCode:02X} "
                      f"scan=0x{kb.scanCode:02X} flags=0x{kb.flags:X}{mark}", flush=True)
        return user32.CallNextHookEx(None, nCode, wParam, lParam)
    return handler


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 25.0
    verbose = "--all" in sys.argv

    proc = HOOKPROC(make_handler(verbose))
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
    if not hook:
        print(f"安装钩子失败 err={ctypes.get_last_error()}")
        return 1

    print("=" * 70)
    print("键盘钩子已安装。现在请：")
    print("  按住红色语音键 2 秒 -> 松开 -> 隔 1 秒 -> 重复 3 次")
    print("  （期间不要打字，方便辨认）")
    print("=" * 70, flush=True)

    msg = wt.MSG()
    deadline = time.time() + secs
    while time.time() < deadline:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

    user32.UnhookWindowsHookEx(hook)
    print("=" * 70)
    print(f"共捕获 {count} 个按键事件。")
    if count == 0:
        print("什么都没捕获到 -> 语音键完全不走键盘通道。")
        print("下一步只能对比官方软件运行时的抓包。")
    else:
        print("请对照上面的输出：出现 DOWN/UP 成对的非常规 vk 码，就是语音键。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
