import argparse
import concurrent.futures
import http.client
import json
import os
import logging
import queue
import re
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import deque
from datetime import datetime, timedelta, timezone

try:
    from .proxy_pool import ProxyPool, load_proxy_file
except ImportError:  # 直接运行 src/honor_img/crawler.py 时
    from proxy_pool import ProxyPool, load_proxy_file

MOBILE_HOST = "update-mobile.hihonorcdn.com"
HOST = MOBILE_HOST
CONTENT_HOST = HOST  # 代理/Range 使用的域名；启用代理池时会换成 update.hihonorcdn.com
UA = "curl/8.0.0"
# 代理 Range 用浏览器 UA；filelist 的 UA 见下方 XML_UA（CDN 的 WAF 策略会变化）。
# 直连 update-mobile 的 filelist 用 curl UA。
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) Gecko/20100101 Firefox/123.0"
# 代理 filelist 优先用 curl UA：当前 CDN 对不存在的 ID 用浏览器 UA 会返回 403，
# 而 curl UA 返回 404 NoSuchKey；若 curl UA 被拦，再回退浏览器 UA。
XML_UA = UA
DB_PATH = "honor_firmwares.db"
# packages.json 输出字段与上游原版完全一致（honor-ota-img/honor-img）；数据库仍保存完整字段。
EXPORT_FIELDS = ("version_id", "model", "version", "url", "payload_offset", "metadata_size")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("crawler.log", encoding="utf-8")],
)
log = logging.getLogger("honor_crawler")
tls = threading.local()

# 全局匀速限速：默认所有请求共用一条时间线；启用代理池后按代理各一条。
RATE_LOCK = threading.Lock()
NEXT_REQ_TIME: dict[str | None, float] = {}
REQ_INTERVAL = 0.1  # 默认每秒 10 个请求，main() 会按 --rate 覆盖
PROXY_POOL: ProxyPool | None = None
PROXY_SCAN = False  # main() 在启用代理池时默认置 True；--no-proxy-scan 可关闭
MAX_ID = None  # UP 方向探测上限（--max-id）
STATS_MODE = False  # --stats：只保留每秒汇总，抑制逐包 [FULL] 和 403 日志
RECHECK_404_DAYS = 7  # 404 记录多久后允许重查，main() 会按 --recheck-404-days 覆盖


def wait_rate_slot(proxy: str | None = None):
    with RATE_LOCK:
        now = time.monotonic()
        slot = max(now, NEXT_REQ_TIME.get(proxy, 0.0))
        NEXT_REQ_TIME[proxy] = slot + REQ_INTERVAL
    delay = slot - now
    if delay > 0:
        time.sleep(delay)


def choose_proxy() -> str | None:
    if PROXY_POOL is None:
        return None
    return PROXY_POOL.next()


def parse_id_list(text: str) -> list[int]:
    return [int(item) for item in re.split(r"[,\s]+", text.strip()) if item]


def is_valid_filelist(xml: str) -> bool:
    """判断 200 响应是不是完整的 filelist，而不是 WAF/截断页面。

    荣耀的 filelist 有两种结构：
    - 标准包列表：<root><packageType>...</packageType><files><file>...</file></files></root>
    - 单文件列表：<root><file>...</file></root>（如 update-ota.ufw）
    这里只判断 XML 是否完整；是否 full/base 由 parse_full_base 再过滤。
    """
    if not xml or len(xml.strip()) < 20:
        return False
    low = xml.lower()
    if "<html" in low or "<!doctype html" in low:
        return False
    if "<root" not in low or "</root>" not in low:
        return False
    # 至少要有一个完整的 <file> 条目；不要求 packageType/packageSolution，
    # 因为插件包和单文件包也可能返回合法的 200 filelist。
    return "<file>" in low and "</file>" in low


def is_nosuchkey(text: str) -> bool:
    """404 是否是 CDN 的 NoSuchKey XML。"""
    if not text or "<html" in text.lower():
        return False
    return bool(re.search(r"<Code>\s*NoSuchKey\s*</Code>", text, re.I))


def is_valid_404(text: str) -> bool:
    """404 是否是可信的“不存在”。

    除了对象存储的 NoSuchKey，CDN 对未分配的旧 versionId 会返回普通的
    nginx 404 页面；它同样表示不存在，不能当成 WAF 页面反复重试。
    但 403/Forbidden 或访问拒绝页面仍视为不可信。
    """
    if is_nosuchkey(text):
        return True
    low = text.lower()
    if "403 forbidden" in low or "access denied" in low:
        return False
    return "404 not found" in low and "<html" in low


def init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scanned_ids (
            version_id INTEGER PRIMARY KEY,
            status INTEGER NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            recheck_after TEXT
        )
    """)
    # 旧库补列：404 允许在 TTL 之后重查；200 仍永久跳过。
    columns = {row[1] for row in conn.execute("PRAGMA table_info(scanned_ids)")}
    if "recheck_after" not in columns:
        conn.execute("ALTER TABLE scanned_ids ADD COLUMN recheck_after TEXT")
    conn.execute(
        """
        UPDATE scanned_ids
        SET recheck_after = datetime(
            replace(replace(updated_at, 'T', ' '), 'Z', ''),
            ?
        )
        WHERE status = 404 AND recheck_after IS NULL
        """,
        (f"+{RECHECK_404_DAYS} days",),
    )
    conn.execute("UPDATE scanned_ids SET recheck_after = NULL WHERE status = 200 AND recheck_after IS NOT NULL")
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


def fetch_xml_via_proxy(proxy, path, host=None, ua=XML_UA):
    url = f"https://{host or CONTENT_HOST}{path}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )

    def once(user_agent):
        req = urllib.request.Request(url, headers={"User-Agent": user_agent})
        try:
            with opener.open(req, timeout=8) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    status, body = once(ua)
    if status == 403 and ua != BROWSER_UA:
        log.debug(f"代理 filelist {url} 的 {ua!r} 被 403，回退浏览器 UA")
        return once(BROWSER_UA)
    return status, body


def fetch_xml(vid):
    path = f"/TDS/data/bl/files/v{vid}/f1/full/filelist.xml"
    last_status = -1
    use_proxy = PROXY_POOL is not None and PROXY_SCAN
    attempts = 5 if use_proxy else 3
    for attempt in range(attempts):
        proxy = choose_proxy() if use_proxy else None
        try:
            wait_rate_slot(proxy)
            if proxy is not None:
                status, body = fetch_xml_via_proxy(proxy, path)
                text = body.decode("utf-8", errors="ignore")
                if status == 200:
                    if is_valid_filelist(text):
                        return vid, 200, text
                    last_status = -1
                    log.warning(f"v{vid} 200 响应不是完整 filelist（代理），换节点重试 ({attempt + 1}/{attempts})")
                elif status == 404:
                    if is_valid_404(text):
                        return vid, 404, text
                    last_status = -1
                    log.warning(f"v{vid} 404 响应不可信（代理），换节点重试 ({attempt + 1}/{attempts})")
                else:
                    last_status = status
                    if status == 403 and STATS_MODE:
                        log.debug(f"v{vid} HTTP 403（代理），换节点重试 ({attempt + 1}/{attempts})")
                    elif attempt + 1 < 3:
                        log.debug(f"v{vid} HTTP {status}（代理），换节点重试 ({attempt + 1}/{attempts})")
                    else:
                        log.warning(f"v{vid} HTTP {status}（代理），换节点重试 ({attempt + 1}/{attempts})")
            else:
                conn = get_http()
                conn.request("GET", path, headers={"User-Agent": UA, "Connection": "keep-alive"})
                resp = conn.getresponse()
                body = resp.read()
                text = body.decode("utf-8", errors="ignore")
                if resp.status == 200 and is_valid_filelist(text):
                    return vid, 200, text
                if resp.status == 404 and is_valid_404(text):
                    return vid, 404, text
                if resp.status in (200, 404):
                    last_status = -1
                    log.warning(f"v{vid} HTTP {resp.status} 响应内容异常，退避重试 ({attempt + 1}/{attempts})")
                else:
                    last_status = resp.status
                    if resp.status == 403 and STATS_MODE:
                        log.debug(f"v{vid} HTTP 403，退避重试 ({attempt + 1}/{attempts})")
                    elif attempt + 1 < 3:
                        log.debug(f"v{vid} HTTP {resp.status}，退避重试 ({attempt + 1}/{attempts})")
                    else:
                        log.warning(f"v{vid} HTTP {resp.status}，退避重试 ({attempt + 1}/{attempts})")
        except Exception as e:
            last_status = -1
            if proxy is not None:
                if attempt + 1 < 3:
                    log.debug(f"v{vid} 代理请求异常: {e}，换节点重试 ({attempt + 1}/{attempts})")
                else:
                    log.warning(f"v{vid} 代理请求异常: {e}，换节点重试 ({attempt + 1}/{attempts})")
            else:
                if attempt + 1 < 3:
                    log.debug(f"v{vid} 请求异常: {e}，重置连接 ({attempt + 1}/{attempts})")
                else:
                    log.warning(f"v{vid} 请求异常: {e}，重置连接 ({attempt + 1}/{attempts})")
                try:
                    tls.conn.close()
                except Exception:
                    pass
                tls.conn = None
        if attempt + 1 == attempts:
            break
        if proxy is not None:
            # 403/连接失败通常是单个节点的问题，立即换下一个节点即可。
            time.sleep(0.3)
        else:
            time.sleep(1.5 * (attempt + 1))
    return vid, last_status, ""


def check_proxy_pool(pool, host, existing_ids, missing_ids):
    """只有“已知存在的 ID 全 200 且 XML 完整”和“已知不存在的 ID 全可信 404”的节点才算可用。"""

    def path_for(vid):
        return f"/TDS/data/bl/files/v{vid}/f1/full/filelist.xml"

    def probe(proxy):
        try:
            for vid in existing_ids:
                wait_rate_slot(proxy)
                status, body = fetch_xml_via_proxy(proxy, path_for(vid), host=host)
                text = body.decode("utf-8", errors="ignore")
                if status != 200 or not is_full_base_filelist(text):
                    return proxy, False
            for vid in missing_ids:
                wait_rate_slot(proxy)
                status, body = fetch_xml_via_proxy(proxy, path_for(vid), host=host)
                text = body.decode("utf-8", errors="ignore")
                if status != 404 or not is_valid_404(text):
                    return proxy, False
            return proxy, True
        except Exception:
            return proxy, False

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(pool))) as ex:
        results = list(ex.map(probe, pool.all()))
    good = [proxy for proxy, ok in results if ok]
    log.info(
        f"代理池预检：{len(pool)} 个节点，要求存在ID {existing_ids} 均200、"
        f"不存在ID {missing_ids} 均可信404，可用 {len(good)} 个，剔除 {len(pool) - len(good)} 个"
    )
    return good


def fetch_range(url, byte_range):
    attempts = 5 if PROXY_POOL is not None else 3
    for attempt in range(attempts):
        proxy = choose_proxy()
        try:
            wait_rate_slot(proxy)
            req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Range": f"bytes={byte_range}"})
            if proxy is not None:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                )
                with opener.open(req, timeout=12) as r:
                    return r.headers, r.read()
            with urllib.request.urlopen(req, timeout=12) as r:
                return r.headers, r.read()
        except Exception as e:
            if attempt + 1 == attempts:
                raise e
            time.sleep(0.3 if proxy is not None else 1.5 * (attempt + 1))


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


def xml_tag(xml, name):
    m = re.search(rf"<{name}>([^<]+)</{name}>", xml)
    return m.group(1) if m else ""


def is_full_base_filelist(xml: str) -> bool:
    """预检用：200 必须是结构完整、字段齐全的 full/base 包。"""
    if not is_valid_filelist(xml):
        return False
    required = ("packageType", "packageSolution", "spath", "size", "sha256", "payloadOffset", "metadataSize")
    if any(f"<{tag}>" not in xml for tag in required):
        return False
    if xml_tag(xml, "packageType").strip() != "full":
        return False
    if xml_tag(xml, "packageSolution").strip() != "base":
        return False
    if not xml_tag(xml, "spath").strip():
        return False
    try:
        return int(xml_tag(xml, "size").strip() or 0) >= 1_000_000_000
    except ValueError:
        return False


def parse_full_base(vid, xml):
    ptype = xml_tag(xml, "packageType")
    sol = xml_tag(xml, "packageSolution")
    spath = xml_tag(xml, "spath")
    size = int(xml_tag(xml, "size") or 0)
    if ptype != "full" or sol != "base" or size < 1_000_000_000 or not spath:
        return None

    url = f"https://{CONTENT_HOST}/TDS/data/bl/files/v{vid}/f1/full/{spath}"
    vers = read_zip_versions(url, size)
    ver_str = vers.get("VERSION.mbn", "")
    soft_str = vers.get("SOFTWARE_VER.mbn", "").replace("base_version:", "").strip()
    soft_str = soft_str.splitlines()[0].strip() if soft_str else ""
    parts = ver_str.split(None, 1)
    model = parts[0] if parts else ""
    version = parts[1] if len(parts) > 1 else ver_str

    return (
        vid, model, version, soft_str, ptype, sol,
        xml_tag(xml, "sdkVersion"), xml_tag(xml, "securityPatch"), spath, size, xml_tag(xml, "sha256").lower(),
        int(xml_tag(xml, "payloadOffset") or 0), int(xml_tag(xml, "metadataSize") or 0), url,
    )


def export_json(db, out_path):
    cur = db.execute("""
        SELECT version_id, model, version, base_version, sdk, patch, size, sha256, payload_offset, metadata_size, url
        FROM packages ORDER BY version_id DESC
    """)
    cols = [d[0] for d in cur.description]
    all_rows = cur.fetchall()
    # 数据库保留全部 version_id；导出时按“同一构建”去重，保留 version_id 最大的一条。
    rows = []
    seen = set()
    for row in all_rows:
        item = dict(zip(cols, row))
        key = (item["model"], item["version"], item["base_version"], item["sha256"])
        if key in seen:
            continue
        seen.add(key)
        rows.append({k: item[k] for k in EXPORT_FIELDS})
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    log.info(f"已导出 {len(rows)} 条干净全量包到 {out_path}（去重 {len(all_rows) - len(rows)} 条）")


def main():
    ap = argparse.ArgumentParser(description="荣耀 CDN 全量包增量建库工具")
    ap.add_argument("--start", type=int, default=960000, help="起始 versionId（默认 960000）")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--up-only", action="store_true", help="仅向上(+1)扫描")
    grp.add_argument("--both", action="store_true", help="双向扫描（默认仅向下）")
    ap.add_argument("--batch", type=int, default=0, help="最大同时在飞的 versionId 数（0=自动：直连 50，代理池按节点数放大）")
    ap.add_argument("--rate", type=float, default=10.0, help="每秒最多发起多少次 HTTP 请求；启用代理池后为每个节点各自的速率（默认 10.0）")
    ap.add_argument("--stats", action="store_true", help="每秒打印一次吞吐：包/s、full包/s、404包/s、403包/s")
    ap.add_argument("--stop-404", type=int, default=2000, help="连续多少个404停止该方向")
    ap.add_argument("--max-id", type=int, default=None, help="UP 方向探测上限：versionId 超过它就停止向上（默认不限，只靠 stop-404 刹车）")
    ap.add_argument("--recheck-404-days", type=int, default=7, help="404 记录多少天后允许重查（默认 7 天）")
    ap.add_argument("--export", default="packages.json", help="导出JSON路径")
    ap.add_argument("--export-only", action="store_true", help="仅从数据库导出JSON不扫描")
    ap.add_argument("--proxy", action="append", default=[], help="HTTP 代理地址，可重复，如 http://127.0.0.1:20100")
    ap.add_argument("--proxy-file", help="代理列表文件，每行一个地址（或 名称<TAB>地址）")
    ap.add_argument("--host", help="覆盖 CDN 域名；默认直连用 update-mobile，启用代理池时用 update.hihonorcdn.com")
    ap.add_argument("--no-proxy-check", action="store_true", help="启用代理池时跳过启动预检（默认会先剔除 403/不可用节点）")
    ap.add_argument("--no-proxy-scan", action="store_true", help="filelist 直连，仅 Range 走代理（默认 filelist 也走代理）")
    ap.add_argument("--proxy-scan", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--proxy-check-existing", default="970903,977725,977147", help="预检要求返回 200 的已知存在 versionId，逗号分隔")
    ap.add_argument("--proxy-check-missing", default="970904,970906", help="预检要求返回可信 404 的已知不存在 versionId，逗号分隔")
    ap.add_argument("--proxy-check-id", type=int, default=None, help=argparse.SUPPRESS)  # 兼容旧参数：作为额外存在 ID
    args = ap.parse_args()

    global REQ_INTERVAL, PROXY_POOL, PROXY_SCAN, HOST, CONTENT_HOST, STATS_MODE, RECHECK_404_DAYS, MAX_ID
    MAX_ID = args.max_id
    REQ_INTERVAL = 1.0 / max(args.rate, 0.1)
    STATS_MODE = args.stats
    RECHECK_404_DAYS = max(1, args.recheck_404_days)
    try:
        existing_ids = parse_id_list(args.proxy_check_existing)
        missing_ids = parse_id_list(args.proxy_check_missing)
    except ValueError:
        ap.error("--proxy-check-existing/--proxy-check-missing 必须是逗号分隔的整数")
    if not existing_ids or not missing_ids:
        ap.error("--proxy-check-existing/--proxy-check-missing 不能为空")
    if args.proxy_check_id and args.proxy_check_id not in existing_ids:
        existing_ids.insert(0, args.proxy_check_id)
    proxy_urls = list(args.proxy)
    if args.proxy_file:
        proxy_urls.extend(load_proxy_file(args.proxy_file))
    PROXY_POOL = ProxyPool(proxy_urls) if proxy_urls else None
    # 代理 filelist 优先 curl UA（403 时回退浏览器 UA），默认 filelist 和 Range 都走代理。
    PROXY_SCAN = PROXY_POOL is not None and not args.no_proxy_scan
    if args.host:
        HOST = args.host
        CONTENT_HOST = args.host
    elif PROXY_POOL is not None:
        # 代理默认走 update.hihonorcdn.com；用户可用 --host 显式切到 mobile。
        CONTENT_HOST = "update.hihonorcdn.com"
    if PROXY_POOL is not None and not args.no_proxy_check:
        good = check_proxy_pool(PROXY_POOL, CONTENT_HOST, existing_ids, missing_ids)
        if not good:
            raise SystemExit("代理池预检后没有可用节点")
        PROXY_POOL = ProxyPool(good)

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
    if args.batch > 0:
        window = max(1, args.batch)
    elif PROXY_POOL is not None:
        window = max(50, len(PROXY_POOL) * 3)
    else:
        window = 50
    next_id = {"UP": up_cur, "DOWN": down_cur}
    step = {"UP": 1, "DOWN": -1}
    pending_ids = {"UP": deque(), "DOWN": deque()}
    results_map = {}
    streak = {"UP": 0, "DOWN": 0}
    pending = 0
    last_dir = "DOWN"
    result_q = queue.Queue()
    uncommitted = 0
    processed = 0
    stats = {"404": 0, "200": 0, "full": 0, "full_skip": 0, "err": 0}
    FAILED = set()
    last_progress = time.time()
    rate_lock = threading.Lock()
    rates = {"total": 0, "full": 0, "404": 0, "403": 0}
    rate_stop = threading.Event()

    if PROXY_POOL is not None:
        mode_text = "filelist+Range" if PROXY_SCAN else "仅 Range"
        log.info(f"代理池已启用：{len(PROXY_POOL)} 个节点，{mode_text} 走代理，每节点 {args.rate}/s，窗口={window}")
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
        result_q.put((vid, direction, status, pkg, xml))

    def already_scanned(vid):
        row = db.execute(
            """
            SELECT 1 FROM scanned_ids
            WHERE version_id = ?
              AND (
                  status = 200
                  OR (status = 404 AND recheck_after IS NOT NULL AND recheck_after > CURRENT_TIMESTAMP)
              )
            """,
            (vid,),
        ).fetchone()
        return row is not None

    def retry_ids(ids, rounds=3):
        """把一批失败 ID 重新探一遍，成功的照常入库，返回仍失败的。"""
        still = list(ids)
        for rnd in range(1, rounds + 1):
            nxt = []
            for vid in still:
                try:
                    _, status, xml = fetch_xml(vid)
                except Exception:
                    nxt.append(vid)
                    continue
                if status in (200, 404):
                    recheck = (datetime.now(timezone.utc) + timedelta(days=RECHECK_404_DAYS)).strftime("%Y-%m-%d %H:%M:%S") if status == 404 else None
                    db.execute(
                        """
                        INSERT INTO scanned_ids (version_id, status, recheck_after, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(version_id) DO UPDATE SET
                            status = excluded.status,
                            recheck_after = excluded.recheck_after,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (vid, status, recheck),
                    )
                    if status == 200 and "<packageType>full</packageType>" in xml and "<packageSolution>base</packageSolution>" in xml:
                        try:
                            pkg = parse_full_base(vid, xml)
                            db.execute("""
                                INSERT OR REPLACE INTO packages (
                                    version_id, model, version, base_version, package_type, solution,
                                    sdk, patch, spath, size, sha256, payload_offset, metadata_size, url
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, pkg)
                            log.info(f"[FULL-RETRY] v{pkg[0]} | {pkg[1]} {pkg[2]}")
                        except Exception as e:
                            nxt.append(vid)
                            log.warning(f"v{vid} 补扫解析失败: {e}")
                else:
                    nxt.append(vid)
            db.commit()
            still = nxt
            log.info(f"补扫第 {rnd} 轮：仍未成功 {len(still)} 个")
            if not still:
                break
            time.sleep(1.5 * rnd)
        return still

    # 上一轮遗留的失败 ID 先补一遍
    if os.path.exists("blocked.json"):
        try:
            prev = [int(x) for x in json.load(open("blocked.json", encoding="utf-8"))]
        except Exception:
            prev = []
        if prev:
            log.info(f"上轮遗留 {len(prev)} 个失败 ID，先补扫")
            left = retry_ids(prev, 2)
            if left:
                with open("blocked.json", "w", encoding="utf-8") as f:
                    json.dump(sorted(left), f)
            else:
                os.remove("blocked.json")

    def report_rates():
        while not rate_stop.wait(1.0):
            with rate_lock:
                snap = dict(rates)
                for key in rates:
                    rates[key] = 0
            log.info(f"[RATE] 包/s={snap['total']} full包/s={snap['full']} 404包/s={snap['404']} 403包/s={snap['403']} | UP游标={next_id['UP']} DOWN游标={next_id['DOWN']}")

    if args.stats:
        threading.Thread(target=report_rates, daemon=True).start()

    try:
        while pending or active["UP"] or active["DOWN"]:
            # 连续窗口：保持最多 window 个 ID 在飞，完成一个补一个，不再整批等待
            while pending < window:
                order = ("DOWN", "UP") if last_dir == "UP" else ("UP", "DOWN")
                direction = next((d for d in order if active[d]), None)
                if direction is None:
                    break
                vid = next_id[direction]
                if direction == "UP" and MAX_ID is not None and vid > MAX_ID:
                    if active["UP"]:
                        log.info(f"UP 到达设定上限 {MAX_ID}，结束向上探测")
                    active["UP"] = False
                    continue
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
                vid, direction, status, pkg, xml = result_q.get(timeout=1.0)
            except queue.Empty:
                if not STATS_MODE and time.time() - last_progress >= 30:
                    log.info(f"进度：已处理 {processed} | 404 {stats['404']} | FULL {stats['full']} | 跳过full {stats['full_skip']} | 其他200 {stats['200']} | 失败 {stats['err']} | 游标 UP {next_id['UP']} / DOWN {next_id['DOWN']}")
                    last_progress = time.time()
                continue
            pending -= 1
            processed += 1
            with rate_lock:
                rates["total"] += 1
                if status == 404:
                    rates["404"] += 1
                elif status == 403:
                    rates["403"] += 1
                if pkg is not None:
                    rates["full"] += 1

            is_full = status == 200 and "<packageType>full</packageType>" in xml
            # 高位区间 CDN 会对不存在的 ID 回 200 + 残缺 filelist（只有 ota.bin，
            # 没有 packageType），这种响应不能当成"这个 ID 存在"，否则 streak
            # 永远清不到 0，向上扫描就会一路探到天上。只有带 packageType 的
            # 200 才算真实存在的包（含增量包）。
            has_type = status == 200 and "<packageType>" in (xml or "")
            if status == 404:
                stats["404"] += 1
                log.debug(f"[404] v{vid}")
            elif status == 200:
                if pkg is None:
                    if is_full:
                        sol = xml_tag(xml, "packageSolution")
                        size = int(xml_tag(xml, "size") or 0)
                        spath = xml_tag(xml, "spath")
                        if sol != "base":
                            reason = f"solution={sol or '空'}，不是 base"
                        elif size < 1_000_000_000:
                            reason = f"size={size / 1e9:.2f}GB，小于 1GB"
                        elif not spath:
                            reason = "无 spath"
                        else:
                            reason = "未通过过滤"
                        stats["full_skip"] += 1
                        log.debug(f"[FULL-SKIP] v{vid} | solution={sol or '空'} | {size / 1e9:.2f}GB | spath={spath or '空'} | {reason}")
                    else:
                        stats["200"] += 1
                        log.debug(f"[200] v{vid} 非 full" + ("" if has_type else "（残缺响应，无 packageType）"))
            else:
                stats["err"] += 1
                FAILED.add(vid)
                if status == 403 and STATS_MODE:
                    log.debug(f"[ERR] v{vid} status=403")
                else:
                    log.warning(f"[ERR] v{vid} status={status}")

            # 残缺的 200（无 packageType）按「本次没有包」入库，并留着 7 天后重查；
            # 记成 200 会让它永远不再被扫，万一以后真上线就漏了。
            blank_200 = status == 200 and not has_type
            if status == 404 or status == 200:
                recorded = 404 if blank_200 else 200
                recheck_after = None
                if recorded == 404:
                    recheck_after = (
                        datetime.now(timezone.utc) + timedelta(days=RECHECK_404_DAYS)
                    ).strftime("%Y-%m-%d %H:%M:%S")
                db.execute(
                    """
                    INSERT INTO scanned_ids (version_id, status, recheck_after, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(version_id) DO UPDATE SET
                        status = excluded.status,
                        recheck_after = excluded.recheck_after,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (vid, recorded, recheck_after),
                )
                uncommitted += 1
            if pkg is not None:
                db.execute("""
                    INSERT OR REPLACE INTO packages (
                        version_id, model, version, base_version, package_type, solution,
                        sdk, patch, spath, size, sha256, payload_offset, metadata_size, url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, pkg)
                if not STATS_MODE:
                    log.info(f"[FULL] v{pkg[0]} | {pkg[1]} {pkg[2]} | base={pkg[3]} | {pkg[9]/1e9:.2f}GB | patch={pkg[7]}")
                uncommitted += 1
            if uncommitted >= 50:
                db.commit()
                uncommitted = 0

            # 按 ID 顺序推进连续 404 计数，避免乱序结果误判
            results_map[vid] = (status, pkg is not None)
            pending_q = pending_ids[direction]
            while pending_q and pending_q[0] in results_map:
                old_vid = pending_q.popleft()
                old_status, old_has_full = results_map.pop(old_vid)
                if old_status == 200 and old_has_full:
                    streak[direction] = 0
                else:
                    # 「没有包」包括：404、403、200 但残缺（无 packageType）、
                    # 以及 200 但只是增量包。实测高位区间 CDN 会对大量不存在的 ID
                    # 回 200 + 某个增量包的 filelist，若把这种也当成"存在"，
                    # streak 永远清不到 0，向上扫描会一路探到天上（曾扫到 100 万）。
                    streak[direction] += 1
                    if streak[direction] >= args.stop_404 and active[direction]:
                        active[direction] = False
                        log.info(f"[{direction}] 连续 {streak[direction]} 个 ID 没有新的 full 包，停止该方向。")
        if FAILED:
            log.info(f"收尾补扫 {len(FAILED)} 个失败 ID")
            left = retry_ids(sorted(FAILED), 3)
            try:
                if left:
                    with open("blocked.json", "w", encoding="utf-8") as f:
                        json.dump(sorted(left), f)
                    log.info(f"未解决的 {len(left)} 个 ID 写入 blocked.json（下轮开跑先补它们）")
                elif os.path.exists("blocked.json"):
                    os.remove("blocked.json")
                    log.info("本轮没有遗留失败 ID，已清掉 blocked.json")
            except Exception as e:
                log.warning(f"blocked.json 写入失败: {e}")
    except KeyboardInterrupt:
        log.info("收到中断信号，正在保存并导出当前成果...")
    finally:
        rate_stop.set()
        db.commit()
        log.info(f"扫描结束：UP 游标 {next_id['UP']} / DOWN 游标 {next_id['DOWN']}")
        export_json(db, args.export)
        db.close()


if __name__ == "__main__":
    main()
