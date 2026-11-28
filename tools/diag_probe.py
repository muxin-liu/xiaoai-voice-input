"""小爱鼠标按键诊断探针。

同时开两条独立的观测通道：
  A. RawInput  —— 系统级 HID 上报（不经过厂商软件）
  B. ReadFile  —— 直接读 HID 集合的输入报告（更底层，绕开 RawInput 注册规则）

用途：确认「语音键/翻译键」到底有没有通过 HID 上报。
  - 两条都有 -> 按键走 HID，可用 RawInput 监听
  - 两条都无 -> 按键走私有 GATT (MMA 0x40)，必须实现协议客户端
  - 只有 B 有 -> HID 有数据但 RawInput 注册没匹配上

用法：python tools/diag_probe.py --seconds 30
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import os
import sys
import threading
import time

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
hid = ctypes.WinDLL("hid", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
DIGCF_PRESENT = 0x2
DIGCF_DEVICEINTERFACE = 0x10
INVALID_HANDLE = ctypes.c_void_p(-1).value

WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
PM_REMOVE = 0x0001

VID, PID = 0x2717, 0x501D


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("InterfaceClassGuid", GUID),
        ("Flags", wt.DWORD), ("Reserved", ctypes.c_size_t),
    ]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wt.ULONG), ("VendorID", wt.USHORT),
        ("ProductID", wt.USHORT), ("VersionNumber", wt.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wt.USHORT), ("UsagePage", wt.USHORT),
        ("InputReportByteLength", wt.USHORT),
        ("OutputReportByteLength", wt.USHORT),
        ("FeatureReportByteLength", wt.USHORT),
        ("Reserved", wt.USHORT * 17),
        ("NumberLinkCollectionNodes", wt.USHORT),
        ("NumberInputButtonCaps", wt.USHORT),
        ("NumberInputValueCaps", wt.USHORT),
        ("NumberInputDataIndices", wt.USHORT),
        ("NumberOutputButtonCaps", wt.USHORT),
        ("NumberOutputValueCaps", wt.USHORT),
        ("NumberOutputDataIndices", wt.USHORT),
        ("NumberFeatureButtonCaps", wt.USHORT),
        ("NumberFeatureValueCaps", wt.USHORT),
        ("NumberFeatureDataIndices", wt.USHORT),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wt.USHORT), ("usUsage", wt.USHORT),
        ("dwFlags", wt.DWORD), ("hwndTarget", wt.HWND),
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
    ]


HID_GUID = GUID(0x4D1E55B2, 0xF16F, 0x11CF,
                (ctypes.c_ubyte * 8)(0x88, 0xCB, 0x00, 0x11, 0x11, 0x00, 0x00, 0x30))

setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
setupapi.SetupDiGetClassDevsW.argtypes = [
    ctypes.POINTER(GUID), wt.LPCWSTR, ctypes.c_void_p, wt.DWORD]
setupapi.SetupDiEnumDeviceInterfaces.restype = wt.BOOL
setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID), wt.DWORD,
    ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wt.BOOL
setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.CreateFileW.argtypes = [
    wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
kernel32.ReadFile.restype = wt.BOOL
kernel32.ReadFile.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
    ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.GetModuleHandleW.restype = wt.HMODULE

hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDD_ATTRIBUTES)]

user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
user32.GetRawInputData.argtypes = [
    ctypes.c_void_p, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT]

_print_lock = threading.Lock()
mouse_events = 0


def log(tag, msg):
    with _print_lock:
        print(f"[{time.strftime('%H:%M:%S')}] {tag:<10} {msg}", flush=True)


def enum_hid():
    """返回 [(path, vid, pid, caps_dict)]。"""
    hdev = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(HID_GUID), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    out = []
    if hdev in (None, 0, INVALID_HANDLE):
        return out
    idx = 0
    while True:
        did = SP_DEVICE_INTERFACE_DATA()
        did.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
        if not setupapi.SetupDiEnumDeviceInterfaces(
                hdev, None, ctypes.byref(HID_GUID), idx, ctypes.byref(did)):
            break
        idx += 1
        need = wt.DWORD(0)
        setupapi.SetupDiGetDeviceInterfaceDetailW(
            hdev, ctypes.byref(did), None, 0, ctypes.byref(need), None)
        buf = ctypes.create_string_buffer(need.value)
        ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0] = 8
        if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(did), buf, need.value, None, None):
            continue
        path = ctypes.wstring_at(ctypes.addressof(buf) + 4)

        h = kernel32.CreateFileW(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                 None, OPEN_EXISTING, 0, None)
        if h in (None, 0, INVALID_HANDLE):
            continue
        try:
            attrs = HIDD_ATTRIBUTES()
            attrs.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
            if not hid.HidD_GetAttributes(h, ctypes.byref(attrs)):
                continue
            info = {"vid": attrs.VendorID, "pid": attrs.ProductID}
            pp = ctypes.c_void_p()
            if hid.HidD_GetPreparsedData(h, ctypes.byref(pp)):
                caps = HIDP_CAPS()
                if hid.HidP_GetCaps(pp, ctypes.byref(caps)) == 0x110000:
                    info["up"] = caps.UsagePage
                    info["us"] = caps.Usage
                    info["inlen"] = caps.InputReportByteLength
                hid.HidD_FreePreparsedData(pp)
            out.append((path, info))
        finally:
            kernel32.CloseHandle(h)
    setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return out


def reader_loop(path, tag, stop_evt):
    """阻塞读取 HID 输入报告。"""
    h = kernel32.CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                             None, OPEN_EXISTING, 0, None)
    if h in (None, 0, INVALID_HANDLE):
        log(f"F-{tag}", f"打开失败 err={ctypes.get_last_error()}（可能被系统独占）")
        return
    log(f"F-{tag}", "已打开，等待输入报告…")
    buf = ctypes.create_string_buffer(128)
    n = wt.DWORD(0)
    try:
        while not stop_evt.is_set():
            ok = kernel32.ReadFile(h, buf, 128, ctypes.byref(n), None)
            if not ok:
                err = ctypes.get_last_error()
                log(f"F-{tag}", f"读取中断 err={err}")
                break
            if n.value:
                hexs = " ".join(f"{buf.raw[i]:02X}" for i in range(n.value))
                log(f"F-{tag}", f"<<< {hexs}")
    finally:
        kernel32.CloseHandle(h)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=30)
    args = ap.parse_args()

    devices = enum_hid()
    mine = [(p, i) for p, i in devices if i.get("vid") == VID and i.get("pid") == PID]
    print("=" * 74)
    print(f"找到 {len(mine)} 个小爱鼠标 HID 集合：")
    for p, i in mine:
        tag = p.rsplit("#", 2)[-2]
        print(f"  {tag}  UP=0x{i.get('up', 0):04X}/US=0x{i.get('us', 0):04X} "
              f"In={i.get('inlen', 0)}B")
    print("=" * 74)

    stop_evt = threading.Event()
    threads = []
    for p, i in mine:
        up, us = i.get("up", 0), i.get("us", 0)
        tag = f"{up:02X}{us:02X}"
        t = threading.Thread(target=reader_loop, args=(p, tag, stop_evt), daemon=True)
        t.start()
        threads.append(t)

    # ---- RawInput 通道 ----
    inst = kernel32.GetModuleHandleW(None)
    cls = f"DiagProbe{int(time.time())}"

    def wndproc(hwnd, msg, wparam, lparam):
        global mouse_events
        if msg == WM_INPUT:
            size = wt.UINT(0)
            user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(size), 24)
            if size.value:
                buf = ctypes.create_string_buffer(size.value)
                got = user32.GetRawInputData(lparam, RID_INPUT, buf,
                                             ctypes.byref(size), 24)
                if got not in (0, 0xFFFFFFFF):
                    raw = buf.raw
                    dwtype = int.from_bytes(raw[0:4], "little")
                    dev = int.from_bytes(raw[8:16], "little")
                    # RAWINPUTHEADER = 24 字节 (4+4+8+8)
                    # data.hid: dwSizeHid(24-28) dwCount(28-32) bRawData(32-)
                    if dwtype == 2 and len(raw) >= 32:
                        sizehid = int.from_bytes(raw[24:28], "little")
                        count = int.from_bytes(raw[28:32], "little")
                        data = raw[32:32 + sizehid * max(count, 1)]
                        hexs = " ".join(f"{b:02X}" for b in data)
                        log("RAWHID", f"dev={dev:X} len={len(data)} {hexs}")
                    elif dwtype == 0:
                        mouse_events += 1
                        if mouse_events == 1 or mouse_events % 40 == 0:
                            log("MOUSE", f"收到鼠标事件 x{mouse_events}（探针活着）")
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = WNDPROC(wndproc)
    wc.hInstance = inst
    wc.lpszClassName = cls
    user32.RegisterClassExW(ctypes.byref(wc))
    # 用普通隐藏窗口而非 message-only，避免 RawInput 收不到
    hwnd = user32.CreateWindowExW(0, cls, "diag", 0, 0, 0, 0, 0, None, None, inst, None)

    targets = [(0x000C, 0x0001), (0x0001, 0x0006), (0x0001, 0x0002), (0x000C, 0x0002)]
    arr = (RAWINPUTDEVICE * len(targets))()
    for i, (up, us) in enumerate(targets):
        arr[i].usUsagePage = up
        arr[i].usUsage = us
        arr[i].dwFlags = RIDEV_INPUTSINK
        arr[i].hwndTarget = hwnd
    ok = user32.RegisterRawInputDevices(arr, len(targets), ctypes.sizeof(RAWINPUTDEVICE))
    if not ok:
        print(f"RawInput 注册失败 err={ctypes.get_last_error()}")
    else:
        print("RawInput 已注册：Consumer / Keyboard / Mouse")

    print("-" * 74)
    print(f"请在 {args.seconds:.0f} 秒内：按语音键 2 次、翻译键 2 次。")
    print("同时动一下鼠标，确认探针活着。")
    print("-" * 74, flush=True)

    deadline = time.time() + args.seconds
    msg = wt.MSG()
    while time.time() < deadline:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

    stop_evt.set()
    print("-" * 74)
    print("结束。若无任何 F-/RAWHID 输出，说明按键不走 HID，而是走私有 GATT。")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
