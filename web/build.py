#!/usr/bin/env python3
"""组装可发布的 site/ 目录。

数据文件按上游 honor-img export 的原样发布：
- packages.json：4 字段 version_id/kernel/version/url（kernel 内联，可为 null）
- kernel.json：6 字段，只含非空内核
前端只读 packages.json；kernel.json 作为可选下载入口一并发布。
"""

import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "packages.json")
KERNEL = os.path.join(ROOT, "kernel.json")
WEB = os.path.join(ROOT, "web")
SITE = os.path.join(ROOT, "site")


def main():
    if os.path.isdir(SITE):
        shutil.rmtree(SITE)
    os.makedirs(SITE)

    shutil.copy(SRC, os.path.join(SITE, "packages.json"))
    shutil.copy(os.path.join(WEB, "index.html"), os.path.join(SITE, "index.html"))

    for extra in ("announcement.json", "favicon.ico"):
        fp = os.path.join(WEB, extra)
        if os.path.exists(fp):
            shutil.copy(fp, os.path.join(SITE, extra))

    resolved = 0
    if os.path.exists(KERNEL):
        shutil.copy(KERNEL, os.path.join(SITE, "kernel.json"))
        with open(KERNEL, encoding="utf-8") as f:
            resolved = sum(1 for e in json.load(f) if isinstance(e, dict) and e.get("kernel"))

    with open(SRC, encoding="utf-8") as f:
        pkgs = json.load(f)
    # kernel 已内联在 packages.json，直接统计非空内核
    inline_k = sum(1 for p in pkgs if p.get("kernel"))
    print("site: %s 条 · 内核 %s（内联）· kernel.json %s · %s"
          % (len(pkgs), inline_k, resolved, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))


if __name__ == "__main__":
    main()
