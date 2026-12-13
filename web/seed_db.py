#!/usr/bin/env python3
"""把 packages.json 导回 crawler 的 SQLite 底库（数据库丢了/为空时用，避免覆盖丢包）。"""

import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "honor_firmwares.db")
PKG = os.path.join(ROOT, "packages.json")

COLS = ("version_id", "model", "version", "base_version", "package_type", "solution",
        "sdk", "patch", "spath", "size", "sha256", "payload_offset", "metadata_size", "url")


def main():
    if not os.path.exists(PKG):
        print("no packages.json")
        return
    pkgs = json.load(open(PKG, encoding="utf-8"))
    if not pkgs:
        print("packages.json 是空的，跳过导入")
        return

    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS scanned_ids (
        version_id INTEGER PRIMARY KEY, status INTEGER NOT NULL,
        recheck_after TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scanned_ids)")}
    if "recheck_after" not in cols:
        conn.execute("ALTER TABLE scanned_ids ADD COLUMN recheck_after TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS packages (
        version_id INTEGER PRIMARY KEY, model TEXT, version TEXT, base_version TEXT,
        package_type TEXT, solution TEXT, sdk TEXT, patch TEXT, spath TEXT, size INTEGER,
        sha256 TEXT, payload_offset INTEGER, metadata_size INTEGER, url TEXT,
        found_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    have = {r[0] for r in conn.execute("SELECT version_id FROM packages")}
    rows = []
    for p in pkgs:
        vid = int(p.get("version_id") or 0)
        if not vid or vid in have:
            continue
        rows.append(tuple(p.get(c) for c in COLS))
    conn.executemany("INSERT OR REPLACE INTO packages (%s) VALUES (%s)"
                     % (",".join(COLS), ",".join("?" * len(COLS))), rows)
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM packages").fetchone()[0]
    print("导入 %s 条，底库共 %s 条" % (len(rows), total))


if __name__ == "__main__":
    main()