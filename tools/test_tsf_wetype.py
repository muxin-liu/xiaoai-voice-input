"""用 comtypes 声明 TSF 接口，会话级激活微信输入法后注入 Ctrl+Win。

手写 WINFUNCTYPE 在 x64 下会错位（实测 access violation writing 0x804），
comtypes 的 COMMETHOD 能正确处理 vtable 索引与参数。

微信身份（本机注册表实测）：
  clsid       {86598FB9-66A2-463E-B9C2-AEB906D477AD}
  langid      0x804
  guidProfile {607FDF85-FCC8-4DBD-A365-41296F980C9C}
"""
import ctypes
import time

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
from ctypes import POINTER, c_uint16, c_uint32, c_void_p

CLSID_TF_IPP = GUID("{33C53A50-F456-4884-B049-85FD643ECFED}")
IID_IPP_MGR = GUID("{71C6E74C-0F28-11D8-A82A-00065B84435C}")

WETYPE_CLSID = GUID("{86598FB9-66A2-463E-B9C2-AEB906D477AD}")
WETYPE_PROFILE = GUID("{607FDF85-FCC8-4DBD-A365-41296F980C9C}")
LANGID_ZH = 0x0804
TF_PROFILETYPE_INPUTPROCESSOR = 1
TF_IPPMF_FORSESSION = 0x20000000


class ITfInputProcessorProfileMgr(IUnknown):
    _iid_ = IID_IPP_MGR
    _methods_ = [
        COMMETHOD([], HRESULT, "GetProfile",
                  (["in"], c_uint32, "dwProfileType"),
                  (["in"], c_uint32, "langid"),
                  (["in"], POINTER(GUID), "clsid"),
                  (["in"], POINTER(GUID), "guidProfile"),
                  (["in"], c_void_p, "hkl"),
                  (["out"], POINTER(c_void_p), "ppProfile")),
        COMMETHOD([], HRESULT, "EnumProfiles",
                  (["in"], c_uint32, "langid"),
                  (["out"], POINTER(c_void_p), "ppEnum")),
        COMMETHOD([], HRESULT, "GetProfileCount",
                  (["in"], c_uint32, "langid"),
                  (["out"], POINTER(c_uint32), "pcProfiles")),
        COMMETHOD([], HRESULT, "ActivateProfile",
                  (["in"], c_uint32, "dwProfileType"),
                  (["in"], c_uint32, "langid"),
                  (["in"], POINTER(GUID), "clsid"),
                  (["in"], POINTER(GUID), "guidProfile"),
                  (["in"], c_void_p, "hkl"),
                  (["in"], c_uint32, "dwFlags")),
        COMMETHOD([], HRESULT, "DeactivateProfile",
                  (["in"], c_uint32, "dwProfileType"),
                  (["in"], c_uint32, "langid"),
                  (["in"], POINTER(GUID), "clsid"),
                  (["in"], POINTER(GUID), "guidProfile"),
                  (["in"], c_void_p, "hkl"),
                  (["in"], c_uint32, "dwFlags")),
    ]


VK_LCONTROL, VK_LWIN = 0xA2, 0x5B
EXT, UP = 0x0001, 0x0002


class KI(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    # x64 下 INPUT 必须 40 字节；pad=24 会让 SendInput 返回 0
    _fields_ = [("ki", KI), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


user32 = ctypes.windll.user32


def send(vk, up=False, ext=False):
    scan = user32.MapVirtualKeyW(vk, 0)
    i = INPUT()
    i.type = 1
    i.u.ki.wVk = vk
    i.u.ki.wScan = scan
    i.u.ki.dwFlags = (EXT if ext else 0) | (UP if up else 0)
    n = user32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))
    if n != 1:
        raise RuntimeError(f"SendInput 失败: ret={n} err={ctypes.get_last_error()}")


def main():
    # STA 是硬要求：MTA 下 ActivateProfile 返回 S_OK 但不生效
    comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
    try:
        mgr = comtypes.CoCreateInstance(CLSID_TF_IPP, interface=ITfInputProcessorProfileMgr)

        print("步骤1：TSF 会话级激活微信输入法", flush=True)
        try:
            count = mgr.GetProfileCount(LANGID_ZH)
            print(f"  当前语言下 profile 数量: {count}", flush=True)
        except Exception as e:
            print(f"  GetProfileCount 失败（不影响激活）: {e}", flush=True)

        mgr.ActivateProfile(TF_PROFILETYPE_INPUTPROCESSOR, LANGID_ZH,
                            ctypes.byref(WETYPE_CLSID),
                            ctypes.byref(WETYPE_PROFILE),
                            None, TF_IPPMF_FORSESSION)
        print("  ✓ ActivateProfile 调用成功", flush=True)
        time.sleep(0.6)

        print("\n步骤2：注入 Ctrl+Win（按住 2 秒）", flush=True)
        print("  >>> 盯住微信输入法，看语音条弹不弹 <<<", flush=True)
        for c in (3, 2, 1):
            print(f"  {c}…", flush=True)
            time.sleep(1)
        send(VK_LCONTROL)
        time.sleep(0.1)
        send(VK_LWIN, ext=True)
        time.sleep(2.0)
        send(VK_LWIN, up=True, ext=True)
        time.sleep(0.05)
        send(VK_LCONTROL, up=True)
        print("  已释放", flush=True)
        print("\n完成。微信语音条弹了吗？")
    finally:
        comtypes.CoUninitialize()


if __name__ == "__main__":
    main()
