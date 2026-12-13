import argparse
import http.client
import json
import logging
import queue
import re
import sqlite3
import struct
import threading
import time
import urllib.request
import zlib
from collections import deque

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

# 全局匀速限速：所有 XML / Range 请求共用同一个发车时刻表
RATE_LOCK = threading.Lock()
NEXT_REQ_TIME = 0.0
REQ_INTERVAL = 0.1  # 默认每秒 10 个请求，main() 会按 --rate 覆盖


def wait_rate_slot():
    global NEXT_REQ_TIME
    with RATE_LOCK:
        now = time.monotonic()
        slot = max(now, NEXT_REQ_TIME)
        NEXT_REQ_TIME = slot + REQ_INTERVAL
    delay = slot - now
    if delay > 0:
        time.sleep(delay)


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
            wait_rate_slot()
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
            wait_rate_slot()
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


def export_json(db, out_path):
    cur = db.execute("""
        SELECT version_id, model, version, base_version, sdk, patch, size, sha256, payload_offset, metadata_size, url
        FROM packages ORDER BY version_id DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, row)) for row in cur.fetchall()]
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    log.info(f"已导出 {len(rows)} 条干净全量包到 {out_path}")


def main():
    ap = argparse.ArgumentParser(description="荣耀 CDN 全量包增量建库工具")
    ap.add_argument("--start", type=int, default=960000, help="起始 versionId（默认 960000）")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--up-only", action="store_true", help="仅向上(+1)扫描")
    grp.add_argument("--both", action="store_true", help="双向扫描（默认仅向下）")
    ap.add_argument("--batch", type=int, default=50, help="最大同时在飞的 versionId 数（连续窗口）")
    ap.add_argument("--rate", type=float, default=10.0, help="每秒最多发起多少次 HTTP 请求，所有 XML/Range 请求共用（默认 10.0，即每 0.1s 一个）")
    ap.add_argument("--stop-404", type=int, default=2000, help="连续多少个404停止该方向")
    ap.add_argument("--export", default="packages.json", help="导出JSON路径")
    ap.add_argument("--export-only", action="store_true", help="仅从数据库导出JSON不扫描")
    args = ap.parse_args()

    global REQ_INTERVAL
    REQ_INTERVAL = 1.0 / max(args.rate, 0.1)

    db = init_db(DB_PATH)
    if args.export_only:
        export_json(db, args.export)
        return

    up_cur, down_cur = args.start, args.start - 1
    if args.up_only:
        active = {"UP": True, "DOWN": False}
    elif args.both:
        active = {"UP": True, "DOWN": True}
    else:
        active = {"UP": False, "DOWN": True}
    mode = "UP" if args.up_only else ("BOTH" if args.both else "DOWN")
    window = max(1, args.batch)
    next_id = {"UP": up_cur, "DOWN": down_cur}
    step = {"UP": 1, "DOWN": -1}
    pending_ids = {"UP": deque(), "DOWN": deque()}
    results_map = {}
    streak = {"UP": 0, "DOWN": 0}
    pending = 0
    last_dir = "DOWN"
    result_q = queue.Queue()
    uncommitted = 0

    log.info(f"开始扫描：[{mode}] UP {up_cur} / DOWN {down_cur}，rate={args.rate}/s，窗口={window}")

    def worker(vid, direction):
        status, xml = -1, ""
        pkg = None
        try:
            _, status, xml = fetch_xml(vid)
            if status == 200 and "<packageType>full</packageType>" in xml and "<packageSolution>base</packageSolution>" in xml:
                try:
                    pkg = parse_full_base(vid, xml)
                except Exception as e:
                    # 解析失败不记 scanned_ids，下次运行会自动重试
                    log.warning(f"v{vid} 解析失败: {e}")
                    status = -1
        except Exception as e:
            log.warning(f"v{vid} 扫描异常: {e}")
            status = -1
        result_q.put((vid, direction, status, pkg))

    def already_scanned(vid):
        return db.execute("SELECT 1 FROM scanned_ids WHERE version_id = ?", (vid,)).fetchone() is not None

    try:
        while pending or active["UP"] or active["DOWN"]:
            # 连续窗口：保持最多 window 个 ID 在飞，完成一个补一个，不再整批等待
            while pending < window:
                order = ("DOWN", "UP") if last_dir == "UP" else ("UP", "DOWN")
                direction = next((d for d in order if active[d]), None)
                if direction is None:
                    break
                vid = next_id[direction]
                if direction == "DOWN" and vid <= 0:
                    active[direction] = False
                    continue
                next_id[direction] += step[direction]
                if already_scanned(vid):
                    log.debug(f"[SKIP] v{vid}")
                    continue
                pending_ids[direction].append(vid)
                threading.Thread(target=worker, args=(vid, direction), daemon=True).start()
                pending += 1
                last_dir = direction

            if pending == 0:
                if not (active["UP"] or active["DOWN"]):
                    break
                continue

            try:
                vid, direction, status, pkg = result_q.get(timeout=1.0)
            except queue.Empty:
                continue
            pending -= 1

            if status == 404:
                log.debug(f"[404] v{vid}")
            elif status == 200 and pkg is None:
                log.debug(f"[200] v{vid} 非 full/base")
            else:
                log.warning(f"[ERR] v{vid} status={status}")

            if status in (200, 404):
                db.execute("INSERT OR IGNORE INTO scanned_ids (version_id, status) VALUES (?, ?)", (vid, status))
                uncommitted += 1
            if pkg is not None:
                db.execute("""
                    INSERT OR REPLACE INTO packages (
                        version_id, model, version, base_version, package_type, solution,
                        sdk, patch, spath, size, sha256, payload_offset, metadata_size, url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, pkg)
                log.info(f"[FULL] v{pkg[0]} | {pkg[1]} {pkg[2]} | {pkg[9]/1e9:.2f}GB | patch={pkg[7]}")
                uncommitted += 1
            if uncommitted >= 50:
                db.commit()
                uncommitted = 0

            # 按 ID 顺序推进连续 404 计数，避免乱序结果误判
            results_map[vid] = status
            pending_q = pending_ids[direction]
            while pending_q and pending_q[0] in results_map:
                old_vid = pending_q.popleft()
                old_status = results_map.pop(old_vid)
                if old_status == 404:
                    streak[direction] += 1
                    if streak[direction] >= args.stop_404 and active[direction]:
                        active[direction] = False
                        log.debug(f"[{direction}] 连续 404 达到 {args.stop_404}，停止该方向。")
                elif old_status == 200:
                    streak[direction] = 0
    except KeyboardInterrupt:
        log.info("收到中断信号，正在保存并导出当前成果...")
    finally:
        db.commit()
        log.info(f"扫描结束：UP 游标 {next_id['UP']} / DOWN 游标 {next_id['DOWN']}")
        export_json(db, args.export)
        db.close()


if __name__ == "__main__":
    main()
