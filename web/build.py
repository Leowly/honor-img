#!/usr/bin/env python3
"""把 honor-img 的 packages.json + versionID-kernel.json 转成 Web UI 用的 schema 2，
并组装出可发布的 site/ 目录（index.html + packages.json + 附件）。"""

import json
import os
import re
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "packages.json")
KERNEL = os.path.join(ROOT, "versionID-kernel.json")
WEB = os.path.join(ROOT, "web")
SITE = os.path.join(ROOT, "site")

HOST_RE = re.compile(r"^https?://[^/]+")
BUILT_RE = re.compile(r"#1\s+(?:SMP\s+)?(?:PREEMPT(?:_RT)?\s+)?(.+)$")


def parse_banner(banner):
    """Linux version X (builder) (...) #1 SMP PREEMPT <date> → (X, 'X builder #1 date')"""
    if not banner:
        return "", ""
    body = banner.replace("Linux version ", "", 1).strip()
    ver = body.split(" ", 1)[0]
    m = re.search(r"\(([^()]*)\)", body)
    builder = m.group(1) if m else ""
    d = BUILT_RE.search(body)
    date = d.group(1).strip() if d else ""
    short = " ".join(x for x in (ver, builder, "#1", date) if x)
    return ver, short


def parse_model(model):
    """LGN-LGRP10-OVS → ('LGN', 'LGRP10', 'OVS')"""
    parts = (model or "").split("-")
    if len(parts) >= 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return parts[0], parts[1], ""
    return (parts[0] if parts else ""), "", ""


def main():
    with open(SRC, encoding="utf-8") as f:
        raw = json.load(f)
    kern = {}
    if os.path.exists(KERNEL):
        with open(KERNEL, encoding="utf-8") as f:
            for e in json.load(f):
                if isinstance(e, dict) and e.get("versionID"):
                    kern[int(e["versionID"])] = e.get("kernel", "")

    packages = []
    models = set()
    for p in raw:
        vid = int(p.get("version_id") or p.get("versionID") or 0)
        model = p.get("model") or ""
        if not model.strip():
            continue  # 机型解析失败的记录对前端无意义，等爬虫重扫补全
        dev, branch, region = parse_model(model)
        version = p.get("version") or ""
        if dev:
            models.add(dev)
        kver, kbuilt = parse_banner(kern.get(vid, ""))
        url = p.get("url") or ""
        spath = HOST_RE.sub("", url)
        packages.append({
            "vid": vid,
            "model": dev or model,
            "branch": branch,
            "region": region,
            "version": version,
            "internal": p.get("base_version") or (model + " " + version).strip(),
            "solution": "base",
            "spath": spath,
            "size": int(p.get("size") or 0),
            "sha256": p.get("sha256") or "",
            "patch": p.get("patch") or "",
            "url": url,
            "kernel": kver,
            "kernel_built": kbuilt,
            "base_version": p.get("base_version") or "",
            "payload_offset": p.get("payload_offset"),
            "metadata_size": p.get("metadata_size"),
        })

    packages.sort(key=lambda x: x["vid"], reverse=True)
    out = {
        "schema": 2,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(packages),
        "models": len(models),
        "head_id": max((x["vid"] for x in packages), default=0),
        "kernel_resolved": sum(1 for x in packages if x["kernel"]),
        "packages": packages,
    }

    if os.path.isdir(SITE):
        shutil.rmtree(SITE)
    os.makedirs(SITE)
    with open(os.path.join(SITE, "packages.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    shutil.copy(os.path.join(WEB, "index.html"), os.path.join(SITE, "index.html"))
    for extra in ("announcement.json", "favicon.ico"):
        fp = os.path.join(WEB, extra)
        if os.path.exists(fp):
            shutil.copy(fp, os.path.join(SITE, extra))
    # 不再把 versionID-kernel.json 放进站点：内核信息已合入 packages.json 的
    # kernel/kernel_built 字段，前端从不 fetch 这个文件。之前每次发布白占约 4.5MB，
    # 让 Pages 构建从 20 秒涨到 7 分钟，这里去掉。

    print("site: %s 条 · %s 机型 · 内核 %s · head #%s"
          % (out["count"], out["models"], out["kernel_resolved"], out["head_id"]))


if __name__ == "__main__":
    main()