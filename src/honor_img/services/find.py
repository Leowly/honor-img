"""find max：探测 CDN 上当前最大的有效 versionId。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from loguru import logger

from ..cdn import CdnClient
from ..config import DEFAULT_HOST
from ..storage.db import Database

summary_log = logger.bind(kind="summary")


@dataclass
class FindMaxOptions:
    db_path: str = "honor_img_index.db"
    start: int | None = None
    step: int = 10000
    window: int = 30
    threads: int = 5
    host: str = DEFAULT_HOST
    as_json: bool = False


def run_find_max(
    opts: FindMaxOptions,
    *,
    client: CdnClient | None = None,
) -> int:
    if opts.step < 1:
        raise ValueError("step 必须大于 0")
    if opts.window < 1:
        raise ValueError("window 必须大于 0")
    if opts.threads < 1:
        raise ValueError("threads 必须大于 0")
    low = opts.start
    if low is None:
        db = Database(opts.db_path)
        try:
            low = db.max_scanned_200()
        finally:
            db.close()
        if low is None:
            low = 960000
    if low <= 0:
        raise ValueError("start 必须是正整数")
    client = client or CdnClient(host=opts.host)
    window = opts.window

    def check_one(vid: int) -> int:
        try:
            resp = client.get_filelist(vid, use_proxy=False, attempts=3)
            if resp.status in (200, 404):
                return resp.status
        except Exception:
            pass
        return -1

    with ThreadPoolExecutor(max_workers=opts.threads) as pool:
        def has_any_200(start_id: int) -> int | None:
            ids = range(start_id, start_id + window)
            res = list(pool.map(check_one, ids))
            hits = [start_id + idx for idx, st in enumerate(res) if st == 200]
            summary_log.info(
                f"探测 [{start_id}..{start_id + window - 1}] -> 命中 {len(hits)} 个"
                + (f" (最大 v{hits[-1]})" if hits else "")
            )
            return max(hits) if hits else None

        step = opts.step
        cur = low + step
        while True:
            hit = has_any_200(cur)
            if hit:
                low = hit
                step *= 2
                cur += step
            else:
                high = cur
                break

        summary_log.info(f"锁定区间 [{low} .. {high}]，开始二分查找...")
        while high - low > window:
            mid = (low + high) // 2
            hit = has_any_200(mid)
            if hit:
                low = hit
            else:
                high = mid

        final_hit = has_any_200(low + 1)
        max_id = final_hit or low
    summary_log.info(f"当前探测到的最大 versionId 约为: {max_id}")
    if opts.as_json:
        print(json.dumps({"max_version_id": max_id}))
    return max_id
