"""导出 boot / init_boot 镜像。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from loguru import logger

from ..cdn import CdnClient
from ..config import DEFAULT_HOST
from ..models import Package
from ..payload import extract_part
from ..proxy.pool import ProxyPool
from ..storage.db import Database
from ..utils import atomic_write_bytes, ensure_dir

log = logger.bind(kind="item")
summary_log = logger.bind(kind="summary")


@dataclass
class ExportBootOptions:
    db_path: str = "honor_img_index.db"
    ids: list[int] = field(default_factory=list)
    out_dir: str = "export/boot"
    threads: int = 4
    force: bool = False
    host: str = DEFAULT_HOST
    proxy_urls: list[str] = field(default_factory=list)
    part: str = "boot"


def run_export_boot(
    opts: ExportBootOptions,
    *,
    client: CdnClient | None = None,
    db: Database | None = None,
) -> dict:
    if not opts.ids:
        raise ValueError("至少需要一个 VERSION_ID")
    if opts.threads < 1:
        raise ValueError("threads 必须大于等于 1")
    own_db = db is None
    if db is None:
        db = Database(opts.db_path)
    try:
        out_dir = ensure_dir(opts.out_dir)
        packages: list[Package] = []
        missing: list[int] = []
        for vid in opts.ids:
            pkg = db.get_package(vid)
            if pkg is None:
                missing.append(vid)
            else:
                packages.append(pkg)
        if missing:
            summary_log.warning(f"数据库中没有这些 version_id: {missing}")
        if not packages:
            summary_log.info("没有可导出的包")
            return {"ok": 0, "failed": 0, "skipped": 0}
        if client is None:
            pool = ProxyPool(opts.proxy_urls) if opts.proxy_urls else None
            client = CdnClient(host=opts.host, proxy_pool=pool)

        def worker(pkg: Package) -> tuple[int, str, str | None]:
            vid = pkg.version_id
            output = out_dir / f"{opts.part}_v{vid}.img"
            if output.exists() and not opts.force:
                return vid, "skip", None
            url = client.package_url(vid, pkg.spath)

            def fetch_range(byte_range: str) -> bytes:
                return client.get_range(
                    url, byte_range, label=f"v{vid} {opts.part}"
                )

            def progress(info: dict) -> None:
                log.debug(
                    f"v{vid} 拉取 {opts.part} 元数据 {info['meta_size'] / 1024:.1f} KB，"
                    f"下载分区数据 {info['total_dl'] / 1048576:.2f} MB"
                )

            try:
                image = extract_part(
                    fetch_range,
                    pkg.payload_offset,
                    pkg.metadata_size,
                    opts.part,
                    progress=progress,
                )
                atomic_write_bytes(output, image)
                return vid, "ok", str(output)
            except Exception as exc:
                return vid, "fail", str(exc)

        ok = failed = skipped = 0
        executor = ThreadPoolExecutor(max_workers=opts.threads)
        futures = [executor.submit(worker, pkg) for pkg in packages]
        try:
            for fut in as_completed(futures):
                vid, status, detail = fut.result()
                if status == "ok":
                    ok += 1
                    log.info(f"[{opts.part}] v{vid} -> {detail}")
                elif status == "skip":
                    skipped += 1
                    log.info(f"[{opts.part}] v{vid} 已存在，跳过（--force 可覆盖）")
                else:
                    failed += 1
                    log.warning(f"[{opts.part}] v{vid} 导出失败: {detail}")
        except KeyboardInterrupt:
            summary_log.info("收到中断，停止提交新任务，等待已运行任务收尾...")
            for fut in futures:
                fut.cancel()
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        summary_log.info(
            f"boot 导出结束：成功 {ok}，跳过 {skipped}，失败 {failed}"
        )
        return {"ok": ok, "failed": failed, "skipped": skipped}
    finally:
        if own_db:
            db.close()
