"""RawInput 按键抓包：监听 Consumer Control 页的 HID 报告。

用途：
  验证小爱鼠标的语音键 / 翻译键是否能在「不依赖官方软件」的前提下
  被普通程序读到（RawInput 走 HIDClass 上报路径，不经过厂商软件）。

用法：
  python tools/key_probe.py            # 持续监听，Ctrl+C 结束
  python tools/key_probe.py --seconds 20

输出：每次报告变化打印一行，含原始 hex 与解析出的 Consumer usage。
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import sys
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_INPUT = 0x00FF
WM_DESTROY = 0x0002
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
HWND_MESSAGE = -3


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wt.USHORT),
        ("usUsage", wt.USHORT),
        ("dwFlags", wt.DWORD),
        ("hwndTarget", wt.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wt.DWORD),
        ("dwSize", wt.DWORD),
        ("hDevice", wt.HANDLE),
        ("wParam", wt.WPARAM),
    ]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.RegisterClassExW.restype = wt.ATOM
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p,
]
user32.RegisterRawInputDevices.restype = wt.BOOL
user32.RegisterRawInputDevices.argtypes = [
    ctypes.POINTER(RAWINPUTDEVICE), wt.UINT, wt.UINT
]
user32.GetRawInputData.restype = wt.UINT
user32.GetRawInputData.argtypes = [
    wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT
]
kernel32.GetModuleHandleW.restype = wt.HMODULE

last_report = None
hit_count = 0


def parse_consumer(data):
    """Consumer Control 报告通常是: report_id? + 按键位图 + usage 码。"""
    body = data
    # 若首字节像 report id（很小）则跳过；这里保留完整信息供人工判断
    return body


def handle_input(lparam):
    hraw = wt.HANDLE(lparam)
    size = wt.UINT(0)
    user32.GetRawInputData(hraw, RID_INPUT, None, ctypes.byref(size),
                           ctypes.sizeof(RAWINPUTHEADER))
    if size.value == 0:
        return
    buf = ctypes.create_string_buffer(size.value)
    got = user32.GetRawInputData(hraw, RID_INPUT, buf, ctypes.byref(size),
                                 ctypes.sizeof(RAWINPUTHEADER))
    if got == 0xFFFFFFFF:
        return
    hdr = RAWINPUTHEADER.from_buffer_copy(buf.raw[: ctypes.sizeof(RAWINPUTHEADER)])
    if hdr.dwType != 2:  # RIM_TYPEHID
        return
    # RAWINPUTHID 紧跟 header: dwSizHid, dwCount, dwSizeHid, bRawData[]
    off = ctypes.sizeof(RAWINPUTHEADER)
    raw = buf.raw[off:]
    dw_count = int.from_bytes(raw[4:8], "little")
    dw_size = int.from_bytes(raw[8:12], "little")
    data = raw[12: 12 + dw_size * max(dw_count, 1)]
    if not data:
        return
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=0, help="0 表示不限时")
    args = ap.parse_args()

    global last_report, hit_count

    inst = kernel32.GetModuleHandleW(None)
    cls_name = f"KeyProbeWnd_{int(time.time())}"

    def wndproc(hwnd, msg, wparam, lparam):
        global last_report, hit_count
        if msg == WM_INPUT:
            data = handle_input(lparam)
            if data:
                hexs = " ".join(f"{b:02X}" for b in data)
                if hexs != last_report:
                    last_report = hexs
                    hit_count += 1
                    ts = time.strftime("%H:%M:%S")
                    print(f"[{ts}] #{hit_count:03d}  {hexs}", flush=True)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = WNDPROC(wndproc)
    wc.hInstance = inst
    wc.lpszClassName = cls_name
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        print(f"RegisterClassEx 失败: {ctypes.get_last_error()}", file=sys.stderr)
        return 1

    hwnd = user32.CreateWindowExW(
        0, cls_name, "key probe", 0, 0, 0, 0, 0,
        wt.HWND(HWND_MESSAGE), None, inst, None,
    )
    if not hwnd:
        print(f"CreateWindowEx 失败: {ctypes.get_last_error()}", file=sys.stderr)
        return 1

    rid = RAWINPUTDEVICE(0x000C, 0x0001, RIDEV_INPUTSINK, hwnd)
    if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid)):
        print(f"RegisterRawInputDevices 失败: {ctypes.get_last_error()}", file=sys.stderr)
        return 1

    print("监听中：请按一下小爱鼠标的「红色语音键」和「翻译键」...")
    print("（Ctrl+C 结束）", flush=True)
    print("-" * 60, flush=True)

    deadline = time.time() + args.seconds if args.seconds else None
    msg = wt.MSG()
    while True:
        if deadline and time.time() > deadline:
            break
        got = user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1)  # PM_REMOVE
        if got:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        else:
            time.sleep(0.01)

    print("-" * 60, flush=True)
    print(f"共捕获 {hit_count} 次报告变化", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
