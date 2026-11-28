"""32 位 Python 解码器：加载 asc_lib.dll，把 MMF 帧解成 PCM。

必须用 32 位解释器运行（tools/py32/python.exe），因为 asc_lib.dll 是 PE32。

用法：tools/py32/python.exe tools/decode32.py <in.bin> <out.pcm>
"""
import ctypes
import pathlib
import sys

DLL_PATH = r"C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll"
PKT = 40
SAMPLES = 320
MODE = 1


def main():
    src = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "C:/Temp/full.bin")
    dst = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else "C:/Temp/py32.pcm")

    dll = ctypes.WinDLL(DLL_PATH)
    dll.ASC_Decoder_Init.argtypes = [ctypes.c_short]
    dll.ASC_Decoder_Init.restype = ctypes.c_short
    dll.ASC_Decoder.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_short]
    dll.ASC_Decoder.restype = ctypes.c_short

    r = dll.ASC_Decoder_Init(MODE)
    print(f"Init({MODE}) = {r}")

    blob = src.read_bytes()
    n_pkt = len(blob) // PKT
    print(f"{src} : {len(blob)} bytes = {n_pkt} packets")

    inbuf = ctypes.create_string_buffer(PKT)
    outbuf = ctypes.create_string_buffer(SAMPLES * 2 * 2)
    out = bytearray()
    ok = 0
    for i in range(n_pkt):
        off = i * PKT
        ctypes.memmove(inbuf, blob[off:off + PKT], PKT)
        n = dll.ASC_Decoder(inbuf, outbuf, SAMPLES, MODE)
        if n > 0:
            ok += 1
            out.extend(outbuf.raw[: n * 2])

    dst.write_bytes(bytes(out))
    print(f"decoded {ok}/{n_pkt} packets -> {len(out)} bytes ({len(out)/2/16000:.2f}s)")

    if out:
        import struct
        vals = struct.unpack(f"<{len(out)//2}h", bytes(out))
        peak = max(abs(v) for v in vals)
        sq = sum(v * v for v in vals) / len(vals)
        print(f"peak={peak} rms={sq**0.5:.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
