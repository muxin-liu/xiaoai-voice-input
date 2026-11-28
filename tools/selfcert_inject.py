"""注入自证：确认 SendInput 真正把按键送进系统层。

验证两点：
  1. SendInput 返回 1（修复前的 32 字节结构体会返回 0）
  2. LL 钩子能捕获到 [注入] 事件
"""
import ctypes
import ctypes.wintypes as wt
import time

u = ctypes.WinDLL("user32", use_last_error=True)
WH_KEYBOARD_LL = 13
LLKHF_INJECTED = 0x10

class KB(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD),
                ("flags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]

class KI(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]

class U(ctypes.Union):
    _fields_ = [("ki", KI), ("pad", ctypes.c_byte * 32)]

class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", U)]

got = []
HP = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
u.SetWindowsHookExW.restype = ctypes.c_void_p
u.CallNextHookEx.restype = ctypes.c_ssize_t


def cb(n, w, p):
    if n == 0:
        kb = KB.from_address(p)
        if kb.vkCode in (0xA2, 0x5B):
            tag = "[injected]" if kb.flags & LLKHF_INJECTED else "[physical]"
            got.append((hex(kb.vkCode), tag))
            print("  hook: vk=0x%02X %s" % (kb.vkCode, tag), flush=True)
    return u.CallNextHookEx(None, n, w, p)


_cb_ref = HP(cb)   # 必须持有引用，否则 GC 后钩子变野指针崩溃
h = u.SetWindowsHookExW(WH_KEYBOARD_LL, _cb_ref, None, 0)
print("hook installed:", bool(h), flush=True)


def send(vk, up=False, ext=False):
    i = INPUT()
    i.type = 1
    i.u.ki.wVk = vk
    i.u.ki.wScan = u.MapVirtualKeyW(vk, 0)
    i.u.ki.dwFlags = (1 if ext else 0) | (2 if up else 0)
    return u.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))


print("sizeof(INPUT) =", ctypes.sizeof(INPUT), flush=True)
print("sending LCtrl down ...", flush=True)
n1 = send(0xA2)
print("  ->", n1, flush=True)
time.sleep(0.1)
print("sending LWin down ...", flush=True)
n2 = send(0x5B, ext=True)
print("  ->", n2, flush=True)
time.sleep(0.8)
send(0x5B, up=True, ext=True)
time.sleep(0.05)
send(0xA2, up=True)
time.sleep(0.3)
u.UnhookWindowsHookEx(h)
print("SendInput returns: Ctrl=%d Win=%d" % (n1, n2), flush=True)
print("hook captured %d events: %s" % (len(got), got), flush=True)
ok = (n1 == 1 and n2 == 1 and len(got) >= 4)
print("RESULT:", "PASS" if ok else "FAIL", flush=True)
