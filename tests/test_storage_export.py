import json
import sqlite3

import pytest

from honor_img.models import Package
from honor_img.storage.db import Database, DatabaseError, migrate_legacy
from honor_img.storage.export import export_kernel_json, export_packages


def make_pkg(vid, **overrides):
    values = {
        "version_id": vid,
        "model": "TEST-LGRP1-CHN",
        "version": "10.0.0.1",
        "base_version": "TEST-LGRP1-CHN 10.0.0.1",
        "patch": "2026-12-01",
        "size": 2_000_000_000,
        "sha256": "a" * 64,
        "payload_offset": 828,
        "metadata_size": 300000,
        "spath": "update_full_base.zip",
        "kernel": None,
    }
    values.update(overrides)
    return Package(**values)


def test_database_schema_and_queries(tmp_path):
    db = Database(tmp_path / "test.db")
    try:
        assert db.integrity_check() == "ok"
        cols = [
            r["name"]
            for r in db.conn.execute("PRAGMA table_info(packages)").fetchall()
        ]
        assert cols == [
            "version_id",
            "model",
            "version",
            "base_version",
            "patch",
            "size",
            "sha256",
            "payload_offset",
            "metadata_size",
            "spath",
            "kernel",
            "found_at",
        ]
        scan_cols = [
            r["name"]
            for r in db.conn.execute("PRAGMA table_info(scanned_ids)").fetchall()
        ]
        assert scan_cols == ["version_id", "status", "updated_at"]

        db.upsert_scanned(10, 200)
        db.upsert_scanned(11, 404)
        db.upsert_scanned(12, 200)
        db.upsert_scanned(11, 200)
        assert db.status_of(11) == 200
        assert db.max_scanned_200() == 12
        with pytest.raises(DatabaseError):
            db.upsert_scanned(13, 403)

        assert db.already_scanned(10) is True
        assert db.already_scanned(10, "all") is False
        assert db.already_scanned(10, "404") is True
        db.upsert_scanned(14, 404)
        assert db.already_scanned(14, "404") is False

        p1 = make_pkg(10)
        p2 = make_pkg(11, model="OTHER", version="10.0.0.2", sha256="b" * 64)
        p3 = make_pkg(12, kernel="")
        db.upsert_package(p1)
        db.upsert_package(p2)
        db.upsert_package(p3)
        db.set_kernel(10, "Linux version 6.1")
        db.commit()
        assert db.get_package(10).kernel == "Linux version 6.1"
        # upsert 元数据不应覆盖 kernel
        db.upsert_package(make_pkg(10, patch="2026-12-02"))
        assert db.get_package(10).kernel == "Linux version 6.1"
        assert db.get_package(10).patch == "2026-12-02"

        assert [p.version_id for p in db.packages(kernel_mode="null")] == [11]
        assert [p.version_id for p in db.packages(kernel_mode="failed")] == [12]
        assert [p.version_id for p in db.packages(kernel_mode="nonempty")] == [10]
        assert [p.version_id for p in db.packages(model="OTHER")] == [11]
        assert [p.version_id for p in db.packages(limit=2)] == [12, 11]
        assert db.counts() == {
            "packages": 3,
            "scanned": 4,
            "kernel": 1,
            "kernel_failed": 1,
        }
        db.commit()
    finally:
        db.close()


def test_export_packages_and_kernel(tmp_path):
    db = Database(tmp_path / "test.db")
    try:
        db.upsert_package(make_pkg(21, kernel="k1"))
        db.upsert_package(make_pkg(20, kernel="k1"))
        db.upsert_package(make_pkg(19, kernel="k2", sha256="b" * 64))
        db.commit()
        out = tmp_path / "packages.json"
        result = export_packages(db, out, host="example.com")
        rows = json.loads(out.read_text(encoding="utf-8"))
        assert result == {"total": 3, "exported": 3, "deduped": 0}
        assert [r["version_id"] for r in rows] == [21, 20, 19]
        assert rows[0]["url"] == (
            "https://example.com/TDS/data/bl/files/v21/f1/full/update_full_base.zip"
        )
        assert list(rows[0].keys()) == ["version_id", "kernel", "version", "url"]

        out_dedupe = tmp_path / "dedupe.json"
        result = export_packages(db, out_dedupe, dedupe=True)
        rows = json.loads(out_dedupe.read_text(encoding="utf-8"))
        assert result == {"total": 3, "exported": 2, "deduped": 1}
        assert [r["version_id"] for r in rows] == [21, 19]

        out_kernel = tmp_path / "kernel.json"
        assert export_kernel_json(db, out_kernel, host="example.com")["exported"] == 3
        rows = json.loads(out_kernel.read_text(encoding="utf-8"))
        assert rows[0] == {
            "version_id": 21,
            "version": "10.0.0.1",
            "kernel": "k1",
            "url": "https://example.com/TDS/data/bl/files/v21/f1/full/update_full_base.zip",
            "payload_offset": 828,
            "metadata_size": 300000,
        }
    finally:
        db.close()


def test_export_kernel_dedupe_keeps_largest_version(tmp_path):
    db = Database(tmp_path / "test.db")
    try:
        db.upsert_package(make_pkg(1, version="9.0.0.9", kernel="k1"))
        db.upsert_package(make_pkg(2, version="10.0.0.1", kernel="k1"))
        db.upsert_package(make_pkg(3, version="10.0.0.2(SP1)", kernel="k1"))
        db.upsert_package(make_pkg(4, version="1.0.0.1", kernel="k2", sha256="b" * 64))
        db.upsert_package(make_pkg(5, kernel=None))
        db.commit()

        out = tmp_path / "kernel.json"
        result = export_kernel_json(db, out)
        assert result == {"total": 4, "exported": 4, "deduped": 0}
        assert [r["version_id"] for r in json.loads(out.read_text(encoding="utf-8"))] == [4, 3, 2, 1]

        out_dedupe = tmp_path / "kernel-dedupe.json"
        result = export_kernel_json(db, out_dedupe, dedupe=True)
        assert result == {"total": 4, "exported": 2, "deduped": 2}
        rows = json.loads(out_dedupe.read_text(encoding="utf-8"))
        assert [r["version_id"] for r in rows] == [4, 3]
        assert [r["version"] for r in rows] == ["1.0.0.1", "10.0.0.2(SP1)"]
        assert all(
            r["url"].startswith("https://update-mobile.hihonorcdn.com/TDS/data/bl/files/v")
            and r["payload_offset"] == 828
            and r["metadata_size"] == 300000
            for r in rows
        )
    finally:
        db.close()


def test_migrate_legacy(tmp_path):
    legacy = tmp_path / "legacy.db"
    con = sqlite3.connect(legacy)
    con.executescript(
        """
        CREATE TABLE packages (
            version_id INTEGER PRIMARY KEY, model TEXT, version TEXT,
            base_version TEXT, package_type TEXT, solution TEXT, sdk TEXT,
            patch TEXT, spath TEXT, size INTEGER, sha256 TEXT,
            payload_offset INTEGER, metadata_size INTEGER, url TEXT,
            found_at TEXT
        );
        CREATE TABLE scanned_ids (
            version_id INTEGER PRIMARY KEY, status INTEGER, updated_at TEXT
        );
        INSERT INTO packages VALUES (
            100, 'M', '1.0', 'M 1.0', 'full', 'base', '', '2026-01-01',
            'update_full_base.zip', 2000000000, 'AA', 828, 1000, 'http://x', '2026-01-01 00:00:00'
        );
        INSERT INTO scanned_ids VALUES (100, 200, '2026-01-01 00:00:00');
        INSERT INTO scanned_ids VALUES (101, 404, '2026-01-02 00:00:00');
        INSERT INTO scanned_ids VALUES (102, 500, '2026-01-03 00:00:00');
        """
    )
    con.commit()
    con.close()
    kpath = tmp_path / "kernel.json"
    kpath.write_text(json.dumps([{"versionID": 100, "kernel": "k"}]), encoding="utf-8")
    dest = tmp_path / "new.db"
    result = migrate_legacy(legacy, dest, kpath)
    assert result == {"packages": 1, "scanned": 2, "kernels": 1}
    with Database(dest) as db:
        pkg = db.get_package(100)
        assert pkg.model == "M"
        assert pkg.kernel == "k"
        assert pkg.sha256 == "AA"
        assert db.status_of(102) is None
        assert db.counts()["scanned"] == 2
    with pytest.raises(DatabaseError):
        migrate_legacy(legacy, dest, kpath)
