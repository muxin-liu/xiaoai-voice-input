"""32 位常驻解码服务：从 stdin 收 MMF 帧，解码后把 PCM 写回 stdout。

必须用 32 位解释器运行（tools/py32/python.exe）。

协议（小端）：
  请求： [4B 帧数 N] + N × [40B MMF 帧]
  响应： [4B 字节数 L] + L × [PCM int16 LE]

设计要点：
  - 常驻进程，避免每帧启动开销
  - 批量处理（N 帧一次），降低管道往返次数
  - 解码器状态需要顺序，不能乱序或重复
"""
import ctypes
import os
import pathlib
import struct
import sys

# 优先用随包携带的 asc_lib.dll（打包后与 decode_service.py 同目录），
# 其次回退到官方软件安装目录。这样用户无需安装/运行小米官方软件。
_HERE = pathlib.Path(__file__).resolve().parent
_CANDIDATES = (
    pathlib.Path(os.environ.get("XIAOAI_ASC_DLL", "")),
    _HERE / "asc_lib.dll",
    pathlib.Path(r"C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll"),
)
DLL_PATH = next((p for p in _CANDIDATES if str(p) and p.is_file()), _CANDIDATES[2])
PKT = 40
SAMPLES = 320
MODE = 1
PCM_BYTES = SAMPLES * 2


def main():
    dll = ctypes.WinDLL(str(DLL_PATH))
    dll.ASC_Decoder_Init.argtypes = [ctypes.c_short]
    dll.ASC_Decoder_Init.restype = ctypes.c_short
    dll.ASC_Decoder.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_short]
    dll.ASC_Decoder.restype = ctypes.c_short

    r = dll.ASC_Decoder_Init(MODE)
    sys.stderr.write(f"[decoder] init({MODE})={r} ready\n")
    sys.stderr.flush()

    inp = sys.stdin.buffer
    out = sys.stdout.buffer
    inbuf = ctypes.create_string_buffer(PKT)
    outbuf = ctypes.create_string_buffer(PCM_BYTES * 2)

    # 通知主进程已就绪
    out.write(struct.pack("<I", 0))
    out.flush()

    while True:
        head = inp.read(4)
        if len(head) < 4:
            break
        n = struct.unpack("<I", head)[0]
        if n == 0:
            break
        payload = inp.read(n * PKT)
        if len(payload) < n * PKT:
            break

        pcm = bytearray()
        for i in range(n):
            off = i * PKT
            ctypes.memmove(inbuf, payload[off:off + PKT], PKT)
            got = dll.ASC_Decoder(inbuf, outbuf, SAMPLES, MODE)
            if got > 0:
                pcm.extend(outbuf.raw[:got * 2])

        out.write(struct.pack("<I", len(pcm)))
        out.write(bytes(pcm))
        out.flush()


if __name__ == "__main__":
    main()
