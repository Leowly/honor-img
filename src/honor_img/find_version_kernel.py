import argparse
import json
import os
import threading
import time

try:
    from .kernel_index import extract_kernel_str
except ImportError:
    from kernel_index import extract_kernel_str


OUT_LOCK = threading.Lock()


def version_matches(value, target, exact):
    value = (value or "").strip()
    if exact:
        return value == target
    if value == target:
        return True
    # 默认把 8.0.0.204(log)、(SP1) 等同一版本的变体也算进来
    return any(value.startswith(target + sep) for sep in ("(", "[", " "))


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_atomic(path, by_id):
    rows = sorted(by_id.values(), key=lambda r: int(r.get("versionID", 0)), reverse=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description="按系统版本批量补全内核索引，并按内核构建号筛选下载链接")
    ap.add_argument("version", help="系统版本，如 8.0.0.204")
    ap.add_argument("kernel", help="内核构建号或其中一段，如 ge59d9bc7b81b")
    ap.add_argument("--packages", default="packages.json", help="输入的 packages.json 路径")
    ap.add_argument("--out", default="versionID-kernel.json", help="输出的 versionID-kernel.json 路径")
    ap.add_argument("--rate", type=float, default=4.0, help="每秒启动多少个包解析任务（默认 4.0）")
    ap.add_argument("--max-active", type=int, default=32, help="最大同时解析任务数（默认 32，0 表示不限制）")
    ap.add_argument("--exact", action="store_true", help="只匹配完全相同的 version，不包含 (log)/(SPx) 等变体")
    args = ap.parse_args()

    target_version = args.version.strip()
    target_kernel = args.kernel.strip().lower()
    if not target_kernel:
        ap.error("kernel 不能为空")

    packages = load_json(args.packages, [])
    by_id = {}
    for row in load_json(args.out, []):
        if "versionID" in row:
            by_id[int(row["versionID"])] = row

    pkg_by_id = {int(p["version_id"]): p for p in packages if "version_id" in p}
    matched_pkgs = [p for p in packages if version_matches(p.get("version"), target_version, args.exact)]
    # 也把索引里已有、但 packages.json 暂时没有的同一版本记录纳入搜索
    matched_ids = {int(p["version_id"]) for p in matched_pkgs}
    for vid, row in by_id.items():
        if version_matches(row.get("version"), target_version, args.exact):
            matched_ids.add(vid)

    print(f"版本 {target_version}: packages.json 匹配 {len(matched_pkgs)} 个构建，索引中合计 {len(matched_ids)} 个构建", flush=True)
    if not matched_ids:
        print("没有找到匹配的构建", flush=True)
        return

    pending = []
    for vid in sorted(matched_ids):
        p = pkg_by_id.get(vid)
        cur = by_id.get(vid, {})
        if not cur.get("kernel") and p and p.get("payload_offset") and p.get("metadata_size"):
            pending.append(p)
        elif not cur.get("kernel") and (not p or not p.get("payload_offset") or not p.get("metadata_size")):
            print(f"[SKIP] v{vid}: 缺少 payload_offset/metadata_size 或 packages.json 记录", flush=True)

    total_pending = len(pending)
    have_kernel = sum(1 for vid in matched_ids if by_id.get(vid, {}).get("kernel"))
    print(f"需要补全内核: {total_pending} 个；已有内核: {have_kernel} 个", flush=True)
    if total_pending:
        print(
            f"开始补全: 共 {total_pending} 个，rate={args.rate}/s，最大并发={args.max_active or '不限'}；"
            "每个包要下载并解压 boot，首条结果可能要等一会儿",
            flush=True,
        )

    interval = 1.0 / max(args.rate, 0.1)
    max_active = max(1, args.max_active) if args.max_active else 10**9
    active = []
    done = 0
    failed = 0

    def worker(p):
        nonlocal done, failed
        vid = int(p["version_id"])
        try:
            kernel = extract_kernel_str(p["url"], p["payload_offset"], p["metadata_size"])
            if not kernel:
                raise RuntimeError("未提取到内核版本")
            item = {
                "versionID": vid,
                "kernel": kernel,
                "model": p.get("model") or "",
                "version": p.get("version") or "",
            }
            with OUT_LOCK:
                by_id[vid] = item
                save_atomic(args.out, by_id)
                done += 1
                print(f"[{done}/{total_pending}] v{vid} | {item['model']} {item['version']} -> {kernel}", flush=True)
        except Exception as e:
            with OUT_LOCK:
                failed += 1
                print(f"[FAIL] v{vid} | {p.get('model', '')} {p.get('version', '')}: {e}", flush=True)

    try:
        while pending or active:
            while pending and len(active) < max_active:
                p = pending.pop(0)
                t = threading.Thread(target=worker, args=(p,), daemon=True)
                t.start()
                active.append(t)
                time.sleep(interval)
            if active:
                for t in list(active):
                    t.join(timeout=0.2)
                    if not t.is_alive():
                        active.remove(t)
                        break
    except KeyboardInterrupt:
        print("\n收到中断，停止启动新任务，等待已运行任务收尾...", flush=True)
    finally:
        for t in active:
            t.join()
        with OUT_LOCK:
            save_atomic(args.out, by_id)

    print(f"\n补全结束: 成功 {done}，失败 {failed}", flush=True)
    found = []
    for vid in sorted(matched_ids):
        row = by_id.get(vid)
        if not row or not row.get("kernel"):
            continue
        if target_kernel in row["kernel"].lower():
            found.append(row)

    print(f"匹配内核 {args.kernel} 的构建: {len(found)} 个", flush=True)
    if not found:
        print("未找到匹配构建", flush=True)
        return
    for row in found:
        vid = int(row["versionID"])
        p = pkg_by_id.get(vid, {})
        print(f"v{vid} | {row.get('model', '')} {row.get('version', '')}", flush=True)
        print(f"  kernel: {row['kernel']}", flush=True)
        print(f"  url: {p.get('url', '(packages.json 中无链接)')}", flush=True)


if __name__ == "__main__":
    main()
