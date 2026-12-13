#!/usr/bin/env python3
"""组装可发布的 site/ 目录。

数据文件一律按原版发布：packages.json 保持爬虫输出的原始结构（纯数组，
字段 version_id/model/version/url/... 不做任何改写），内核单独放
versionID-kernel.json，由前端在浏览器里按 versionID 关联。
"""

import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "packages.json")
KERNEL = os.path.join(ROOT, "versionID-kernel.json")
WEB = os.path.join(ROOT, "web")
SITE = os.path.join(ROOT, "site")


def main():
    if os.path.isdir(SITE):
        shutil.rmtree(SITE)
    os.makedirs(SITE)

    # 原版 packages.json 直接发布，不在构建阶段转换字段、不合并内核
    shutil.copy(SRC, os.path.join(SITE, "packages.json"))
    shutil.copy(os.path.join(WEB, "index.html"), os.path.join(SITE, "index.html"))

    for extra in ("announcement.json", "favicon.ico"):
        fp = os.path.join(WEB, extra)
        if os.path.exists(fp):
            shutil.copy(fp, os.path.join(SITE, extra))

    resolved = 0
    if os.path.exists(KERNEL):
        shutil.copy(KERNEL, os.path.join(SITE, "versionID-kernel.json"))
        with open(KERNEL, encoding="utf-8") as f:
            resolved = sum(1 for e in json.load(f) if isinstance(e, dict) and e.get("kernel"))

    with open(SRC, encoding="utf-8") as f:
        pkgs = json.load(f)
    models = {str(p.get("model") or "").split("-")[0] for p in pkgs if p.get("model")}
    print("site: %s 条 · %s 机型 · 内核 %s · %s"
          % (len(pkgs), len(models), resolved, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))


if __name__ == "__main__":
    main()
