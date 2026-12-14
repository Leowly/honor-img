"""scan list：全量包扫描。"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from loguru import logger

from ..cdn import (
    CdnClient,
    is_valid_404,
    is_valid_filelist,
    xml_tag,
)
from ..config import DEFAULT_HOST, parse_id_list
from ..models import Package
from ..payload import (
    parse_software_ver,
    parse_version_mbn,
    read_zip_versions,
)
from ..proxy.check import check_proxy_pool
from ..proxy.pool import ProxyPool, RateLimiter
from ..storage.db import Database

log = logger.bind(kind="item")
summary_log = logger.bind(kind="summary")


@dataclass
class ScanListOptions:
    db_path: str = "honor_img_index.db"
    start: int = 960000
    end: int | None = None
    direction: str = "down"
    rate: float = 10.0
    window: int = 0
    stop_404: int = 2000
    limit: int = 0
    rescan: str = "none"
    stats: bool = False
    host: str = DEFAULT_HOST
    proxy_urls: list[str] = field(default_factory=list)
    proxy_check: bool = True
    proxy_scan: bool = True
    check_existing: str = "970903,977725,977147"
    check_missing: str = "970904,970906"


def parse_package(vid: int, xml: str, client: CdnClient) -> Package | None:
    ptype = xml_tag(xml, "packageType")
    sol = xml_tag(xml, "packageSolution")
    spath = xml_tag(xml, "spath")
    size = int(xml_tag(xml, "size") or 0)
    if ptype != "full" or sol != "base" or size < 1_000_000_000 or not spath:
        return None

    url = client.package_url(vid, spath)

    def fetch_range(byte_range: str) -> bytes:
        return client.get_range(url, byte_range, label=f"v{vid} zip")

    vers = read_zip_versions(size, fetch_range)
    model, version = parse_version_mbn(vers.get("VERSION.MBN", ""))
    base_version = parse_software_ver(vers.get("SOFTWARE_VER.MBN", ""))
    if not model or not version:
        raise ValueError("VERSION.mbn 中缺少 model/version")
    return Package(
        version_id=vid,
        model=model,
        version=version,
        base_version=base_version,
        patch=xml_tag(xml, "securityPatch"),
        size=size,
        sha256=xml_tag(xml, "sha256").lower(),
        payload_offset=int(xml_tag(xml, "payloadOffset") or 0),
        metadata_size=int(xml_tag(xml, "metadataSize") or 0),
        spath=spath,
        kernel=None,
    )


def _status_text(status: int, xml: str) -> str:
    is_full = status == 200 and "<packageType>full</packageType>" in xml
    if not is_full:
        return "[200] 非 full"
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
    return f"[FULL-SKIP] solution={sol or '空'} | {size / 1e9:.2f}GB | spath={spath or '空'} | {reason}"


def run_scan_list(
    opts: ScanListOptions,
    *,
    client: CdnClient | None = None,
    db: Database | None = None,
) -> dict:
    if opts.direction not in ("down", "up", "both"):
        raise ValueError("direction 只能是 down/up/both")
    if opts.rescan not in ("none", "all", "404"):
        raise ValueError("rescan 只能是 none/all/404")
    if opts.rate <= 0:
        raise ValueError("rate 必须大于 0")
    if opts.start <= 0:
        raise ValueError("start 必须是正整数")

    own_db = db is None
    if db is None:
        db = Database(opts.db_path)

    pool = ProxyPool(opts.proxy_urls) if opts.proxy_urls else None
    if pool is not None and opts.proxy_check:
        existing_ids = parse_id_list(opts.check_existing)
        missing_ids = parse_id_list(opts.check_missing)
        if not existing_ids or not missing_ids:
            raise ValueError("预检 ID 列表不能为空")
        probe_client = client or CdnClient(
            host=opts.host, proxy_pool=pool, rate_limiter=RateLimiter(opts.rate)
        )
        good = check_proxy_pool(probe_client, existing_ids, missing_ids)
        if not good:
            raise RuntimeError("代理池预检后没有可用节点")
        pool = ProxyPool(good)
        if client is None:
            client = None  # 下面统一重建

    if client is None:
        limiter = RateLimiter(opts.rate)
        client = CdnClient(host=opts.host, proxy_pool=pool, rate_limiter=limiter)
    elif pool is not None and client.proxy_pool is None:
        client.proxy_pool = pool

    use_proxy = bool(opts.proxy_urls) and opts.proxy_scan
    if opts.window > 0:
        window = max(1, opts.window)
    elif pool is not None:
        window = max(50, len(pool) * 3)
    else:
        window = 50

    up_cur, down_cur = opts.start, opts.start - 1
    if opts.direction == "up":
        active = {"UP": True, "DOWN": False}
    elif opts.direction == "both":
        active = {"UP": True, "DOWN": True}
    else:
        active = {"UP": False, "DOWN": True}
    mode = opts.direction.upper()
    next_id = {"UP": up_cur, "DOWN": down_cur}
    step = {"UP": 1, "DOWN": -1}
    pending_ids = {"UP": deque(), "DOWN": deque()}
    results_map: dict[int, int] = {}
    streak = {"UP": 0, "DOWN": 0}
    pending = 0
    last_dir = "DOWN"
    result_q: queue.Queue = queue.Queue()
    uncommitted = 0
    processed = 0
    started = 0
    stats = {"404": 0, "200": 0, "full": 0, "full_skip": 0, "err": 0}
    last_progress = time.time()
    rate_lock = threading.Lock()
    rates = {"total": 0, "full": 0, "404": 0, "403": 0}
    rate_stop = threading.Event()
    stopping = False

    if pool is not None:
        mode_text = "filelist+Range" if opts.proxy_scan else "仅 Range"
        summary_log.info(
            f"代理池已启用：{len(pool)} 个节点，{mode_text} 走代理，"
            f"每节点 {opts.rate}/s，窗口={window}"
        )
    summary_log.info(
        f"开始扫描：[{mode}] UP {up_cur} / DOWN {down_cur}，"
        f"rate={opts.rate}/s，窗口={window}"
    )

    def worker(vid: int, direction: str) -> None:
        status, xml, pkg = -1, "", None
        try:
            resp = client.get_filelist(vid, use_proxy=use_proxy)
            status = resp.status
            xml = resp.body.decode("utf-8", errors="ignore")
            if status == 200:
                if not is_valid_filelist(xml):
                    status = -1
                elif "<packageType>full</packageType>" in xml and "<packageSolution>base</packageSolution>" in xml:
                    try:
                        pkg = parse_package(vid, xml, client)
                    except Exception as exc:
                        log.warning(f"v{vid} 解析失败: {exc}")
                        status = -1
            elif status == 404:
                if not is_valid_404(xml):
                    status = -1
            else:
                status = -1 if status in (200, 404) else status
        except Exception as exc:
            status = -1
            log.debug(f"v{vid} 扫描异常: {exc}")
        result_q.put((vid, direction, status, pkg, xml))

    def report_rates() -> None:
        while not rate_stop.wait(1.0):
            with rate_lock:
                snap = dict(rates)
                for key in rates:
                    rates[key] = 0
            logger.bind(kind="stats").info(
                f"[RATE] req/s={snap['total']} full/s={snap['full']} "
                f"404/s={snap['404']} 403/s={snap['403']} active={pending} "
                f"up={next_id['UP']} down={next_id['DOWN']}"
            )

    stats_thread = None
    if opts.stats:
        stats_thread = threading.Thread(target=report_rates, daemon=True)
        stats_thread.start()

    try:
        while pending or active["UP"] or active["DOWN"]:
            while pending < window and not stopping:
                if opts.limit and started >= opts.limit:
                    active["UP"] = active["DOWN"] = False
                    break
                order = ("DOWN", "UP") if last_dir == "UP" else ("UP", "DOWN")
                direction = next((d for d in order if active[d]), None)
                if direction is None:
                    break
                vid = next_id[direction]
                if direction == "DOWN" and vid <= 0:
                    active[direction] = False
                    continue
                if opts.end is not None:
                    if direction == "DOWN" and vid < opts.end:
                        active[direction] = False
                        continue
                    if direction == "UP" and vid > opts.end:
                        active[direction] = False
                        continue
                next_id[direction] += step[direction]
                if db.already_scanned(vid, opts.rescan):
                    log.debug(f"[SKIP] v{vid}")
                    continue
                pending_ids[direction].append(vid)
                threading.Thread(
                    target=worker, args=(vid, direction), daemon=True
                ).start()
                pending += 1
                started += 1
                last_dir = direction
                if opts.limit and started >= opts.limit:
                    active["UP"] = active["DOWN"] = False
                    break

            if pending == 0:
                if not (active["UP"] or active["DOWN"]):
                    break
                continue

            try:
                vid, direction, status, pkg, xml = result_q.get(timeout=1.0)
            except queue.Empty:
                if not opts.stats and time.time() - last_progress >= 30:
                    summary_log.info(
                        f"进度：已处理 {processed} | 404 {stats['404']} | "
                        f"FULL {stats['full']} | 跳过full {stats['full_skip']} | "
                        f"其他200 {stats['200']} | 失败 {stats['err']} | "
                        f"游标 UP {next_id['UP']} / DOWN {next_id['DOWN']}"
                    )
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

            if status == 404:
                stats["404"] += 1
                log.debug(f"[404] v{vid}")
            elif status == 200:
                if pkg is None:
                    if "<packageType>full</packageType>" in xml:
                        stats["full_skip"] += 1
                        log.debug(f"[FULL-SKIP] v{vid} | {_status_text(status, xml)}")
                    else:
                        stats["200"] += 1
                        log.debug(f"[200] v{vid} 非 full")
                else:
                    stats["full"] += 1
            else:
                stats["err"] += 1
                log.warning(f"[ERR] v{vid} status={status}")

            if status in (200, 404):
                db.upsert_scanned(vid, status)
                uncommitted += 1
            if pkg is not None:
                db.upsert_package(pkg)
                uncommitted += 1
                log.info(
                    f"[FULL] v{pkg.version_id} | {pkg.model} {pkg.version} | "
                    f"base={pkg.base_version} | {pkg.size / 1e9:.2f}GB | patch={pkg.patch}"
                )
            if uncommitted >= 50:
                db.commit()
                uncommitted = 0

            results_map[vid] = status
            pending_q = pending_ids[direction]
            while pending_q and pending_q[0] in results_map:
                old_vid = pending_q.popleft()
                old_status = results_map.pop(old_vid)
                if old_status == 404:
                    streak[direction] += 1
                    if (
                        opts.stop_404 > 0
                        and streak[direction] >= opts.stop_404
                        and active[direction]
                    ):
                        active[direction] = False
                        log.debug(
                            f"[{direction}] 连续 404 达到 {opts.stop_404}，停止该方向。"
                        )
                elif old_status == 200:
                    streak[direction] = 0
    except KeyboardInterrupt:
        summary_log.info("收到中断信号，停止启动新任务，等待已启动请求收尾...")
        stopping = True
        active["UP"] = active["DOWN"] = False
        while pending:
            try:
                vid, direction, status, pkg, xml = result_q.get(timeout=1.0)
            except queue.Empty:
                continue
            pending -= 1
            processed += 1
            if status in (200, 404):
                db.upsert_scanned(vid, status)
                uncommitted += 1
            if pkg is not None:
                db.upsert_package(pkg)
                uncommitted += 1
                log.info(
                    f"[FULL] v{pkg.version_id} | {pkg.model} {pkg.version} | "
                    f"base={pkg.base_version} | {pkg.size / 1e9:.2f}GB | patch={pkg.patch}"
                )
            if status == 404:
                stats["404"] += 1
            elif status == 200:
                if pkg is not None:
                    stats["full"] += 1
                else:
                    stats["200"] += 1
            else:
                stats["err"] += 1
            if uncommitted >= 50:
                db.commit()
                uncommitted = 0
    finally:
        rate_stop.set()
        if stats_thread is not None:
            stats_thread.join(timeout=2)
        db.commit()
        counts = db.counts()
        summary_log.info(
            f"扫描结束：UP 游标 {next_id['UP']} / DOWN 游标 {next_id['DOWN']}，"
            f"本轮处理 {processed}，404 {stats['404']}，FULL {stats['full']}，"
            f"跳过full {stats['full_skip']}，其他200 {stats['200']}，失败 {stats['err']}"
        )
        if own_db:
            db.close()

    return {
        "processed": processed,
        "started": started,
        "full": stats["full"],
        "scanned": counts["scanned"],
        "packages": counts["packages"],
    }
