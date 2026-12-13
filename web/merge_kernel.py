"""合并多个分片的内核索引结果到单个 versionID-kernel.json。

用法：
    python3 web/merge_kernel.py --existing versionID-kernel.json --out versionID-kernel.json shard-0.json shard-1.json ...

规则：按 versionID 取并集；kernel 非空的记录优先，保留已有记录里的 model/version 补充信息。
"""
import argparse
import json
import os


def load(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--existing", default="versionID-kernel.json")
    ap.add_argument("--out", default="versionID-kernel.json")
    ap.add_argument("shards", nargs="*")
    args = ap.parse_args()

    merged = {}
    added = 0

    def put(row):
        nonlocal added
        vid = row.get("versionID")
        if vid is None:
            return
        cur = merged.get(vid)
        if cur is None:
            merged[vid] = row
            added += 1
            return
        # 空内核的记录可以被非空覆盖；反向不覆盖
        if not cur.get("kernel") and row.get("kernel"):
            merged[vid] = {**cur, **row}
        else:
            for k in ("model", "version"):
                if not cur.get(k) and row.get(k):
                    cur[k] = row[k]

    for row in load(args.existing):
        put(row)
    before = len(merged)
    for path in args.shards:
        for row in load(path):
            put(row)

    rows = sorted(merged.values(), key=lambda x: -int(x.get("versionID") or 0))
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    os.replace(tmp, args.out)

    resolved = sum(1 for r in rows if r.get("kernel"))
    print(f"合并完成：已有 {before} 条，分片新增 {len(merged) - before} 条，合计 {len(rows)} 条，其中内核非空 {resolved} 条")


if __name__ == "__main__":
    main()
