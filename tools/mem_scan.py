"""扫描目标进程内存，寻找 RC4 S 盒（256 字节全排列）。

背景：
  mmf_decrypt 的 KSA 用 ctx[j] 作为密钥材料，ctx 由调用方传入，
  DLL 静态数据里不存在 -> 只可能在运行时生成，存活于进程堆/栈。

判据：
  256 字节且每个值恰好出现一次 = 标准 S 盒（KSA 后的置换）。
  找到后同页附近的其它 256 字节块也可能是密钥材料。

用法：python tools/mem_scan.py [进程名]
"""
import ctypes
import ctypes.wintypes as wt
import sys
import time

k32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
PAGE_NOACCESS = 0x01
WRITABLE = (0x04, 0x08, 0x40, 0x80)  # PAGE_READWRITE, WRITECOPY, EXECUTE_READWRITE, EXECUTE_WRITECOPY


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


k32.OpenProcess.restype = ctypes.c_void_p
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.VirtualQueryEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.POINTER(MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
k32.ReadProcessMemory.restype = wt.BOOL
k32.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.CloseHandle.argtypes = [ctypes.c_void_p]


def find_pid(name):
    out = []
    h = k32.CreateToolhelp32Snapshot(0x2, 0) if hasattr(k32, "CreateToolhelp32Snapshot") else None
    import subprocess
    r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                       capture_output=True, text=True, errors="ignore")
    for line in r.stdout.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == name.lower():
            try:
                out.append(int(parts[1]))
            except ValueError:
                pass
    return out


def scan(pid, max_region=64 * 1024 * 1024):
    h = k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not h:
        print(f"OpenProcess 失败 err={ctypes.get_last_error()}")
        return []
    addr = 0
    hits = []
    total = 0
    buf = ctypes.create_string_buffer(1)
    t0 = time.time()
    while addr < 0x7FFFFFFF:
        mbi = MEMORY_BASIC_INFORMATION()
        if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                  ctypes.sizeof(mbi)):
            break
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if (mbi.State == MEM_COMMIT and not (mbi.Protect & PAGE_GUARD)
                and mbi.Protect != PAGE_NOACCESS and 0 < size <= max_region):
            data = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t(0)
            if k32.ReadProcessMemory(h, ctypes.c_void_p(base), data, size,
                                     ctypes.byref(got)) and got.value:
                blob = data.raw[:got.value]
                total += len(blob)
                if len(blob) >= 256:
                    for off in range(0, len(blob) - 256):
                        w = blob[off:off + 256]
                        if len(set(w)) == 256:
                            hits.append((base + off, blob[off:off + 32].hex(" "),
                                         mbi.Protect, mbi.Type))
        addr = base + size
    k32.CloseHandle(h)
    print(f"扫描 {total/1048576:.1f} MB，用时 {time.time()-t0:.1f}s")
    return hits


def main():
    name = (sys.argv[1] if len(sys.argv) > 1 else "Mi Smart Mouse.exe")
    pids = find_pid(name)
    if not pids:
        print(f"未找到进程 {name}")
        return 1
    print(f"目标 PID: {pids}")
    all_hits = []
    for pid in pids:
        hits = scan(pid)
        print(f"PID {pid}: 命中 256 字节全排列 {len(hits)} 处")
        for a, head, prot, typ in hits[:20]:
            print(f"  0x{a:08X}  prot=0x{prot:X} type={typ}  {head}")
        all_hits.extend(hits)
    print(f"\n合计 {len(all_hits)} 处")
    if not all_hits:
        print("未发现 S 盒 -> 可能是每包临时生成（栈上），已随函数返回销毁。")
        print("这种情况下需要在解码瞬间抓取，需要 hook 能力。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
