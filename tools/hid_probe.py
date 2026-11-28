"""HID 描述符探针：枚举 HID 设备接口，读取 Report Descriptor。

用途：确认小米小爱鼠标 (VID 0x2717 / PID 0x501D) 各个 HID 集合的
UsagePage/Usage 与报告结构，判断按键是否可被通用程序读取。
"""
import ctypes
import ctypes.wintypes as wt
import sys

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
hid = ctypes.WinDLL("hid", use_last_error=True)

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
DIGCF_PRESENT = 0x2
DIGCF_DEVICEINTERFACE = 0x10
IOCTL_HID_GET_REPORT_DESCRIPTOR = 0x000B0190
HIDP_STATUS_SUCCESS = 0x00110000


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wt.DWORD),
        ("Reserved", ctypes.c_size_t),
    ]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wt.ULONG),
        ("VendorID", wt.USHORT),
        ("ProductID", wt.USHORT),
        ("VersionNumber", wt.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wt.USHORT),
        ("UsagePage", wt.USHORT),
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


HID_GUID = GUID(
    0x4D1E55B2, 0xF16F, 0x11CF,
    (ctypes.c_ubyte * 8)(0x88, 0xCB, 0x00, 0x11, 0x11, 0x00, 0x00, 0x30),
)

# ---- 显式声明原型，避免 64 位下句柄/指针被当成 32 位 int 截断 ----
setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
setupapi.SetupDiGetClassDevsW.argtypes = [
    ctypes.POINTER(GUID), wt.LPCWSTR, ctypes.c_void_p, wt.DWORD
]
setupapi.SetupDiEnumDeviceInterfaces.restype = wt.BOOL
setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID), wt.DWORD,
    ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
]
setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wt.BOOL
setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
]
setupapi.SetupDiDestroyDeviceInfoList.restype = wt.BOOL
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.CreateFileW.argtypes = [
    wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p
]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.DeviceIoControl.restype = wt.BOOL
kernel32.DeviceIoControl.argtypes = [
    ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
    ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
]

hid.HidD_GetPreparsedData.restype = wt.BOOL
hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
hid.HidD_FreePreparsedData.restype = wt.BOOL
hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
hid.HidP_GetCaps.restype = wt.LONG
hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
hid.HidD_GetAttributes.restype = wt.BOOL
hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDD_ATTRIBUTES)]

INVALID_HANDLE = ctypes.c_void_p(-1).value


def get_interfaces():
    """枚举所有 HID 设备接口路径。"""
    hdev = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(HID_GUID), None, None,
        DIGCF_PRESENT | DIGCF_DEVICEINTERFACE,
    )
    if hdev in (None, 0, INVALID_HANDLE):
        raise OSError(ctypes.get_last_error(), "SetupDiGetClassDevs failed")

    paths = []
    index = 0
    while True:
        did = SP_DEVICE_INTERFACE_DATA()
        did.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
        if not setupapi.SetupDiEnumDeviceInterfaces(
            hdev, None, ctypes.byref(HID_GUID), index, ctypes.byref(did)
        ):
            break
        index += 1

        required = wt.DWORD(0)
        setupapi.SetupDiGetDeviceInterfaceDetailW(
            hdev, ctypes.byref(did), None, 0, ctypes.byref(required), None
        )
        buf = ctypes.create_string_buffer(required.value)
        # cbSize 在 64 位下为 8
        ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0] = 8
        if setupapi.SetupDiGetDeviceInterfaceDetailW(
            hdev, ctypes.byref(did), buf, required.value, None, None
        ):
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            paths.append(path)

    setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return paths


def open_dev(path):
    h = kernel32.CreateFileW(
        path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
        None, OPEN_EXISTING, 0, None,
    )
    if h in (None, 0, INVALID_HANDLE):
        return None
    return h


def read_caps(h):
    pp = ctypes.c_void_p()
    if not hid.HidD_GetPreparsedData(h, ctypes.byref(pp)):
        return None
    caps = HIDP_CAPS()
    status = hid.HidP_GetCaps(pp, ctypes.byref(caps))
    hid.HidD_FreePreparsedData(pp)
    if status != HIDP_STATUS_SUCCESS:
        return None
    return caps


def read_descriptor(h):
    buf = ctypes.create_string_buffer(4096)
    returned = wt.DWORD(0)
    ok = kernel32.DeviceIoControl(
        h, IOCTL_HID_GET_REPORT_DESCRIPTOR, None, 0,
        buf, 4096, ctypes.byref(returned), None,
    )
    if not ok:
        return None
    return buf.raw[: returned.value]


def main():
    vids = {0x2717}
    found = 0
    for path in get_interfaces():
        h = open_dev(path)
        if not h:
            continue
        try:
            attrs = HIDD_ATTRIBUTES()
            attrs.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
            if not hid.HidD_GetAttributes(h, ctypes.byref(attrs)):
                continue
            if attrs.VendorID not in vids:
                continue
            found += 1
            print("=" * 78)
            print(f"PATH  : {path}")
            print(f"VID   : 0x{attrs.VendorID:04X}  PID: 0x{attrs.ProductID:04X}  VER: 0x{attrs.VersionNumber:04X}")
            caps = read_caps(h)
            if caps:
                print(
                    f"CAPS  : UsagePage=0x{caps.UsagePage:04X} Usage=0x{caps.Usage:04X} "
                    f"In={caps.InputReportByteLength}B Out={caps.OutputReportByteLength}B "
                    f"Feat={caps.FeatureReportByteLength}B "
                    f"InBtn={caps.NumberInputButtonCaps} InVal={caps.NumberInputValueCaps}"
                )
            desc = read_descriptor(h)
            if desc:
                print(f"DESC  : {len(desc)} bytes")
                for off in range(0, len(desc), 16):
                    chunk = desc[off: off + 16]
                    print("  " + " ".join(f"{b:02X}" for b in chunk))
            else:
                print("DESC  : <unavailable>")
        finally:
            kernel32.CloseHandle(h)

    if not found:
        print("未找到 VID 0x2717 的 HID 接口")


if __name__ == "__main__":
    main()
