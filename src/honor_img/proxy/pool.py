"""HTTP 代理池、每节点限速与错误冷却。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


class ProxyError(ValueError):
    """代理地址格式错误。"""


@dataclass(frozen=True)
class ProxyEndpoint:
    url: str
    name: str = ""


def _normalize_proxy(value: str) -> str:
    value = value.strip()
    if not value:
        raise ProxyError("代理地址不能为空")
    if "://" not in value:
        value = "http://" + value
    if not value.startswith(("http://", "https://")):
        raise ProxyError(f"仅支持 HTTP/HTTPS 代理: {value}")
    return value


class ProxyPool:
    """轮询代理；失败节点短暂冷却。"""

    def __init__(self, proxies: list[str] | list[ProxyEndpoint], cooldown: float = 30.0):
        self.cooldown = max(0.0, float(cooldown))
        self._proxies: list[str] = []
        seen: set[str] = set()
        for item in proxies:
            raw = item.url if isinstance(item, ProxyEndpoint) else item
            url = _normalize_proxy(raw)
            if url in seen:
                continue
            seen.add(url)
            self._proxies.append(url)
        self._lock = threading.Lock()
        self._index = 0
        self._cooldown_until: dict[str, float] = {}

    def __len__(self) -> int:
        return len(self._proxies)

    def all(self) -> list[str]:
        return list(self._proxies)

    def next(self) -> str | None:
        if not self._proxies:
            return None
        now = time.monotonic()
        with self._lock:
            n = len(self._proxies)
            fallback = None
            fallback_until = None
            for offset in range(n):
                idx = (self._index + offset) % n
                proxy = self._proxies[idx]
                until = self._cooldown_until.get(proxy, 0.0)
                if until <= now:
                    self._index = idx + 1
                    return proxy
                if fallback_until is None or until < fallback_until:
                    fallback = proxy
                    fallback_until = until
            # 全部冷却中时仍返回最早恢复的节点，避免悄悄退化成直连。
            self._index += 1
            return fallback

    def mark_failure(self, proxy: str, seconds: float | None = None) -> None:
        if self.cooldown <= 0:
            return
        seconds = self.cooldown if seconds is None else seconds
        with self._lock:
            self._cooldown_until[proxy] = time.monotonic() + max(0.0, seconds)

    def mark_success(self, proxy: str) -> None:
        with self._lock:
            self._cooldown_until.pop(proxy, None)


class RateLimiter:
    """按代理分别维护请求时间线；直连使用 None 时间线。"""

    def __init__(self, rate: float):
        if rate <= 0:
            raise ValueError("rate 必须大于 0")
        self.interval = 1.0 / float(rate)
        self._lock = threading.Lock()
        self._next: dict[str | None, float] = {}

    def wait(self, proxy: str | None = None) -> None:
        now = time.monotonic()
        with self._lock:
            slot = max(now, self._next.get(proxy, 0.0))
            self._next[proxy] = slot + self.interval
        delay = slot - now
        if delay > 0:
            time.sleep(delay)


def load_proxy_file(path: str) -> list[str]:
    """每行一个代理：地址、名称<TAB>地址或名称 地址 均可。"""

    proxies: list[str] = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.replace("\t", " ").split()
            url = parts[-1]
            proxies.append(_normalize_proxy(url))
    return proxies
