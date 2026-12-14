"""内核提取与 scan kernel / find kernel 业务逻辑。"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from loguru import logger

from ..cdn import CdnClient
from ..config import DEFAULT_HOST
from ..models import Package
from ..payload import PayloadError, extract_kernel_from_image, extract_part
from ..proxy.pool import ProxyPool
from ..storage.db import Database
from ..utils import version_matches

log = logger.bind(kind="item")
summary_log = logger.bind(kind="summary")


@dataclass
class ScanKernelOptions:
    db_path: str = "honor_img_index.db"
    ids: list[int] = field(default_factory=list)
    threads: int = 20
    limit: int = 0
    model: str | None = None
    retry_failed: bool = False
    list_failed: bool = False
    force: bool = False
    dry_run: bool = False
    stats: bool = False
    host: str = DEFAULT_HOST
    proxy_urls: list[str] = field(default_factory=list)


@dataclass
class FindKernelOptions:
    db_path: str = "honor_img_index.db"
    version: str = ""
    kernel: str = ""
    model: str | None = None
    threads: int = 8
    limit: int = 0
    exact: bool = False
    retry_failed: bool = False
    dry_run: bool = False
    host: str = DEFAULT_HOST
    proxy_urls: list[str] = field(default_factory=list)


def extract_kernel(client: CdnClient, pkg: Package) -> str:
    url = client.package_url(pkg.version_id, pkg.spath)

    def fetch_range(byte_range: str) -> bytes:
        return client.get_range(url, byte_range, label=f"v{pkg.version_id} boot")

    image = extract_part(
        fetch_range,
        pkg.payload_offset,
        pkg.metadata_size,
        "boot",
    )
    kernel = extract_kernel_from_image(image)
    if not kernel:
        raise PayloadError("未提取到内核版本")
    return kernel


def make_client(host: str, proxy_urls: list[str]) -> CdnClient:
    pool = ProxyPool(proxy_urls) if proxy_urls else None
    return CdnClient(host=host, proxy_pool=pool)


@dataclass(frozen=True)
class KernelResult:
    package: Package
    kernel: str
    error: str | None = None


class KernelTaskQueue:
    """动态内核任务队列，供 scan all 边扫描边提取内核。"""

    def __init__(
        self,
        client: CdnClient,
        *,
        threads: int = 8,
        retry_delay: float = 3.0,
    ):
        if threads < 1:
            raise ValueError("threads 必须大于等于 1")
        self.client = client
        self.threads = threads
        self.retry_delay = retry_delay
        self._cond = threading.Condition()
        self._tasks: deque[Package] = deque()
        self._queued_ids: set[int] = set()
        self._stopping = False
        self._cancel_pending = False
        self._results: queue.Queue[KernelResult] = queue.Queue()
        self._workers: list[threading.Thread] = []
        self._started = False
        self._counters = {
            "submitted": 0,
            "done": 0,
            "ok": 0,
            "fail": 0,
            "active": 0,
            "cancelled": 0,
        }

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._workers = [
            threading.Thread(
                target=self._worker,
                name=f"kernel-{i + 1}",
                daemon=True,
            )
            for i in range(self.threads)
        ]
        for worker in self._workers:
            worker.start()

    def submit(self, pkg: Package) -> bool:
        with self._cond:
            if self._stopping:
                return False
            if pkg.version_id in self._queued_ids:
                return False
            self._tasks.append(pkg)
            self._queued_ids.add(pkg.version_id)
            self._counters["submitted"] += 1
            self._cond.notify()
            return True

    def _worker(self) -> None:
        while True:
            with self._cond:
                while not self._tasks and not self._stopping:
                    self._cond.wait()
                if self._stopping and (self._cancel_pending or not self._tasks):
                    return
                pkg = self._tasks.popleft()
                self._queued_ids.discard(pkg.version_id)
                self._counters["active"] += 1

            kernel = ""
            error: str | None = None
            for attempt in range(2):
                try:
                    kernel = extract_kernel(self.client, pkg)
                    error = None
                    break
                except Exception as exc:
                    if attempt == 0:
                        log.debug(
                            f"v{pkg.version_id} 内核提取失败，"
                            f"{self.retry_delay:g}s 后重试一次: {exc}"
                        )
                        time.sleep(self.retry_delay)
                    else:
                        kernel = ""
                        error = str(exc)

            with self._cond:
                self._counters["active"] -= 1
                self._counters["done"] += 1
                if error:
                    self._counters["fail"] += 1
                else:
                    self._counters["ok"] += 1
            self._results.put(KernelResult(package=pkg, kernel=kernel, error=error))

    def poll(self) -> list[KernelResult]:
        results: list[KernelResult] = []
        while True:
            try:
                results.append(self._results.get_nowait())
            except queue.Empty:
                return results

    def stats(self) -> dict[str, int]:
        with self._cond:
            snapshot = dict(self._counters)
            snapshot["queued"] = len(self._tasks)
            return snapshot

    def finish(self, *, cancel_pending: bool = False) -> None:
        """停止接收新任务；默认处理完队列，cancel_pending=True 时丢弃排队任务。"""
        with self._cond:
            self._stopping = True
            self._cancel_pending = cancel_pending
            if cancel_pending and self._tasks:
                cancelled = len(self._tasks)
                self._tasks.clear()
                self._queued_ids.clear()
                self._counters["cancelled"] += cancelled
            self._cond.notify_all()
        for worker in self._workers:
            worker.join()


def run_kernel_tasks(
    db: Database,
    client: CdnClient,
    packages: list[Package],
    *,
    threads: int = 20,
    stats: bool = False,
    retry_delay: float = 3.0,
) -> dict:
    total = len(packages)
    if total == 0:
        return {"total": 0, "ok": 0, "fail": 0, "done": 0}
    threads = max(1, int(threads))

    def worker(pkg: Package):
        with lock:
            counters["active"] += 1
        try:
            for attempt in range(2):
                try:
                    kernel = extract_kernel(client, pkg)
                    return pkg.version_id, kernel, None
                except Exception as exc:
                    if attempt == 0:
                        log.debug(
                            f"v{pkg.version_id} 提取失败，{retry_delay:g}s 后重试一次: {exc}"
                        )
                        time.sleep(retry_delay)
                    else:
                        return pkg.version_id, "", str(exc)
        finally:
            with lock:
                counters["active"] -= 1

    lock = threading.Lock()
    counters = {
        "done": 0,
        "ok": 0,
        "fail": 0,
        "active": 0,
        "rate_pkg": 0,
        "rate_ok": 0,
        "rate_fail": 0,
    }
    stop = threading.Event()
    started_at = time.monotonic()

    def report_stats() -> None:
        while not stop.wait(1.0):
            with lock:
                done = counters["done"]
                active = counters["active"]
                rate_pkg = counters["rate_pkg"]
                rate_ok = counters["rate_ok"]
                rate_fail = counters["rate_fail"]
                counters["rate_pkg"] = counters["rate_ok"] = counters["rate_fail"] = 0
            elapsed = time.monotonic() - started_at
            eta = (total - done) * elapsed / done if done else None
            eta_text = f"{eta:.0f}s" if eta is not None else "?"
            logger.bind(kind="stats").info(
                f"[RATE] pkg/s={rate_pkg} ok/s={rate_ok} fail/s={rate_fail} "
                f"active={active} done={done} total={total} eta={eta_text}"
            )

    stats_thread = None
    if stats:
        stats_thread = threading.Thread(target=report_stats, daemon=True)
        stats_thread.start()

    executor = ThreadPoolExecutor(max_workers=threads)
    futures = [executor.submit(worker, pkg) for pkg in packages]
    handled: set[int] = set()
    uncommitted = 0

    def handle(fut) -> None:
        nonlocal uncommitted
        vid, kernel, error = fut.result()
        db.set_kernel(vid, kernel)
        uncommitted += 1
        with lock:
            counters["done"] += 1
            counters["rate_pkg"] += 1
            if error:
                counters["fail"] += 1
                counters["rate_fail"] += 1
            else:
                counters["ok"] += 1
                counters["rate_ok"] += 1
        pkg = by_id.get(vid)
        if error:
            log.warning(
                f"[FAIL] v{vid} | {pkg.model if pkg else ''} "
                f"{pkg.version if pkg else ''}: {error}"
            )
        else:
            log.info(
                f"[{counters['done']}/{total}] v{vid} | "
                f"{pkg.model if pkg else ''} {pkg.version if pkg else ''} -> {kernel}"
            )
        if uncommitted >= 50:
            db.commit()
            uncommitted = 0

    by_id = {p.version_id: p for p in packages}
    try:
        for fut in as_completed(futures):
            handled.add(id(fut))
            handle(fut)
    except KeyboardInterrupt:
        summary_log.info("收到中断，停止提交新任务，等待已运行任务收尾保存...")
        for fut in futures:
            fut.cancel()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        # 中断时，已开始执行的线程可能刚刚完成，补记它们的结果。
        for fut in futures:
            if fut.done() and not fut.cancelled() and id(fut) not in handled:
                handled.add(id(fut))
                try:
                    handle(fut)
                except Exception as exc:
                    log.warning(f"收集中断任务结果失败: {exc}")
        db.commit()
        stop.set()
        if stats_thread is not None:
            stats_thread.join(timeout=2)

    with lock:
        result = {
            "total": total,
            "done": counters["done"],
            "ok": counters["ok"],
            "fail": counters["fail"],
        }
    summary_log.info(
        f"内核扫描结束：成功 {result['ok']}，失败 {result['fail']}，"
        f"已处理 {result['done']}/{total}"
    )
    return result


def _select_scan_kernel_packages(db: Database, opts: ScanKernelOptions) -> list[Package]:
    if opts.ids:
        return db.packages(
            ids=opts.ids,
            model=opts.model,
            kernel_mode="all",
            limit=opts.limit,
        )
    if opts.force:
        mode = "all"
    elif opts.retry_failed:
        mode = "failed"
    else:
        mode = "null"
    return db.packages(model=opts.model, kernel_mode=mode, limit=opts.limit)


def run_scan_kernel(
    opts: ScanKernelOptions,
    *,
    client: CdnClient | None = None,
    db: Database | None = None,
    retry_delay: float = 3.0,
) -> dict:
    if opts.threads < 1:
        raise ValueError("threads 必须大于等于 1")
    own_db = db is None
    if db is None:
        db = Database(opts.db_path)
    try:
        if opts.list_failed:
            failed = db.list_failed(model=opts.model, limit=opts.limit)
            for pkg in failed:
                log.info(f"[FAILED] v{pkg.version_id} | {pkg.model} {pkg.version}")
            summary_log.info(f"失败条目共 {len(failed)} 条")
            return {"failed": len(failed)}

        packages = _select_scan_kernel_packages(db, opts)
        if opts.ids:
            found = {p.version_id for p in packages}
            missing = [vid for vid in opts.ids if vid not in found]
            if missing:
                summary_log.warning(f"数据库中没有这些 version_id: {missing}")
        summary_log.info(
            f"scan kernel：待处理 {len(packages)} 条，线程 {opts.threads}，"
            f"model={opts.model or '全部'}"
        )
        if opts.dry_run:
            for pkg in packages:
                log.info(
                    f"[DRY] v{pkg.version_id} | {pkg.model} {pkg.version} | "
                    f"kernel={pkg.kernel!r}"
                )
            return {"total": len(packages), "dry_run": True}
        if not packages:
            return {"total": 0, "done": 0, "ok": 0, "fail": 0}
        if client is None:
            client = make_client(opts.host, opts.proxy_urls)
        return run_kernel_tasks(
            db,
            client,
            packages,
            threads=opts.threads,
            stats=opts.stats,
            retry_delay=retry_delay,
        )
    finally:
        if own_db:
            db.close()


def run_find_kernel(
    opts: FindKernelOptions,
    *,
    client: CdnClient | None = None,
    db: Database | None = None,
    retry_delay: float = 3.0,
) -> dict:
    target_version = opts.version.strip()
    target_kernel = opts.kernel.strip().lower()
    if not target_version:
        raise ValueError("version 不能为空")
    if not target_kernel:
        raise ValueError("kernel 不能为空")
    own_db = db is None
    if db is None:
        db = Database(opts.db_path)
    try:
        all_rows = db.packages(model=opts.model)
        matched = [
            p for p in all_rows if version_matches(p.version, target_version, opts.exact)
        ]
        summary_log.info(
            f"版本 {target_version}: 数据库匹配 {len(matched)} 个构建"
        )
        if not matched:
            return {"matched": 0, "found": 0}

        pending = [
            p
            for p in matched
            if p.kernel is None or (opts.retry_failed and p.kernel == "")
        ]
        if opts.limit and opts.limit > 0:
            pending = pending[: opts.limit]
        summary_log.info(f"需要补全内核: {len(pending)} 个；已有内核: {sum(1 for p in matched if p.kernel)} 个")
        if opts.dry_run:
            for p in pending:
                log.info(
                    f"[DRY] v{p.version_id} | {p.model} {p.version} | kernel={p.kernel!r}"
                )
            return {"matched": len(matched), "pending": len(pending), "found": 0}
        if pending:
            if client is None:
                client = make_client(opts.host, opts.proxy_urls)
            run_kernel_tasks(
                db,
                client,
                pending,
                threads=opts.threads,
                stats=False,
                retry_delay=retry_delay,
            )

        rows = [
            p
            for p in db.packages(model=opts.model, kernel_mode="nonempty")
            if version_matches(p.version, target_version, opts.exact)
            and target_kernel in (p.kernel or "").lower()
        ]
        summary_log.info(f"匹配内核 {opts.kernel} 的构建: {len(rows)} 个")
        url_client = client or make_client(opts.host, opts.proxy_urls)
        for p in rows:
            log.info(f"v{p.version_id} | {p.model} {p.version}")
            log.info(f"  kernel: {p.kernel}")
            log.info(f"  url: {url_client.package_url(p.version_id, p.spath)}")
        return {"matched": len(matched), "found": len(rows)}
    finally:
        if own_db:
            db.close()
