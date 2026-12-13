import http.client
import time
from concurrent.futures import ThreadPoolExecutor

HOST = "update-mobile.hihonorcdn.com"
UA = "curl/8.0.0"
WINDOW = 30  # 每个探测点检查连续 30 个 ID，避开小段空号

def check_one(vid):
    for i in range(3):
        try:
            c = http.client.HTTPConnection(HOST, timeout=6)
            c.request("GET", f"/TDS/data/bl/files/v{vid}/f1/full/filelist.xml", headers={"User-Agent": UA})
            st = c.getresponse().status
            c.close()
            if st in (200, 404):
                return st
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return -1

def has_any_200(pool, start_id):
    res = list(pool.map(check_one, range(start_id, start_id + WINDOW)))
    hits = [start_id + idx for idx, st in enumerate(res) if st == 200]
    print(f"探测 [{start_id}..{start_id + WINDOW - 1}] -> 命中 {len(hits)} 个" + (f" (最大 v{hits[-1]})" if hits else ""))
    return max(hits) if hits else None

def main():
    low = 967284
    step = 10000
    with ThreadPoolExecutor(max_workers=5) as pool:
        # 1. 倍增往上找上界
        cur = low + step
        while True:
            hit = has_any_200(pool, cur)
            if hit:
                low = hit
                step *= 2
                cur += step
            else:
                high = cur
                break

        print(f"\n锁定区间 [{low} .. {high}]，开始二分查找...\n")
        # 2. 二分逼近最大有效 versionId
        while high - low > WINDOW:
            mid = (low + high) // 2
            hit = has_any_200(pool, mid)
            if hit:
                low = hit
            else:
                high = mid

        # 3. 精细扫完最后几十个号
        final_hit = has_any_200(pool, low + 1)
        max_id = final_hit or low
        print(f"\n当前探测到的最大 versionId 约为: {max_id}")

if __name__ == "__main__":
    main()
