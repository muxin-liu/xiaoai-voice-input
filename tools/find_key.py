"""在 asc_lib.dll 的数据段里暴力搜索 RC4 密钥。

原理：
  RC4 是流密码，同一密钥产生的密钥流固定。若 mmf_decrypt 每次调用都重置
  （反汇编已确认），那么用正确密钥解出来的所有包，首字节应集中在少数值
  （MMF 格式头），而错误密钥解出来是均匀分布的乱码。

判据：解密后首字节的香农熵，越低越可能是正确密钥。

用法：python tools/find_key.py
"""
import collections
import json
import math
import pathlib
import struct

DLL = pathlib.Path(r"C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll")
CAPS = sorted((pathlib.Path(__file__).parent / "capture").glob("cap_*.json"))
KEY_LENS = (16, 8, 32)


def parse_sections(path):
    d = path.read_bytes()
    e = struct.unpack_from("<I", d, 0x3C)[0]
    coff = e + 4
    nsec = struct.unpack_from("<H", d, coff + 2)[0]
    optsz = struct.unpack_from("<H", d, coff + 16)[0]
    opt = coff + 20
    sec = opt + optsz
    out = []
    for i in range(nsec):
        s = sec + i * 40
        name = d[s:s + 8].rstrip(b"\0").decode("ascii", "ignore")
        vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", d, s + 8)
        chars = struct.unpack_from("<I", d, s + 36)[0]
        out.append({"name": name, "vsize": vsize, "vaddr": vaddr,
                    "rawsize": rawsize, "rawptr": rawptr,
                    "exec": bool(chars & 0x20000000)})
    return d, out


def rc4_keystream(key, n):
    S = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + S[i] + key[i % klen]) & 0xFF
        S[i], S[j] = S[j], S[i]
    out = bytearray(n)
    i = j = 0
    for t in range(n):
        i = (i + 1) & 0xFF
        j = (j + S[i]) & 0xFF
        S[i], S[j] = S[j], S[i]
        out[t] = S[(S[i] + S[j]) & 0xFF]
    return out


def entropy(counts, total):
    return -sum((c / total) * math.log2(c / total) for c in counts if c)


def load_packets(limit=80):
    cap = CAPS[-1]
    raw = json.loads(cap.read_text("utf-8"))["packets"]
    pkts = [bytes.fromhex(h) for h in raw]
    audio = [p[10:-1] for p in pkts if len(p) > 12 and p[8] == 0xD0]
    return cap.name, audio[:limit]


def main():
    data, secs = parse_sections(DLL)
    print(f"asc_lib.dll 共 {len(secs)} 个节：")
    for s in secs:
        print(f"  {s['name']:<8} raw={s['rawsize']:>6}  vaddr=0x{s['vaddr']:X}  "
              f"{'可执行' if s['exec'] else '数据'}")

    capname, packets = load_packets()
    print(f"\n用 {capname} 的 {len(packets)} 个音频包做验证")
    print(f"每包长度 {len(packets[0])} 字节")

    results = []
    scanned = 0
    for sec in secs:
        if sec["exec"] or sec["rawsize"] < 64:
            continue  # 只扫数据段
        blob = data[sec["rawptr"]:sec["rawptr"] + sec["rawsize"]]
        for klen in KEY_LENS:
            if len(blob) < klen:
                continue
            for off in range(0, len(blob) - klen, 2):
                key = blob[off:off + klen]
                if len(set(key)) < klen // 2:
                    continue  # 重复字节太多的跳过
                if key.count(0) > klen // 2 or key.count(0xFF) > klen // 2:
                    continue
                scanned += 1
                ks = rc4_keystream(key, len(packets[0]))
                heads = collections.Counter()
                for p in packets:
                    heads[p[0] ^ ks[0]] += 1
                ent = entropy(heads.values(), len(packets))
                if ent < 2.2:  # 首字节明显集中才记录
                    results.append((ent, klen, off, key.hex(), heads.most_common(3)))

    print(f"\n扫描了 {scanned} 个候选密钥")
    print("=" * 72)
    if not results:
        print("没有找到能让首字节集中的密钥。")
        print("可能原因：")
        print("  1) 密钥不在数据段的静态区（运行时生成/认证派生）")
        print("  2) 每包使用不同密钥（带 nonce），相同密钥流假设不成立")
        print("  3) 加密不是纯 RC4，或 mmf_decrypt 前还有一层变换")
        return 1

    results.sort()
    print(f"命中 {len(results)} 个候选（按熵升序）：")
    for ent, klen, off, khex, top in results[:15]:
        print(f"  熵={ent:.2f}  len={klen}  off=0x{off:X}  key={khex}")
        print(f"       首字节分布: {top}")

    # 用最优候选试解，看数据是否变得"有结构"
    best = results[0]
    klen, khex = best[1], best[3]
    key = bytes.fromhex(khex)
    ks = rc4_keystream(key, len(packets[0]))
    print(f"\n最优候选 key={khex} 解密后前 3 包：")
    for p in packets[:3]:
        plain = bytes(a ^ b for a, b in zip(p, ks))
        print("   " + plain.hex(" "))
    return 0


if __name__ == "__main__":
    main()
