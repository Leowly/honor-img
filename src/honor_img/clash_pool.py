#!/usr/bin/env python3
"""Turn a Clash/Mihomo subscription into one local mixed listener per node.

The crawler never talks to the subscription directly.  This helper writes a
temporary Mihomo config whose listeners are pinned to individual nodes, starts
Mihomo locally, and emits a proxy file understood by crawler.py.

Only the Python standard library is used.  The subscription file must be
downloaded beforehand so the token does not end up in shell history or logs.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

GITHUB_API = "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"
NAME_RE = re.compile(r"""name\s*:\s*(?:"((?:\\.|[^"])*)"|'((?:''|[^'])*)'|([^,}]*))""")
TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):")
SCALAR_KEYS = {
    "mixed-port",
    "port",
    "socks-port",
    "redir-port",
    "tproxy-port",
}


def unquote_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def parse_proxy_names(text: str) -> list[str]:
    """Extract proxy names from the top-level proxies list.

    Both flow style (- { name: ... }) and block style (- name: ...) are
    supported.  Names are preserved in subscription order.
    """

    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^proxies:\s*(?:#.*)?$", line):
            start = i + 1
            break
    if start is None:
        raise ValueError("订阅中没有找到顶层 proxies: 段")

    block = []
    for line in lines[start:]:
        if line.strip() and not line[0].isspace() and not line.startswith("#"):
            break
        block.append(line)

    names: list[str] = []
    pending_item = False
    for line in block:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "-":
            pending_item = True
            continue
        if not stripped.startswith("-") and not pending_item:
            continue
        match = NAME_RE.search(stripped)
        if match:
            raw = next((g for g in match.groups() if g is not None), "")
            if match.group(1) is not None:
                name = unquote_scalar('"' + raw + '"')
            elif match.group(2) is not None:
                name = raw.replace("''", "'")
            else:
                name = raw.strip()
            if name and name not in names:
                names.append(name)
            pending_item = False
    if not names:
        raise ValueError("proxies 段中没有解析到任何节点名")
    return names


def strip_top_block(lines: list[str], key: str) -> list[str]:
    """Remove an existing top-level block (used for listeners)."""

    out = []
    skipping = False
    for line in lines:
        if re.match(rf"^{re.escape(key)}:", line):
            skipping = True
            continue
        if skipping:
            if line.strip() and not line[0].isspace():
                skipping = False
            else:
                continue
        out.append(line)
    return out


def build_config(text: str, names: list[str], start_port: int) -> tuple[str, list[tuple[str, str]]]:
    lines = strip_top_block(text.splitlines(), "listeners")

    out = []
    for line in lines:
        match = TOP_KEY_RE.match(line)
        if match:
            key = match.group(1)
            if key == "allow-lan":
                out.append("allow-lan: false")
                continue
            if key == "bind-address":
                out.append("bind-address: '127.0.0.1'")
                continue
            if key in SCALAR_KEYS:
                # Keep the subscription's proxy groups, but do not open the
                # original shared port.  Our per-node listeners are enough.
                out.append("# disabled by clash_pool.py: " + line)
                continue
        out.append(line)

    listeners = ["", "listeners:"]
    proxies: list[tuple[str, str]] = []
    for index, name in enumerate(names):
        port = start_port + index
        label = f"honor-pool-{index:02d}"
        listeners.extend(
            [
                f"  - name: {label}",
                "    type: mixed",
                "    listen: 127.0.0.1",
                f"    port: {port}",
                "    proxy: " + json.dumps(name, ensure_ascii=False),
                "    udp: false",
            ]
        )
        proxies.append((name, f"http://127.0.0.1:{port}"))

    return "\n".join(out + listeners) + "\n", proxies


def download_mihomo(dest: Path) -> Path:
    print("正在查询 mihomo 最新版本 ...")
    req = urllib.request.Request(GITHUB_API, headers={"User-Agent": "honor-img-clash-pool/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        release = json.load(resp)
    asset = None
    for item in release.get("assets", []):
        name = item.get("name", "")
        if "linux-amd64-compatible" in name and name.endswith(".gz"):
            asset = item
            break
    if asset is None:
        raise RuntimeError("没有找到 linux-amd64-compatible 的 mihomo 压缩包")

    print(f"下载 {asset['name']} ({asset['size'] / 1e6:.1f} MB) ...")
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "honor-img-clash-pool/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(gzip.decompress(raw))
    dest.chmod(0o755)
    return dest


def resolve_mihomo(explicit: str | None, out_dir: Path, allow_download: bool) -> Path | None:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise SystemExit(f"指定的 mihomo 不存在: {path}")
        return path
    found = shutil.which("mihomo")
    if found:
        return Path(found)
    local = out_dir / "mihomo"
    if local.is_file():
        return local
    if allow_download:
        return download_mihomo(local)
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="把 Clash 订阅转成每节点一个本地端口的 Mihomo 配置")
    ap.add_argument("--sub", required=True, help="已下载的 Clash/Mihomo 订阅 YAML 文件")
    ap.add_argument("--out-dir", default=".clash-pool", help="生成配置与代理列表的目录（默认 .clash-pool）")
    ap.add_argument("--mihomo", help="mihomo 可执行文件路径（默认找 PATH 或 <out-dir>/mihomo）")
    ap.add_argument("--download", action="store_true", help="本地没有 mihomo 时自动下载 linux-amd64-compatible 版本")
    ap.add_argument("--start-port", type=int, default=20100, help="第一个本地监听端口（默认 20100）")
    ap.add_argument("--max-nodes", type=int, default=0, help="最多使用前多少个节点（默认 0 表示全部）")
    ap.add_argument("--no-run", action="store_true", help="只生成配置文件，不启动 mihomo")
    ap.add_argument("--no-test", action="store_true", help="启动前不执行 mihomo -t 配置检查")
    args = ap.parse_args()

    sub_path = Path(args.sub).expanduser()
    if not sub_path.is_file():
        raise SystemExit(f"订阅文件不存在: {sub_path}")
    text = sub_path.read_text(encoding="utf-8")
    names = parse_proxy_names(text)
    if args.max_nodes > 0:
        names = names[: args.max_nodes]
    if not names:
        raise SystemExit("没有可用节点")

    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    config, proxies = build_config(text, names, args.start_port)
    config_path = out_dir / "config.yaml"
    proxy_path = out_dir / "proxies.txt"
    config_path.write_text(config, encoding="utf-8")
    proxy_path.write_text("\n".join(f"{name}\t{url}" for name, url in proxies) + "\n", encoding="utf-8")
    os.chmod(config_path, 0o600)
    os.chmod(proxy_path, 0o600)

    print(f"已生成 {len(proxies)} 个节点监听: {config_path}")
    print(f"代理列表: {proxy_path}")
    print(f"crawler 用法: uv run src/honor_img/crawler.py --proxy-file {proxy_path}")

    mihomo = resolve_mihomo(args.mihomo, out_dir, args.download)
    if args.no_run:
        if mihomo is not None:
            print(f"mihomo: {mihomo}")
        return 0
    if mihomo is None:
        raise SystemExit("未找到 mihomo，请先安装，或使用 --download / --mihomo 指定路径")

    cmd = [str(mihomo), "-d", str(out_dir), "-f", str(config_path)]
    if not args.no_test:
        print("检查配置 ...")
        test = subprocess.run([str(mihomo), "-d", str(out_dir), "-t", "-f", str(config_path)], text=True)
        if test.returncode != 0:
            raise SystemExit("mihomo 配置检查失败，未启动")
    print("启动 mihomo，按 Ctrl-C 停止 ...")
    proc = subprocess.Popen(cmd)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 130


if __name__ == "__main__":
    sys.exit(main())
