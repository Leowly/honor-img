import argparse
import http.client
import json
import logging
import re
import sqlite3
import struct
import threading
import time
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

HOST = "update-mobile.hihonorcdn.com"
UA = "curl/8.0.0"
DB_PATH = "honor_firmwares.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("crawler.log", encoding="utf-8")],
)
log = logging.getLogger("honor_crawler")
tls = threading.local()
RANGE_SEM = threading.Semaphore(2)  # Range 限制 2 并发，防止 CDN 掐断连接


def init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scanned_ids (
            version_id INTEGER PRIMARY KEY,
            status INTEGER NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS packages (
            version_id INTEGER PRIMARY KEY,
            model TEXT,
            version TEXT,
            base_version TEXT,
            package_type TEXT,
            solution TEXT,
            sdk TEXT,
            patch TEXT,
            spath TEXT,
            size INTEGER,
            sha256 TEXT,
            payload_offset INTEGER,
            metadata_size INTEGER,
            url TEXT,
            found_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 启动时自动清理之前因网络失败留下的空机型记录，方便本次重扫补齐
    conn.execute("DELETE FROM scanned_ids WHERE version_id IN (SELECT version_id FROM packages WHERE model = '' OR model IS NULL)")
    conn.execute("DELETE FROM packages WHERE model = '' OR model IS NULL")
    conn.commit()
    return conn


def get_http():
    c = getattr(tls, "conn", None)
    if c is None:
        c = http.client.HTTPConnection(HOST, timeout=8)
        tls.conn = c
    return c


def fetch_xml(vid):
    path = f"/TDS/data/bl/files/v{vid}/f1/full/filelist.xml"
    for attempt in range(3):
        try:
            conn = get_http()
            conn.request("GET", path, headers={"User-Agent": UA, "Connection": "keep-alive"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status in (200, 404):
                return vid, resp.status, body.decode("utf-8", errors="ignore")
            log.warning(f"v{vid} HTTP {resp.status}，退避重试 ({attempt + 1}/3)")
        except Exception as e:
            log.warning(f"v{vid} 请求异常: {e}，重置连接 ({attempt + 1}/3)")
            try:
                tls.conn.close()
            except Exception:
                pass
            tls.conn = None
        time.sleep(1.5 * (attempt + 1))
    return vid, -1, ""


def fetch_range(url, byte_range):
    for attempt in range(3):
        try:
            with RANGE_SEM:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": f"bytes={byte_range}"})
                with urllib.request.urlopen(req, timeout=12) as r:
                    return r.headers, r.read()
        except Exception as e:
            if attempt == 2:
                raise e
            time.sleep(1.5 * (attempt + 1))


def read_zip_versions(zip_url, total):
    try:
        _, tail = fetch_range(zip_url, f"{max(0, total - 65536)}-{total - 1}")
        ep = tail.rfind(b"PK\x05\x06")
        if ep == -1:
            return {}
        cs, co = struct.unpack_from("<II", tail, ep + 12)
        if co == 0xFFFFFFFF or cs == 0xFFFFFFFF:
            lp = tail.rfind(b"PK\x06\x07", 0, ep)
            z64_off = struct.unpack_from("<Q", tail, lp + 8)[0]
            _, z64 = fetch_range(zip_url, f"{z64_off}-{z64_off + 55}")
            cs, co = struct.unpack_from("<QQ", z64, 40)

        _, cd = fetch_range(zip_url, f"{co}-{co + cs - 1}")
        p, out = 0, {}
        while p + 46 <= len(cd) and cd[p:p + 4] == b"PK\x01\x02":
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
                            if csz == 0xFFFFFFFF: csz = vals[idx]; idx += 1
                            if lo == 0xFFFFFFFF: lo = vals[idx]
                            break
                        ep2 += 4 + esz
                _, lf = fetch_range(zip_url, f"{lo}-{lo + 512 + csz}")
                lfl, lel = struct.unpack_from("<HH", lf, 26)
                raw = lf[30 + lfl + lel : 30 + lfl + lel + csz]
                data = raw if m == 0 else zlib.decompress(raw, -15)
                out[fn] = data.decode(errors="ignore").strip()
            p += 46 + fl + el + cl
        return out
    except Exception as e:
        log.warning(f"读取 ZIP 尾部失败 {zip_url}: {e}")
        return {}


def parse_full_base(vid, xml):
    def tag(name):
        m = re.search(rf"<{name}>([^<]+)</{name}>", xml)
        return m.group(1) if m else ""

    ptype = tag("packageType")
    sol = tag("packageSolution")
    spath = tag("spath")
    size = int(tag("size") or 0)
    if ptype != "full" or sol != "base" or size < 1_000_000_000 or not spath:
        return None

    url = f"https://{HOST}/TDS/data/bl/files/v{vid}/f1/full/{spath}"
    vers = read_zip_versions(url, size)
    ver_str = vers.get("VERSION.mbn", "")
    soft_str = vers.get("SOFTWARE_VER.mbn", "").replace("base_version:", "").strip()
    soft_str = soft_str.splitlines()[0].strip() if soft_str else ""
    parts = ver_str.split(None, 1)
    model = parts[0] if parts else ""
    version = parts[1] if len(parts) > 1 else ver_str

    return (
        vid, model, version, soft_str, ptype, sol,
        tag("sdkVersion"), tag("securityPatch"), spath, size, tag("sha256").lower(),
        int(tag("payloadOffset") or 0), int(tag("metadataSize") or 0), url,
    )


def process_batch(pool, db, ids):
    placeholders = ",".join("?" for _ in ids)
    done = {r[0] for r in db.execute(f"SELECT version_id FROM scanned_ids WHERE version_id IN ({placeholders})", ids)}
    todo = [i for i in ids if i not in done]
    if not todo:
        return 0, 0, 0, len(ids)

    raw_results = list(pool.map(fetch_xml, todo))
    full_candidates = []
    scan_rows = []
    c200 = c404 = cerr = 0

    for vid, status, xml in raw_results:
        if status == 200:
            c200 += 1
            scan_rows.append((vid, 200))
            if "<packageType>full</packageType>" in xml and "<packageSolution>base</packageSolution>" in xml:
                full_candidates.append((vid, xml))
        elif status == 404:
            c404 += 1
            scan_rows.append((vid, 404))
        else:
            cerr += 1

    pkg_rows = list(pool.map(lambda x: parse_full_base(x[0], x[1]), full_candidates))
    pkg_rows = [r for r in pkg_rows if r is not None]

    if scan_rows:
        db.executemany("INSERT OR IGNORE INTO scanned_ids (version_id, status) VALUES (?, ?)", scan_rows)
    if pkg_rows:
        db.executemany("""
            INSERT OR REPLACE INTO packages (
                version_id, model, version, base_version, package_type, solution,
                sdk, patch, spath, size, sha256, payload_offset, metadata_size, url
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, pkg_rows)
        for r in pkg_rows:
            log.info(f"[FULL] v{r[0]} | {r[1]} {r[2]} | {r[9]/1e9:.2f}GB | patch={r[7]}")
    db.commit()
    return c200, c404, cerr, len(done)


def export_json(db, out_path):
    cur = db.execute("""
        SELECT version_id, model, version, base_version, sdk, patch, size, sha256, payload_offset, metadata_size, url
        FROM packages ORDER BY model ASC, version_id DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    log.info(f"已导出 {len(rows)} 条干净全量包到 {out_path}")


def main():
    ap = argparse.ArgumentParser(description="荣耀 CDN 全量包增量建库工具")
    ap.add_argument("--start", type=int, default=967284, help="起始 versionId")
    ap.add_argument("--up-only", action="store_true", help="仅向上(+1)扫描")
    ap.add_argument("--batch", type=int, default=50, help="每批扫描数量")
    ap.add_argument("--workers", type=int, default=10, help="并发线程数")
    ap.add_argument("--stop-404", type=int, default=2000, help="连续多少个404停止该方向")
    ap.add_argument("--export", default="packages.json", help="导出JSON路径")
    ap.add_argument("--export-only", action="store_true", help="仅从数据库导出JSON不扫描")
    args = ap.parse_args()

    db = init_db(DB_PATH)
    if args.export_only:
        export_json(db, args.export)
        return

    up_cur, down_cur = args.start, args.start - 1
    up_404 = down_404 = 0
    up_active, down_active = True, not args.up_only

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            while up_active or down_active:
                for direction in ("UP", "DOWN"):
                    if (direction == "UP" and not up_active) or (direction == "DOWN" and not down_active):
                        continue
                    if direction == "UP":
                        ids = list(range(up_cur, up_cur + args.batch))
                        up_cur += args.batch
                    else:
                        ids = list(range(down_cur, max(0, down_cur - args.batch), -1))
                        down_cur -= args.batch
                        if not ids:
                            down_active = False
                            continue

                    c200, c404, cerr, skipped = process_batch(pool, db, ids)
                    consec = (up_404 if direction == "UP" else down_404)
                    if c200 > 0:
                        consec = c404
                    elif cerr == 0 and skipped < len(ids):
                        consec += c404

                    if direction == "UP":
                        up_404 = consec
                    else:
                        down_404 = consec

                    log.info(f"[{direction} {ids[0]}..{ids[-1]}] 200={c200} 404={c404} 跳过={skipped} err={cerr} 连续404={consec}")
                    if consec >= args.stop_404:
                        log.info(f"[{direction}] 连续 404 达到 {args.stop_404}，停止该方向。")
                        if direction == "UP": up_active = False
                        else: down_active = False
    except KeyboardInterrupt:
        log.info("收到中断信号，正在保存并导出当前成果...")
    finally:
        export_json(db, args.export)
        db.close()


if __name__ == "__main__":
    main()
