"""新数据库结构与访问方法。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from ..models import Package

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scanned_ids (
    version_id INTEGER PRIMARY KEY,
    status INTEGER NOT NULL CHECK (status IN (200, 404)),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS packages (
    version_id INTEGER PRIMARY KEY,
    model TEXT NOT NULL,
    version TEXT NOT NULL,
    base_version TEXT,
    patch TEXT,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    payload_offset INTEGER NOT NULL,
    metadata_size INTEGER NOT NULL,
    spath TEXT NOT NULL,
    kernel TEXT,
    found_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_pkg_model ON packages(model);
CREATE INDEX IF NOT EXISTS idx_pkg_version ON packages(version);
"""


class DatabaseError(RuntimeError):
    pass


def _row_to_package(row: sqlite3.Row) -> Package:
    return Package(
        version_id=row["version_id"],
        model=row["model"],
        version=row["version"],
        base_version=row["base_version"] or "",
        patch=row["patch"] or "",
        size=row["size"],
        sha256=row["sha256"],
        payload_offset=row["payload_offset"],
        metadata_size=row["metadata_size"],
        spath=row["spath"],
        kernel=row["kernel"],
        found_at=row["found_at"],
    )


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def commit(self) -> None:
        self.conn.commit()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def integrity_check(self) -> str:
        return self.conn.execute("PRAGMA integrity_check").fetchone()[0]

    def status_of(self, version_id: int) -> int | None:
        row = self.conn.execute(
            "SELECT status FROM scanned_ids WHERE version_id = ?", (version_id,)
        ).fetchone()
        return int(row["status"]) if row else None

    def already_scanned(self, version_id: int, rescan: str = "none") -> bool:
        status = self.status_of(version_id)
        if status is None:
            return False
        if rescan == "all":
            return False
        if rescan == "404":
            return status == 200
        return True

    def upsert_scanned(self, version_id: int, status: int) -> None:
        if status not in (200, 404):
            raise DatabaseError(f"不支持的状态码: {status}")
        self.conn.execute(
            """
            INSERT INTO scanned_ids (version_id, status, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(version_id) DO UPDATE SET
                status = excluded.status,
                updated_at = CURRENT_TIMESTAMP
            """,
            (version_id, status),
        )

    def upsert_package(self, pkg: Package) -> None:
        self.conn.execute(
            """
            INSERT INTO packages (
                version_id, model, version, base_version, patch, size, sha256,
                payload_offset, metadata_size, spath, kernel
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(version_id) DO UPDATE SET
                model = excluded.model,
                version = excluded.version,
                base_version = excluded.base_version,
                patch = excluded.patch,
                size = excluded.size,
                sha256 = excluded.sha256,
                payload_offset = excluded.payload_offset,
                metadata_size = excluded.metadata_size,
                spath = excluded.spath
            """,
            (
                pkg.version_id,
                pkg.model,
                pkg.version,
                pkg.base_version,
                pkg.patch,
                pkg.size,
                pkg.sha256,
                pkg.payload_offset,
                pkg.metadata_size,
                pkg.spath,
                pkg.kernel,
            ),
        )

    def set_kernel(self, version_id: int, kernel: str) -> int:
        cur = self.conn.execute(
            "UPDATE packages SET kernel = ? WHERE version_id = ?",
            (kernel, version_id),
        )
        return cur.rowcount

    def get_package(self, version_id: int) -> Package | None:
        row = self.conn.execute(
            "SELECT * FROM packages WHERE version_id = ?", (version_id,)
        ).fetchone()
        return _row_to_package(row) if row else None

    def packages(
        self,
        *,
        ids: Iterable[int] | None = None,
        model: str | None = None,
        kernel_mode: str = "all",
        limit: int = 0,
    ) -> list[Package]:
        where: list[str] = []
        params: list = []
        ids_list = list(ids) if ids else []
        if ids_list:
            placeholders = ",".join("?" for _ in ids_list)
            where.append(f"version_id IN ({placeholders})")
            params.extend(ids_list)
        if model:
            where.append("model = ?")
            params.append(model)
        if kernel_mode == "null":
            where.append("kernel IS NULL")
        elif kernel_mode == "failed":
            where.append("kernel = ''")
        elif kernel_mode == "nonempty":
            where.append("kernel IS NOT NULL AND kernel != ''")
        elif kernel_mode == "all":
            pass
        else:
            raise DatabaseError(f"未知 kernel_mode: {kernel_mode}")
        sql = "SELECT * FROM packages"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY version_id DESC"
        if limit and limit > 0:
            sql += f" LIMIT {int(limit)}"
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_package(row) for row in rows]

    def all_packages(self) -> list[Package]:
        return self.packages()

    def list_failed(self, model: str | None = None, limit: int = 0) -> list[Package]:
        return self.packages(model=model, kernel_mode="failed", limit=limit)

    def max_scanned_200(self) -> int | None:
        row = self.conn.execute(
            "SELECT MAX(version_id) AS v FROM scanned_ids WHERE status = 200"
        ).fetchone()
        return int(row["v"]) if row and row["v"] is not None else None

    def counts(self) -> dict[str, int]:
        p = self.conn.execute("SELECT COUNT(*) FROM packages").fetchone()[0]
        s = self.conn.execute("SELECT COUNT(*) FROM scanned_ids").fetchone()[0]
        k = self.conn.execute(
            "SELECT COUNT(*) FROM packages WHERE kernel IS NOT NULL AND kernel != ''"
        ).fetchone()[0]
        f = self.conn.execute(
            "SELECT COUNT(*) FROM packages WHERE kernel = ''"
        ).fetchone()[0]
        return {"packages": p, "scanned": s, "kernel": k, "kernel_failed": f}


def _load_kernel_json(path: str | Path) -> dict[int, str]:
    if not path or not Path(path).is_file():
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    result: dict[int, str] = {}
    for row in data:
        vid = row.get("version_id", row.get("versionID"))
        if vid is None:
            continue
        value = row.get("kernel")
        if value is None:
            continue
        result[int(vid)] = str(value)
    return result


def migrate_legacy(
    legacy_db_path: str | Path,
    dest_path: str | Path,
    kernel_json_path: str | Path | None,
    *,
    overwrite: bool = False,
) -> dict[str, int]:
    """把旧 honor_firmwares.db + versionID-kernel.json 迁到新 schema。"""

    dest = Path(dest_path)
    if dest.exists() and not overwrite:
        # 已经有数据时拒绝覆盖，避免误操作。
        try:
            with sqlite3.connect(dest) as probe:
                n = probe.execute("SELECT COUNT(*) FROM packages").fetchone()[0]
            if n:
                raise DatabaseError(f"目标数据库已有 {n} 条 packages，拒绝覆盖: {dest}")
        except sqlite3.Error:
            pass
    if overwrite and dest.exists():
        dest.unlink()
    db = Database(dest)
    legacy = sqlite3.connect(legacy_db_path)
    legacy.row_factory = sqlite3.Row
    kernels = _load_kernel_json(kernel_json_path) if kernel_json_path else {}
    pkg_count = 0
    scan_count = 0
    try:
        for row in legacy.execute("SELECT * FROM packages ORDER BY version_id"):
            vid = int(row["version_id"])
            pkg = Package(
                version_id=vid,
                model=row["model"] or "",
                version=row["version"] or "",
                base_version=row["base_version"] or "",
                patch=row["patch"] or "",
                size=int(row["size"] or 0),
                sha256=row["sha256"] or "",
                payload_offset=int(row["payload_offset"] or 0),
                metadata_size=int(row["metadata_size"] or 0),
                spath=row["spath"] or "",
                kernel=kernels.get(vid),
                found_at=row["found_at"],
            )
            db.conn.execute(
                """
                INSERT INTO packages (
                    version_id, model, version, base_version, patch, size,
                    sha256, payload_offset, metadata_size, spath, kernel, found_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pkg.version_id,
                    pkg.model,
                    pkg.version,
                    pkg.base_version,
                    pkg.patch,
                    pkg.size,
                    pkg.sha256,
                    pkg.payload_offset,
                    pkg.metadata_size,
                    pkg.spath,
                    pkg.kernel,
                    pkg.found_at,
                ),
            )
            pkg_count += 1
        for row in legacy.execute("SELECT version_id, status, updated_at FROM scanned_ids ORDER BY version_id"):
            status = int(row["status"])
            if status not in (200, 404):
                continue
            db.conn.execute(
                "INSERT INTO scanned_ids (version_id, status, updated_at) VALUES (?, ?, ?)",
                (int(row["version_id"]), status, row["updated_at"]),
            )
            scan_count += 1
        db.commit()
    finally:
        legacy.close()
        db.close()
    return {"packages": pkg_count, "scanned": scan_count, "kernels": len(kernels)}
