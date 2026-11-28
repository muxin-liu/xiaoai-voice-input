"""客观验证注入的键身份：注入右Alt的同时查 GetAsyncKeyState 系统键态。

判定：
  - VK_RMENU(0xA5) down=True 且 VK_LMENU(0xA4) down=False -> 注入的确是右Alt
  - 若 0xA4 down=True -> 有软件把它改写成了左Alt（查 PowerToys Keyboard Manager）
"""
import ctypes
import time

user32 = ctypes.windll.user32

VK_LMENU, VK_RMENU = 0xA4, 0xA5
EXT, UP = 0x0001, 0x0002


class KI(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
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
    print(f"  SendInput vk=0x{vk:02X} scan=0x{scan:02X} -> 返回 {n}", flush=True)


def state(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


print(f"sizeof(INPUT) = {ctypes.sizeof(INPUT)}（应为 40）")
print("\n注入前键态：",
      f"LAlt={'按下' if state(VK_LMENU) else '释放'}",
      f"RAlt={'按下' if state(VK_RMENU) else '释放'}")

print("\n注入 右Alt DOWN，保持 2 秒…", flush=True)
send(VK_RMENU, ext=True)
for _ in range(4):
    time.sleep(0.5)
    print(f"  键态：LAlt(0xA4)={'按下' if state(VK_LMENU) else '释放'}  "
          f"RAlt(0xA5)={'按下' if state(VK_RMENU) else '释放'}", flush=True)
send(VK_RMENU, up=True, ext=True)
time.sleep(0.3)
print("\n注入后键态：",
      f"LAlt={'按下' if state(VK_LMENU) else '释放'}",
      f"RAlt={'按下' if state(VK_RMENU) else '释放'}")

print("\n结论：注入期间 RAlt=按下 且 LAlt=释放 -> 系统登记的就是右Alt，无改写")
