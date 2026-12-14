"""从数据库导出 JSON 和拼下载链接。"""

from __future__ import annotations

from pathlib import Path

from ..config import DEFAULT_HOST
from ..models import Package
from ..utils import atomic_write_json, version_sort_key
from .db import Database


def package_url(host: str, version_id: int, spath: str) -> str:
    return f"https://{host}/TDS/data/bl/files/v{version_id}/f1/full/{spath}"


def export_packages(
    db: Database,
    output: str | Path,
    *,
    host: str = DEFAULT_HOST,
    dedupe: bool = False,
) -> dict[str, int]:
    rows = db.packages()
    seen: set[tuple] = set()
    out = []
    for pkg in rows:
        if dedupe:
            key = (pkg.model, pkg.version, pkg.base_version, pkg.sha256)
            if key in seen:
                continue
            seen.add(key)
        out.append(
            {
                "version_id": pkg.version_id,
                "kernel": pkg.kernel,
                "version": pkg.version,
                "url": package_url(host, pkg.version_id, pkg.spath),
            }
        )
    atomic_write_json(output, out)
    return {"total": len(rows), "exported": len(out), "deduped": len(rows) - len(out)}


def export_kernel_json(
    db: Database,
    output: str | Path,
    *,
    host: str = DEFAULT_HOST,
    dedupe: bool = False,
) -> dict[str, int]:
    rows = db.packages(kernel_mode="nonempty")
    selected = rows
    if dedupe:
        best: dict[str, tuple[tuple, int, Package]] = {}
        for pkg in rows:
            key = (version_sort_key(pkg.version), pkg.version_id)
            current = best.get(pkg.kernel)
            if current is None or key > (current[0], current[1]):
                best[pkg.kernel] = (key[0], pkg.version_id, pkg)
        selected = sorted(
            (item[2] for item in best.values()),
            key=lambda p: p.version_id,
            reverse=True,
        )
    out = [
        {
            "version_id": p.version_id,
            "version": p.version,
            "kernel": p.kernel,
            "url": package_url(host, p.version_id, p.spath),
            "payload_offset": p.payload_offset,
            "metadata_size": p.metadata_size,
        }
        for p in selected
    ]
    atomic_write_json(output, out)
    return {
        "total": len(rows),
        "exported": len(out),
        "deduped": len(rows) - len(out),
    }
