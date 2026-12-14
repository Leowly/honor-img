"""从数据库导出 JSON 和拼下载链接。"""

from __future__ import annotations

from pathlib import Path

from ..config import DEFAULT_HOST
from ..utils import atomic_write_json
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


def export_kernel_json(db: Database, output: str | Path) -> dict[str, int]:
    rows = db.packages(kernel_mode="nonempty")
    out = [{"version_id": p.version_id, "kernel": p.kernel} for p in rows]
    atomic_write_json(output, out)
    return {"exported": len(out)}
