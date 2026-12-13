import argparse
import bz2
import gzip
import io
import json
import lzma
import os
import re
import struct
import subprocess
import threading
import time

HOST = "update-mobile.hihonorcdn.com"
UA = "curl/8.0.0"
FIELDS = ("versionID", "kernel", "model", "version")

LOCK = threading.Lock()
RATE_LOCK = threading.Lock()
NEXT_REQ_TIME = 0.0
REQ_INTERVAL = 0.25  # 默认每 0.25s 发一个请求


def wait_rate_slot():
    global NEXT_REQ_TIME
    with RATE_LOCK:
        now = time.monotonic()
        slot = max(now, NEXT_REQ_TIME)
        NEXT_REQ_TIME = slot + REQ_INTERVAL
    delay = slot - now
    if delay > 0:
        time.sleep(delay)


def curl_get(url, byte_range=None):
    url = url.replace("http://", "https://", 1)
    for i in range(3):
        wait_rate_slot()
        cmd = ["curl", "-sL", "--retry", "3", "--retry-all-errors", "--max-time", "120", "-A", UA]
        if byte_range:
            cmd += ["-r", byte_range]
        cmd.append(url)
        try:
            return subprocess.run(cmd, capture_output=True, check=True).stdout
        except subprocess.CalledProcessError:
            if i == 2:
                raise
            time.sleep(2 * (i + 1))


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
            v = buf[pos : pos + ln]; pos += ln
        elif wt == 1:
            v = buf[pos : pos + 8]; pos += 8
        elif wt == 5:
            v = buf[pos : pos + 4]; pos += 4
        else:
            raise ValueError(f"Unsupported wire type {wt}")
        fields.setdefault(fn, []).append(v)
    return fields


def extract_kernel_str(url, p_off, m_size):
    meta = curl_get(url, f"{p_off}-{p_off + m_size - 1}")
    if meta[:4] != b"CrAU":
        return ""
    _, mlen, slen = struct.unpack(">QQI", meta[4:24])
    abs_data_off = p_off + 24 + mlen + slen
    manifest = parse_pb(meta[24 : 24 + mlen])
    block_size = manifest.get(3, [4096])[0]

    target_ops = None
    for p_raw in manifest.get(13, []):
        part = parse_pb(p_raw)
        if part[1][0].decode() == "boot":
            target_ops = [parse_pb(o) for o in part.get(8, [])]
            break
    if not target_ops:
        return ""

    spans = [(o[2][0], o[3][0]) for o in target_ops if o.get(3, [0])[0] > 0]
    min_off = min(s[0] for s in spans)
    max_end = max(s[0] + s[1] for s in spans)
    blob = curl_get(url, f"{abs_data_off + min_off}-{abs_data_off + max_end - 1}")

    buf = io.BytesIO()
    for op in target_ops:
        op_type = op.get(1, [0])[0]
        d_off = op.get(2, [0])[0]
        d_len = op.get(3, [0])[0]
        ext = parse_pb(op[6][0])
        dst_off = ext.get(1, [0])[0] * block_size
        num_blocks = ext.get(2, [0])[0]
        buf.seek(dst_off)
        if d_len == 0:
            buf.write(b"\x00" * (num_blocks * block_size))
            continue
        chunk = blob[d_off - min_off : d_off - min_off + d_len]
        if op_type == 0:
            buf.write(chunk)
        elif op_type == 1:
            buf.write(bz2.decompress(chunk))
        elif op_type == 8 or chunk.startswith(b"\xfd7zXZ\x00"):
            buf.write(lzma.decompress(chunk))

    img = buf.getvalue()
    if img[:8] != b"ANDROID!":
        return ""
    ksz = struct.unpack_from("<I", img, 8)[0]
    # boot v0-v2 的 kernel 位于 page_size 偏移；v3/v4 固定 4096
    page_size = struct.unpack_from("<I", img, 36)[0]
    k_off = page_size if page_size in (2048, 4096, 8192, 16384, 32768, 65536) else 4096
    k = img[k_off : k_off + ksz]
    if k[:2] == b"\x1f\x8b":
        k = gzip.decompress(k)
    elif k[:4].hex() in ("02214c18", "04224d18"):
        try:
            k = subprocess.run(["lz4", "-dc"], input=k, capture_output=True, check=True).stdout
        except Exception:
            return "[LZ4 compressed - install lz4]"

    m = re.search(rb"Linux version [^\x00\n]{10,300}", k)
    return m.group(0).decode(errors="ignore") if m else ""


def query_single(vid):
    base = f"http://{HOST}/TDS/data/bl/files/v{vid}/f1/full"
    xml = curl_get(f"{base}/filelist.xml").decode("utf-8", errors="ignore")
    p_off = int(re.search(r"<payloadOffset>(\d+)</payloadOffset>", xml).group(1))
    m_size = int(re.search(r"<metadataSize>(\d+)</metadataSize>", xml).group(1))
    spath = re.search(r"<spath>([^<]+)</spath>", xml).group(1)
    kver = extract_kernel_str(f"{base}/{spath}", p_off, m_size)
    print(f"v{vid} => {kver or '未提取到内核版本'}")


def batch_from_packages(pkg_path, out_path):
    pkgs = json.load(open(pkg_path, encoding="utf-8"))
    existing = {}
    if os.path.exists(out_path):
        for row in json.load(open(out_path, encoding="utf-8")):
            if "versionID" in row:
                existing[row["versionID"]] = row

    tasks = []
    for p in pkgs:
        cur = existing.get(p["version_id"], {})
        if any(k not in cur for k in FIELDS):
            tasks.append((p, cur))

    print(f"共 {len(pkgs)} 条，跳过已完整 {len(pkgs) - len(tasks)} 条，待处理 {len(tasks)} 条（每 {REQ_INTERVAL:.2f}s 发射一个动态线程）", flush=True)
    if not tasks:
        return

    def save_atomic():
        rows = sorted(existing.values(), key=lambda x: x.get("versionID", 0), reverse=True)
        tmp = f"{out_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        os.replace(tmp, out_path)

    done_cnt = 0

    def worker(p, cur):
        nonlocal done_cnt
        vid = p["version_id"]
        item = {
            "versionID": vid,
            "kernel": cur.get("kernel") or "",
            "model": cur.get("model") or p.get("model") or "",
            "version": cur.get("version") or p.get("version") or "",
        }
        try:
            if not item["kernel"] and p.get("payload_offset") and p.get("metadata_size"):
                try:
                    item["kernel"] = extract_kernel_str(p["url"], p["payload_offset"], p["metadata_size"])
                except Exception as e:
                    print(f"v{vid} 提取失败，3s 后重试一次: {e}", flush=True)
                    time.sleep(3)
                    item["kernel"] = extract_kernel_str(p["url"], p["payload_offset"], p["metadata_size"])
            with LOCK:
                done_cnt += 1
                existing[vid] = item
                save_atomic()
                print(f"[{done_cnt}/{len(tasks)}] (活跃线程:{threading.active_count()}) v{vid} | {item['model']} {item['version']} -> {item['kernel'] or '空'}", flush=True)
        except Exception as e:
            with LOCK:
                done_cnt += 1
                print(f"[{done_cnt}/{len(tasks)}] v{vid} 失败: {e}", flush=True)

    threads = []
    try:
        for p, cur in tasks:
            t = threading.Thread(target=worker, args=(p, cur), daemon=True)
            t.start()
            threads.append(t)
            time.sleep(REQ_INTERVAL * 2)  # 每个任务含两次 HTTP 请求，主线程按 2 倍间隔发射，全局保持均匀频率
    except KeyboardInterrupt:
        print("\n停止发射新任务，等待已在运行的线程收尾保存...", flush=True)
    finally:
        for t in threads:
            t.join()
        print("全部线程已收尾退出。", flush=True)


def main():
    global REQ_INTERVAL
    ap = argparse.ArgumentParser(description="动态线程 + 均匀限速提取荣耀内核版本")
    ap.add_argument("--id", type=int, help="单查指定 versionID，不写任何文件")
    ap.add_argument("--packages", default="packages.json", help="输入的 packages.json 路径")
    ap.add_argument("--out", default="versionID-kernel.json", help="输出 JSON 路径")
    ap.add_argument("--rate", type=float, default=4.0, help="每秒最多发起几次 HTTP 请求（默认 4.0 即 0.25s 间隔）")
    args = ap.parse_args()

    REQ_INTERVAL = 1.0 / max(args.rate, 0.1)
    if args.id:
        query_single(args.id)
    else:
        batch_from_packages(args.packages, args.out)


if __name__ == "__main__":
    main()
