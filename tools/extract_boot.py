#!/usr/bin/env python3
"""仅使用同目录的 kernel.json 下载并还原 boot.img。"""

from __future__ import annotations

import argparse
import bz2
import io
import json
import lzma
import struct
import subprocess
import time
from pathlib import Path

CURL_UA = "curl/8.0.0"
DEFAULT_BLOCK_SIZE = 4096


def fetch_range(url: str, start: int, end: int) -> bytes:
    """用 curl 通过 HTTP Range 下载闭区间 [start, end]。"""
    byte_range = f"{start}-{end}"
    expected = end - start + 1
    command = [
        "curl", "-sS", "--fail-with-body", "-L",
        "--max-time", "120",
        "-A", CURL_UA,
        "-r", byte_range,
        url,
    ]
    last_error = None
    for attempt in range(4):
        result = subprocess.run(command, capture_output=True)
        if result.returncode == 0:
            if len(result.stdout) == expected:
                return result.stdout
            last_error = RuntimeError(
                f"Range {byte_range} 返回 {len(result.stdout)} 字节，期望 {expected}"
            )
        else:
            detail = result.stderr.decode(errors="ignore").strip()
            last_error = RuntimeError(
                f"curl 失败 exit={result.returncode}: {detail}"
            )
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"下载失败: {last_error}")


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def parse_pb(buf: bytes) -> dict[int, list]:
    pos = 0
    fields: dict[int, list] = {}
    while pos < len(buf):
        tag, pos = read_varint(buf, pos)
        field_number = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            value, pos = read_varint(buf, pos)
        elif wire_type == 2:
            length, pos = read_varint(buf, pos)
            value = buf[pos:pos + length]
            pos += length
        elif wire_type == 1:
            value = buf[pos:pos + 8]
            pos += 8
        elif wire_type == 5:
            value = buf[pos:pos + 4]
            pos += 4
        else:
            raise RuntimeError(f"不支持的 protobuf wire type: {wire_type}")
        fields.setdefault(field_number, []).append(value)
    return fields


def parse_payload_meta(meta: bytes) -> tuple[dict[int, list], int, int]:
    if len(meta) < 24 or meta[:4] != b"CrAU":
        raise RuntimeError("不是有效的 payload（缺少 CrAU 头）")
    _, manifest_len, signature_len = struct.unpack(">QQI", meta[4:24])
    if 24 + manifest_len > len(meta):
        raise RuntimeError("payload 元数据长度不足")
    manifest = parse_pb(meta[24:24 + manifest_len])
    block_size = manifest.get(3, [DEFAULT_BLOCK_SIZE])[0]
    abs_data_off = 24 + manifest_len + signature_len
    return manifest, block_size, abs_data_off


def find_boot_ops(manifest: dict[int, list]) -> list[dict[int, list]]:
    for partition_raw in manifest.get(13, []):
        partition = parse_pb(partition_raw)
        name = partition.get(1, [b""])[0].decode(errors="ignore")
        if name == "boot":
            return [parse_pb(op) for op in partition.get(8, [])]
    raise RuntimeError("payload 中找不到 boot 分区")


def extract_boot(entry: dict) -> bytes:
    url = entry["url"]
    payload_offset = int(entry["payload_offset"])
    metadata_size = int(entry["metadata_size"])

    meta = fetch_range(
        url,
        payload_offset,
        payload_offset + metadata_size - 1,
    )
    manifest, block_size, abs_data_off = parse_payload_meta(meta)
    ops = find_boot_ops(manifest)

    spans = []
    for op in ops:
        data_len = op.get(3, [0])[0]
        if data_len > 0:
            data_off = op.get(2, [0])[0]
            spans.append((data_off, data_off + data_len))

    if spans:
        min_off = min(start for start, _ in spans)
        max_end = max(end for _, end in spans)
        total_dl = max_end - min_off
    else:
        min_off = max_end = total_dl = 0

    if total_dl > 0:
        blob_start = payload_offset + abs_data_off + min_off
        blob = fetch_range(url, blob_start, blob_start + total_dl - 1)
    else:
        blob = b""

    output = io.BytesIO()
    for op in ops:
        op_type = op.get(1, [0])[0]
        data_off = op.get(2, [0])[0]
        data_len = op.get(3, [0])[0]

        if 6 not in op:
            raise RuntimeError("payload op 缺少 target offset")
        ext = parse_pb(op[6][0])
        dst_off = ext.get(1, [0])[0] * block_size
        num_blocks = ext.get(2, [0])[0]

        output.seek(dst_off)
        if data_len == 0:
            output.write(b"\x00" * (num_blocks * block_size))
            continue

        chunk = blob[data_off - min_off:data_off - min_off + data_len]
        if len(chunk) != data_len:
            raise RuntimeError("下载的数据块长度不正确")

        if op_type == 0:
            data = chunk
        elif op_type == 1:
            data = bz2.decompress(chunk)
        elif op_type == 8 or chunk.startswith(b"\xfd7zXZ\x00"):
            data = lzma.decompress(chunk)
        else:
            raise RuntimeError(f"不支持的 payload op_type: {op_type}")

        output.write(data)

    return output.getvalue()


def pick_entry(entries: list[dict], selector: str | None) -> dict:
    if not entries:
        raise SystemExit("kernel.json 中没有记录")
    if selector is None:
        return entries[0]

    for entry in entries:
        if str(entry.get("version_id")) == selector:
            return entry
    for entry in entries:
        if entry.get("version") == selector:
            return entry

    matches = [
        entry for entry in entries
        if selector.lower() in str(entry.get("kernel", "")).lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SystemExit(f"找不到匹配的记录: {selector}")
    raise SystemExit(
        f"kernel 匹配到 {len(matches)} 条记录，请改用 version_id 或更具体的字符串"
    )


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="从 kernel.json 下载并还原 boot.img")
    parser.add_argument(
        "selector",
        nargs="?",
        help="version_id、version 或 kernel 子串；省略时取第一条记录",
    )
    parser.add_argument(
        "--kernel-json",
        default=str(script_dir / "kernel.json"),
        help="kernel.json 路径（默认脚本同目录）",
    )
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="输出文件（默认脚本同目录 boot_v<version_id>.img）",
    )
    args = parser.parse_args()

    entries = json.loads(Path(args.kernel_json).read_text(encoding="utf-8"))
    entry = pick_entry(entries, args.selector)

    for key in ("version_id", "url", "payload_offset", "metadata_size"):
        if key not in entry:
            raise SystemExit(f"kernel.json 记录缺少字段: {key}")

    image = extract_boot(entry)
    output = Path(args.output) if args.output else script_dir / f"boot_v{entry['version_id']}.img"
    output.write_bytes(image)

    print(f"version_id={entry['version_id']} version={entry.get('version')}")
    print(f"已写出 {output}（{len(image)} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
