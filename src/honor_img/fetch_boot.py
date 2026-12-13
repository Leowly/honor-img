import argparse, bz2, lzma, re, struct, subprocess, zlib

HOST = "update-mobile.hihonorcdn.com"
UA = "curl/8.0.0"

def curl_get(url, byte_range=None):
    cmd = ["curl", "-sL", "--retry", "3", "-A", UA]
    if byte_range:
        cmd += ["-r", byte_range]
    cmd.append(url)
    return subprocess.run(cmd, capture_output=True, check=True).stdout

def read_varint(buf, pos):
    val = shift = 0
    while True:
        b = buf[pos]; pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7

def parse_pb(buf):
    pos, fields = 0, {}
    while pos < len(buf):
        tag, pos = read_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, pos = read_varint(buf, pos)
        elif wt == 2:
            ln, pos = read_varint(buf, pos)
            v = buf[pos:pos + ln]; pos += ln
        elif wt == 1:
            v = buf[pos:pos + 8]; pos += 8
        elif wt == 5:
            v = buf[pos:pos + 4]; pos += 4
        else:
            raise ValueError(f"Unsupported wire type {wt}")
        fields.setdefault(fn, []).append(v)
    return fields

def main():
    ap = argparse.ArgumentParser(description="远程单独提取荣耀固件的 boot.img / init_boot.img")
    ap.add_argument("version_id", type=int, help="例如 967288")
    ap.add_argument("--part", default="boot", help="分区名，默认 boot（也可填 init_boot）")
    ap.add_argument("--out", default="", help="输出文件名，默认 <part>_v<id>.img")
    args = ap.parse_args()

    base_url = f"http://{HOST}/TDS/data/bl/files/v{args.version_id}/f1/full"
    xml = curl_get(f"{base_url}/filelist.xml").decode("utf-8", errors="ignore")
    p_off = int(re.search(r"<payloadOffset>(\d+)</payloadOffset>", xml).group(1))
    m_size = int(re.search(r"<metadataSize>(\d+)</metadataSize>", xml).group(1))
    spath = re.search(r"<spath>([^<]+)</spath>", xml).group(1)
    zip_url = f"{base_url}/{spath}"

    print(f"1. 拉取 payload 元数据头 ({m_size / 1024:.1f} KB)...")
    meta = curl_get(zip_url, f"{p_off}-{p_off + m_size - 1}")
    assert meta[:4] == b"CrAU", "不是有效的 payload"
    _, mlen, slen = struct.unpack(">QQI", meta[4:24])
    abs_data_off = p_off + 24 + mlen + slen
    manifest = parse_pb(meta[24 : 24 + mlen])
    block_size = manifest.get(3, [4096])[0]

    target_ops = None
    for p_raw in manifest.get(13, []):
        part = parse_pb(p_raw)
        if part[1][0].decode() == args.part:
            target_ops = [parse_pb(o) for o in part.get(8, [])]
            break
    assert target_ops, f"未找到分区: {args.part}"

    spans = [(o[2][0], o[3][0]) for o in target_ops if o.get(3, [0])[0] > 0]
    min_off = min(s[0] for s in spans)
    max_end = max(s[0] + s[1] for s in spans)
    total_dl = max_end - min_off
    print(f"2. 仅下载 {args.part} 分区数据 ({total_dl / 1048576:.2f} MB)...")
    blob = curl_get(zip_url, f"{abs_data_off + min_off}-{abs_data_off + max_end - 1}")

    out_file = args.out or f"{args.part}_v{args.version_id}.img"
    with open(out_file, "wb") as out:
        for op in target_ops:
            op_type = op.get(1, [0])[0]
            d_off = op.get(2, [0])[0]
            d_len = op.get(3, [0])[0]
            ext = parse_pb(op[6][0])
            dst_off = ext.get(1, [0])[0] * block_size
            num_blocks = ext.get(2, [0])[0]
            out.seek(dst_off)
            if d_len == 0:
                out.write(b"\x00" * (num_blocks * block_size))
                continue
            chunk = blob[d_off - min_off : d_off - min_off + d_len]
            if op_type == 0:
                out.write(chunk)
            elif op_type == 1:
                out.write(bz2.decompress(chunk))
            elif op_type == 8 or chunk.startswith(b"\xfd7zXZ\x00"):
                out.write(lzma.decompress(chunk))
            else:
                raise ValueError(f"未知 op_type={op_type}")

    print(f"3. 提取完成: {out_file}")
    if args.part == "boot":
        d = open(out_file, "rb").read()
        if d[:8] == b"ANDROID\x21":
            ksz = struct.unpack_from("<I", d, 8)[0]
            k = d[4096 : 4096 + ksz]
            m = re.search(rb"Linux version [^\x00\n]{10,300}", k)
            if m:
                print("   内核版本:", m.group(0).decode(errors="ignore"))

if __name__ == "__main__":
    main()
