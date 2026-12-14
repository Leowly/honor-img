"""Clash/Mihomo 订阅转每节点本地监听，并以前台进程运行 Mihomo。"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import yaml
from loguru import logger

from ..utils import atomic_write_text, ensure_dir

log = logger.bind(kind="summary")

GITHUB_API = "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"
SCALAR_KEYS = {
    "mixed-port",
    "port",
    "socks-port",
    "redir-port",
    "tproxy-port",
}


class ProxySetupError(RuntimeError):
    pass


def fetch_subscription(source: str) -> str:
    """从本地文件、URL 或 stdin 读取订阅；日志中不打印 URL 的 path/query。"""

    if source == "-":
        return sys.stdin.read()
    if source.startswith(("http://", "https://")):
        req = urllib.request.Request(
            source, headers={"User-Agent": "honor-img-proxy/0.2"}
        )
        log.info("正在获取 Clash 订阅（URL 已隐藏）")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            raise ProxySetupError(f"订阅下载失败: {exc}") from exc
    path = Path(source).expanduser()
    if not path.is_file():
        raise ProxySetupError(f"订阅文件不存在: {path}")
    return path.read_text(encoding="utf-8")


def parse_proxy_names(text: str) -> list[str]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ProxySetupError(f"订阅 YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise ProxySetupError("订阅顶层不是 YAML mapping")
    proxies = data.get("proxies")
    if not isinstance(proxies, list):
        raise ProxySetupError("订阅中没有找到 proxies 列表")
    names: list[str] = []
    for item in proxies:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        if name and name not in names:
            names.append(name)
    if not names:
        raise ProxySetupError("proxies 列表中没有解析到任何节点名")
    return names


def build_config(
    text: str, names: list[str], start_port: int
) -> tuple[str, list[tuple[str, str]]]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ProxySetupError(f"订阅 YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise ProxySetupError("订阅顶层不是 YAML mapping")
    for key in SCALAR_KEYS:
        data.pop(key, None)
    data["allow-lan"] = False
    data["bind-address"] = "127.0.0.1"
    listeners = []
    proxies: list[tuple[str, str]] = []
    for index, name in enumerate(names):
        port = start_port + index
        label = f"honor-pool-{index:02d}"
        listeners.append(
            {
                "name": label,
                "type": "mixed",
                "listen": "127.0.0.1",
                "port": port,
                "proxy": name,
                "udp": False,
            }
        )
        proxies.append((name, f"http://127.0.0.1:{port}"))
    data["listeners"] = listeners
    config = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    return config, proxies


def download_mihomo(dest: Path) -> Path:
    log.info("正在查询 mihomo 最新版本 ...")
    req = urllib.request.Request(
        GITHUB_API, headers={"User-Agent": "honor-img-proxy/0.2"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        release = json.load(resp)
    asset = None
    for item in release.get("assets", []):
        name = item.get("name", "")
        if "linux-amd64-compatible" in name and name.endswith(".gz"):
            asset = item
            break
    if asset is None:
        raise ProxySetupError("没有找到 linux-amd64-compatible 的 mihomo 压缩包")
    log.info(f"下载 {asset['name']} ({asset['size'] / 1e6:.1f} MB) ...")
    req = urllib.request.Request(
        asset["browser_download_url"],
        headers={"User-Agent": "honor-img-proxy/0.2"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(gzip.decompress(raw))
    dest.chmod(0o755)
    return dest


def resolve_mihomo(
    explicit: str | None, out_dir: Path, allow_download: bool
) -> Path | None:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ProxySetupError(f"指定的 mihomo 不存在: {path}")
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


def test_mihomo_config(mihomo: Path, out_dir: Path, config_path: Path) -> None:
    log.info("检查 mihomo 配置 ...")
    result = subprocess.run(
        [str(mihomo), "-d", str(out_dir), "-t", "-f", str(config_path)]
    )
    if result.returncode != 0:
        raise ProxySetupError("mihomo 配置检查失败")


def build_pool(
    source: str,
    *,
    out_dir: str | Path = ".proxy",
    start_port: int = 20100,
    max_nodes: int = 0,
    mihomo: str | None = None,
    download: bool = False,
    test: bool = True,
    save_sub: str | Path | None = None,
) -> tuple[Path, Path, Path | None]:
    text = fetch_subscription(source)
    if save_sub:
        path = Path(save_sub)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, text)
        os.chmod(path, 0o600)
        log.info(f"已保存订阅: {path}")
    names = parse_proxy_names(text)
    if max_nodes > 0:
        names = names[:max_nodes]
    if not names:
        raise ProxySetupError("没有可用节点")
    if start_port < 1 or start_port > 65535:
        raise ProxySetupError("start-port 超出范围")
    if start_port + len(names) - 1 > 65535:
        raise ProxySetupError("节点端口超出 65535，请减小 --max-nodes 或调整 --start-port")
    out = ensure_dir(out_dir)
    try:
        os.chmod(out, 0o700)
    except OSError:
        pass
    config, proxies = build_config(text, names, start_port)
    config_path = out / "config.yaml"
    proxy_path = out / "proxies.txt"
    atomic_write_text(config_path, config)
    atomic_write_text(
        proxy_path, "\n".join(f"{name}\t{url}" for name, url in proxies) + "\n"
    )
    os.chmod(config_path, 0o600)
    os.chmod(proxy_path, 0o600)
    log.info(f"已生成 {len(proxies)} 个节点监听: {config_path}")
    log.info(f"代理列表: {proxy_path}")

    mihomo_path = resolve_mihomo(mihomo, out, download)
    if mihomo_path and test:
        test_mihomo_config(mihomo_path, out, config_path)
    return config_path, proxy_path, mihomo_path


def run_pool(
    *,
    directory: str | Path = ".proxy",
    config: str | Path | None = None,
    mihomo: str | None = None,
    test: bool = True,
) -> int:
    out_dir = Path(directory)
    config_path = Path(config) if config else out_dir / "config.yaml"
    if not config_path.is_file():
        raise ProxySetupError(f"配置文件不存在: {config_path}")
    mihomo_path = resolve_mihomo(mihomo, out_dir, False)
    if mihomo_path is None:
        raise ProxySetupError(
            "未找到 mihomo，请安装、使用 --mihomo 指定，或先运行 proxy build --download"
        )
    if test:
        test_mihomo_config(mihomo_path, out_dir, config_path)
    log.info("启动 mihomo，按 Ctrl-C 停止 ...")
    proc = subprocess.Popen(
        [str(mihomo_path), "-d", str(out_dir), "-f", str(config_path)]
    )
    try:
        return proc.wait()
    except KeyboardInterrupt:
        log.info("收到中断，正在停止 mihomo ...")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 130
