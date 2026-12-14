"""Payload / boot 镜像解析（纯函数，不直接联网）。"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import re
import struct
import subprocess
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from .config import CURL_UA  # noqa: F401  (保留导入给旧调用方/测试使用)


class PayloadError(ValueError):
    """payload / ZIP 解析失败。"""


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def parse_pb(buf: bytes) -> dict[int, list]:
    pos, fields = 0, {}
    while pos < len(buf):
        tag, pos = read_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, pos = read_varint(buf, pos)
        elif wt == 2:
            ln, pos = read_varint(buf, pos)
            v = buf[pos : pos + ln]
            pos += ln
        elif wt == 1:
            v = buf[pos : pos + 8]
            pos += 8
        elif wt == 5:
            v = buf[pos : pos + 4]
            pos += 4
        else:
            raise PayloadError(f"Unsupported wire type {wt}")
        fields.setdefault(fn, []).append(v)
    return fields


def _decompress_lz4(data: bytes) -> bytes:
    try:
        return subprocess.run(
            ["lz4", "-dc"], input=data, capture_output=True, check=True
        ).stdout
    except Exception as exc:
        raise PayloadError("内核为 LZ4 压缩，需要安装 lz4 命令") from exc


def extract_kernel_from_image(img: bytes) -> str:
    if img[:8] != b"ANDROID!":
        raise PayloadError("boot 镜像魔数不是 ANDROID!")
    if len(img) < 40:
        raise PayloadError("boot 镜像过短")
    ksz = struct.unpack_from("<I", img, 8)[0]
    # boot v0-v2 的 kernel 位于 page_size 偏移；v3/v4 固定 4096
    page_size = struct.unpack_from("<I", img, 36)[0]
    k_off = page_size if page_size in (2048, 4096, 8192, 16384, 32768, 65536) else 4096
    k = img[k_off : k_off + ksz]
    if not k:
        raise PayloadError("boot 镜像中没有内核数据")
    if k[:2] == b"\x1f\x8b":
        try:
            k = gzip.decompress(k)
        except Exception as exc:
            raise PayloadError(f"内核 gzip 解压失败: {exc}") from exc
    elif k[:4].hex() in ("02214c18", "04224d18"):
        k = _decompress_lz4(k)
    m = re.search(rb"Linux version [^\x00\n]{10,300}", k)
    if not m:
        raise PayloadError("内核数据中没有 Linux version 字符串")
    return m.group(0).decode(errors="ignore")


def parse_version_mbn(text: str) -> tuple[str, str]:
    ver_str = text.strip()
    parts = ver_str.split(None, 1)
    if not parts:
        return "", ""
    model = parts[0]
    version = parts[1].strip() if len(parts) > 1 else ""
    return model, version


def parse_software_ver(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "base_version:" in line:
            return line.split("base_version:", 1)[1].strip()
        return line
    return ""


def read_zip_versions(
    total: int,
    fetch_range: Callable[[str], bytes],
) -> dict[str, str]:
    """通过 Range 读取 ZIP 中央目录中的 VERSION.mbn / SOFTWARE_VER.mbn。

    fetch_range 接收 curl 风格区间字符串（如 "0-99"），返回对应字节。
    返回的 key 为大写文件名。
    """

    tail_start = max(0, total - 65536)
    tail = fetch_range(f"{tail_start}-{total - 1}")
    ep = tail.rfind(b"PK\x05\x06")
    if ep == -1:
        raise PayloadError("ZIP 尾部找不到 EOCD")
    try:
        cs, co = struct.unpack_from("<II", tail, ep + 12)
        if co == 0xFFFFFFFF or cs == 0xFFFFFFFF:
            lp = tail.rfind(b"PK\x06\x07", 0, ep)
            if lp == -1:
                raise PayloadError("ZIP64 locator 缺失")
            z64_off = struct.unpack_from("<Q", tail, lp + 8)[0]
            z64 = fetch_range(f"{z64_off}-{z64_off + 55}")
            cs, co = struct.unpack_from("<QQ", z64, 40)
    except struct.error as exc:
        raise PayloadError(f"ZIP EOCD 解析失败: {exc}") from exc

    cd = fetch_range(f"{co}-{co + cs - 1}")
    p, out = 0, {}
    while p + 46 <= len(cd) and cd[p : p + 4] == b"PK\x01\x02":
        m = struct.unpack_from("<H", cd, p + 10)[0]
        csz, usz = struct.unpack_from("<II", cd, p + 20)
        fl, el, cl = struct.unpack_from("<HHH", cd, p + 28)
        lo = struct.unpack_from("<I", cd, p + 42)[0]
        fn = cd[p + 46 : p + 46 + fl].decode(errors="ignore")
        if fn.upper().endswith(("VERSION.MBN", "SOFTWARE_VER.MBN")):
            if lo == 0xFFFFFFFF or csz == 0xFFFFFFFF or usz == 0xFFFFFFFF:
                ex = cd[p + 46 + fl : p + 46 + fl + el]
                ep2 = 0
                while ep2 + 4 <= len(ex):
                    eid, esz = struct.unpack_from("<HH", ex, ep2)
                    if eid == 0x0001:
                        vals = list(struct.unpack_from(f"<{esz // 8}Q", ex, ep2 + 4))
                        idx = 1 if usz == 0xFFFFFFFF else 0
                        if csz == 0xFFFFFFFF:
                            csz = vals[idx]
                            idx += 1
                        if lo == 0xFFFFFFFF:
                            lo = vals[idx]
                        break
                    ep2 += 4 + esz
            lf = fetch_range(f"{lo}-{lo + 512 + csz}")
            try:
                lfl, lel = struct.unpack_from("<HH", lf, 26)
                raw = lf[30 + lfl + lel : 30 + lfl + lel + csz]
                data = raw if m == 0 else zlib.decompress(raw, -15)
            except Exception as exc:
                raise PayloadError(f"ZIP 本地文件头解析失败 {fn}: {exc}") from exc
            out[fn.upper()] = data.decode(errors="ignore").strip()
        p += 46 + fl + el + cl
    if not out:
        raise PayloadError("ZIP 中没有 VERSION.mbn / SOFTWARE_VER.mbn")
    return out


@dataclass
class PayloadInfo:
    manifest: dict[int, list]
    block_size: int
    abs_data_off: int
    meta_len: int
    sig_len: int


@dataclass
class PartPlan:
    ops: list[dict[int, list]]
    min_off: int
    max_end: int

    @property
    def total_dl(self) -> int:
        return self.max_end - self.min_off


def parse_payload_meta(meta: bytes) -> PayloadInfo:
    if len(meta) < 24 or meta[:4] != b"CrAU":
        raise PayloadError("不是有效的 payload（缺少 CrAU 头）")
    try:
        _, mlen, slen = struct.unpack(">QQI", meta[4:24])
    except struct.error as exc:
        raise PayloadError(f"payload 头解析失败: {exc}") from exc
    # filelist 的 metadataSize 只覆盖 24 字节头 + manifest，不含签名；
    # 签名长度只用于计算数据区起点，不要求已下载签名内容。
    if 24 + mlen > len(meta):
        raise PayloadError("payload 元数据长度超出响应范围")
    manifest = parse_pb(meta[24 : 24 + mlen])
    block_size = manifest.get(3, [4096])[0]
    return PayloadInfo(
        manifest=manifest,
        block_size=block_size,
        abs_data_off=24 + mlen + slen,
        meta_len=mlen,
        sig_len=slen,
    )


def plan_part(info: PayloadInfo, part: str) -> PartPlan:
    target_ops = None
    for p_raw in info.manifest.get(13, []):
        try:
            p = parse_pb(p_raw)
            name = p.get(1, [b""])[0].decode(errors="ignore")
        except Exception:
            continue
        if name == part:
            target_ops = [parse_pb(o) for o in p.get(8, [])]
            break
    if target_ops is None:
        raise PayloadError(f"未找到分区: {part}")
    spans = [(o[2][0], o[3][0]) for o in target_ops if o.get(3, [0])[0] > 0]
    if not spans:
        # 全是 d_len=0 的填充，也需要生成镜像；给一个空 blob 区间。
        return PartPlan(ops=target_ops, min_off=0, max_end=0)
    return PartPlan(
        ops=target_ops,
        min_off=min(s[0] for s in spans),
        max_end=max(s[0] + s[1] for s in spans),
    )


def build_part_image(plan: PartPlan, blob: bytes, block_size: int) -> bytes:
    buf = io.BytesIO()
    for op in plan.ops:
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
        chunk = blob[d_off - plan.min_off : d_off - plan.min_off + d_len]
        if op_type == 0:
            buf.write(chunk)
        elif op_type == 1:
            buf.write(bz2.decompress(chunk))
        elif op_type == 8 or chunk.startswith(b"\xfd7zXZ\x00"):
            buf.write(lzma.decompress(chunk))
        else:
            raise PayloadError(f"未知 op_type={op_type}")
    return buf.getvalue()


def extract_part(
    fetch_range: Callable[[str], bytes],
    payload_offset: int,
    metadata_size: int,
    part: str,
    progress: Callable[[dict], None] | None = None,
) -> bytes:
    meta = fetch_range(f"{payload_offset}-{payload_offset + metadata_size - 1}")
    info = parse_payload_meta(meta)
    plan = plan_part(info, part)
    if progress:
        progress(
            {
                "part": part,
                "meta_size": metadata_size,
                "total_dl": plan.total_dl,
                "block_size": info.block_size,
                "ops": len(plan.ops),
            }
        )
    if plan.total_dl > 0:
        start = payload_offset + info.abs_data_off + plan.min_off
        end = start + plan.total_dl - 1
        blob = fetch_range(f"{start}-{end}")
    else:
        blob = b""
    return build_part_image(plan, blob, info.block_size)
