"""代理节点预检。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from loguru import logger

from ..cdn import CdnClient, is_full_base_filelist, is_valid_404
from ..utils import atomic_write_json, atomic_write_text
from .pool import ProxyPool, load_proxy_file

log = logger.bind(kind="summary")


def check_proxy_pool(
    client: CdnClient,
    existing_ids: list[int],
    missing_ids: list[int],
    *,
    threads: int = 10,
    timeout: int = 10,
) -> list[str]:
    """只有全部“存在 ID 均为 200+完整 full/base”且“不存在 ID 均为可信 404”的节点才可用。"""

    pool = client.proxy_pool
    if pool is None or len(pool) == 0:
        return []
    endpoints = pool.all()

    def probe(proxy: str) -> bool:
        try:
            for vid in existing_ids:
                resp = client.get_filelist(
                    vid, proxy=proxy, use_proxy=True, attempts=1
                )
                text = resp.body.decode("utf-8", errors="ignore")
                if resp.status != 200 or not is_full_base_filelist(text):
                    return False
            for vid in missing_ids:
                resp = client.get_filelist(
                    vid, proxy=proxy, use_proxy=True, attempts=1
                )
                text = resp.body.decode("utf-8", errors="ignore")
                if resp.status != 404 or not is_valid_404(text):
                    return False
            return True
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=max(1, min(threads, len(endpoints)))) as ex:
        results = list(ex.map(probe, endpoints))
    good = [proxy for proxy, ok in zip(endpoints, results) if ok]
    log.info(
        f"代理池预检：{len(pool)} 个节点，要求存在ID {existing_ids} 均200、"
        f"不存在ID {missing_ids} 均可信404，可用 {len(good)} 个，"
        f"剔除 {len(pool) - len(good)} 个"
    )
    return good


def check_proxy_file(
    proxy_file: str,
    *,
    existing_ids: list[int],
    missing_ids: list[int],
    host: str,
    output: str | None = None,
    threads: int = 20,
    timeout: int = 10,
    as_json: bool = False,
) -> list[str]:
    proxies = load_proxy_file(proxy_file)
    pool = ProxyPool(proxies)
    client = CdnClient(host=host, proxy_pool=pool)
    # 预检每个节点只请求一次，单独设置单次超时通过客户端默认值即可。
    good = check_proxy_pool(
        client,
        existing_ids,
        missing_ids,
        threads=threads,
        timeout=timeout,
    )
    if output:
        if as_json:
            atomic_write_json(output, {"proxies": good})
        else:
            atomic_write_text(output, "\n".join(good) + ("\n" if good else ""))
    return good
