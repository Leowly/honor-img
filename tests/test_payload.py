import bz2
import gzip
import io
import lzma
import struct
import zipfile

import pytest

from honor_img.payload import (
    PayloadError,
    build_part_image,
    extract_kernel_from_image,
    extract_part,
    parse_payload_meta,
    parse_software_ver,
    parse_version_mbn,
    plan_part,
    read_zip_versions,
)


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field(fn: int, value: int) -> bytes:
    return _varint((fn << 3) | 0) + _varint(value)


def _bytes(fn: int, value: bytes) -> bytes:
    return _varint((fn << 3) | 2) + _varint(len(value)) + value


def test_version_and_software_parsing():
    assert parse_version_mbn("BKQ-LGRP1-CHN\n10.0.0.170(SP5)\n") == (
        "BKQ-LGRP1-CHN",
        "10.0.0.170(SP5)",
    )
    assert parse_version_mbn("") == ("", "")
    assert parse_software_ver("base_version:BKQ-LGRP1-CHN 10.0.0.170\ncust_version:x") == (
        "BKQ-LGRP1-CHN 10.0.0.170"
    )
    assert parse_software_ver("SIMPLE-VALUE\n") == "SIMPLE-VALUE"


def test_read_zip_versions():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("VERSION.mbn", "MODEL-1 1.2.3\n")
        zf.writestr("SOFTWARE_VER.mbn", "base_version:MODEL-1 1.0.0\n")
        zf.writestr("other.txt", "x" * 1000)
    data = buf.getvalue()

    def fetch_range(spec: str) -> bytes:
        start, end = (int(x) for x in spec.split("-"))
        return data[start : end + 1]

    result = read_zip_versions(len(data), fetch_range)
    assert result["VERSION.MBN"] == "MODEL-1 1.2.3"
    assert result["SOFTWARE_VER.MBN"] == "base_version:MODEL-1 1.0.0"


def test_build_and_extract_part():
    raw = b"A" * 16
    comp_xz = lzma.compress(raw)
    comp_bz2 = bz2.compress(b"B" * 8)
    blob = comp_xz + comp_bz2

    # op: field1 type, field2 data offset, field3 data len, field6 ext
    # ext: field1 dst block, field2 block count；block_size=4
    ext1 = _field(1, 0) + _field(2, 4)
    op1 = _field(1, 8) + _field(2, 0) + _field(3, len(comp_xz)) + _bytes(6, ext1)
    ext2 = _field(1, 4) + _field(2, 2)
    op2 = _field(1, 1) + _field(2, len(comp_xz)) + _field(3, len(comp_bz2)) + _bytes(6, ext2)
    ext3 = _field(1, 6) + _field(2, 1)
    op3 = _field(1, 0) + _field(2, 0) + _field(3, 0) + _bytes(6, ext3)
    partition = _bytes(1, b"boot") + b"".join(_bytes(8, o) for o in (op1, op2, op3))
    manifest = _field(3, 4) + _bytes(13, partition)
    meta = b"CrAU" + struct.pack(">QQI", 1, len(manifest), 0) + manifest

    info = parse_payload_meta(meta)
    assert info.block_size == 4
    assert info.abs_data_off == len(meta)
    plan = plan_part(info, "boot")
    assert plan.min_off == 0
    assert plan.total_dl == len(comp_xz) + len(comp_bz2)

    image = build_part_image(plan, blob, info.block_size)
    assert image == raw + b"B" * 8 + b"\x00" * 4

    payload = meta + blob

    def fetch_range(spec: str) -> bytes:
        start, end = (int(x) for x in spec.split("-"))
        return payload[start : end + 1]

    assert extract_part(fetch_range, 0, len(meta), "boot") == image
    with pytest.raises(PayloadError):
        parse_payload_meta(b"bad")
    with pytest.raises(PayloadError):
        plan_part(info, "system")


def test_payload_metadata_signature_outside_metadata_size():
    raw = b"Z" * 16
    ext = _field(1, 0) + _field(2, 4)
    op = _field(1, 0) + _field(2, 0) + _field(3, len(raw)) + _bytes(6, ext)
    partition = _bytes(1, b"boot") + _bytes(8, op)
    manifest = _field(3, 4) + _bytes(13, partition)
    header = b"CrAU" + struct.pack(">QQI", 1, len(manifest), 8)
    meta = header + manifest
    sig = b"s" * 8
    payload = meta + sig + raw

    info = parse_payload_meta(meta)
    assert info.meta_len == len(manifest)
    assert info.sig_len == len(sig)
    assert info.abs_data_off == len(meta) + len(sig)

    def fetch_range(spec: str) -> bytes:
        start, end = (int(x) for x in spec.split("-"))
        return payload[start : end + 1]

    # metadataSize=len(meta)，不包含签名；数据区仍应跳到签名之后。
    assert extract_part(fetch_range, 0, len(meta), "boot") == raw

    # payload 在文件中的偏移必须计入数据区起点。
    prefixed = b"P" * 828 + payload
    info2 = parse_payload_meta(prefixed[828 : 828 + len(meta)])
    plan2 = plan_part(info2, "boot")

    def fetch_prefixed(spec: str) -> bytes:
        start, end = (int(x) for x in spec.split("-"))
        return prefixed[start : end + 1]

    assert info2.abs_data_off == len(meta) + len(sig)
    assert plan2.min_off == 0
    assert extract_part(fetch_prefixed, 828, len(meta), "boot") == raw


def test_extract_kernel_from_image_gzip():
    kernel = gzip.compress(b"prefix Linux version 6.1.0-test (build@host) #1 SMP\x00tail")
    page = 4096
    img = bytearray(page + len(kernel) + page)
    img[:8] = b"ANDROID!"
    struct.pack_into("<I", img, 8, len(kernel))
    struct.pack_into("<I", img, 36, page)
    img[page : page + len(kernel)] = kernel
    assert extract_kernel_from_image(bytes(img)) == (
        "Linux version 6.1.0-test (build@host) #1 SMP"
    )
    with pytest.raises(PayloadError):
        extract_kernel_from_image(b"not-boot")
