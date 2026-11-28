"""反汇编 asc_lib.dll 的关键导出函数，推断参数与调用方式。

目标函数：mmf_decrypt / ASC_Decoder_Init / ASC_Decoder
只看函数入口的前若干条指令，足以判断：
  - 参数个数与用途（rcx/rdx/r8/r9）
  - 是否调用了外部 API（memcpy/malloc/其它库函数）
  - 有无明显常量（采样率、密钥长度等）
"""
import pathlib
import struct
import sys

import capstone

DLL = pathlib.Path(r"C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll")


def parse_pe(path):
    d = path.read_bytes()
    e = struct.unpack_from("<I", d, 0x3C)[0]
    assert d[e:e + 4] == b"PE\0\0"
    coff = e + 4
    nsec = struct.unpack_from("<H", d, coff + 2)[0]
    optsz = struct.unpack_from("<H", d, coff + 16)[0]
    opt = coff + 20
    magic = struct.unpack_from("<H", d, opt)[0]
    plus = magic == 0x20B          # 0x20B=PE32+, 0x10B=PE32
    dd = opt + (112 if plus else 96)
    exp_rva, _ = struct.unpack_from("<II", d, dd)
    base = struct.unpack_from("<Q", d, opt + 24)[0] if plus \
        else struct.unpack_from("<I", d, opt + 28)[0]

    sec = opt + optsz
    secs = []
    for i in range(nsec):
        s = sec + i * 40
        vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", d, s + 8)
        secs.append((vaddr, vsize, rawptr, rawsize))

    def r2o(r):
        for va, vs, rp, rs in secs:
            if va <= r < va + max(vs, rs):
                return rp + (r - va)
        return None

    off = r2o(exp_rva)
    nnames = struct.unpack_from("<I", d, off + 24)[0]
    names_rva = struct.unpack_from("<I", d, off + 32)[0]
    funcs_rva = struct.unpack_from("<I", d, off + 28)[0]
    ords_rva = struct.unpack_from("<I", d, off + 36)[0]
    no, fo = r2o(names_rva), r2o(funcs_rva)
    out = {}
    for i in range(nnames):
        nr = struct.unpack_from("<I", d, no + i * 4)[0]
        o = r2o(nr)
        end = d.index(b"\0", o)
        name = d[o:end].decode("ascii", "ignore")
        frva = struct.unpack_from("<I", d, fo + i * 4)[0]
        out[name] = frva
    return d, out, r2o, base, plus


def main():
    data, funcs, r2o, base, plus = parse_pe(DLL)
    mode = capstone.CS_MODE_64 if plus else capstone.CS_MODE_32
    md = capstone.Cs(capstone.CS_ARCH_X86, mode)
    md.detail = True
    print(f"架构: {'PE32+ (x64)' if plus else 'PE32 (x86)'}  ImageBase=0x{base:X}")

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    count = 45
    for a in sys.argv[1:]:
        if a.startswith("--count="):
            count = int(a.split("=")[1])
    targets = args or ["mmf_decrypt", "ASC_Decoder_Init", "ASC_Decoder"]
    for name in targets:
        rva = funcs.get(name)
        if rva is None:
            print(f"\n### {name}: 未找到")
            continue
        off = r2o(rva)
        print(f"\n{'='*70}\n### {name}  RVA=0x{rva:X}\n{'-'*70}")
        code = data[off:off + count * 8 + 64]
        n = 0
        for ins in md.disasm(code, base + rva):
            mark = ""
            if ins.mnemonic == "call":
                mark = "   ; 调用"
            elif ins.mnemonic in ("ret", "retn"):
                mark = "   ; 返回"
            print(f"  0x{ins.address:08X}  {ins.mnemonic:<7} {ins.op_str}{mark}")
            n += 1
            if n >= count or ins.mnemonic.startswith("ret"):
                break


if __name__ == "__main__":
    main()
