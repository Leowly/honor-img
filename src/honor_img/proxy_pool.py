"""Optional HTTP proxy pool helpers.

The crawler is completely direct by default.  When a proxy file is supplied,
each request is assigned to one of the local HTTP/mixed listeners created by
clash_pool.py.  Only the Python standard library is used here.
"""

from __future__ import annotations

import threading


class ProxyPool:
    """Round-robin pool of HTTP proxy URLs."""

    def __init__(self, proxies: list[str]):
        # Keep insertion order and drop accidental duplicates.
        seen: set[str] = set()
        self._proxies = []
        for item in proxies:
            item = item.strip()
            if not item or item in seen:
                continue
            if not (item.startswith("http://") or item.startswith("https://")):
                raise ValueError(f"不支持的代理地址（仅支持 HTTP/HTTPS 代理）: {item}")
            seen.add(item)
            self._proxies.append(item)
        self._lock = threading.Lock()
        self._index = 0

    def __len__(self) -> int:
        return len(self._proxies)

    def next(self) -> str | None:
        if not self._proxies:
            return None
        with self._lock:
            proxy = self._proxies[self._index % len(self._proxies)]
            self._index += 1
            return proxy

    def all(self) -> list[str]:
        return list(self._proxies)


def load_proxy_file(path: str) -> list[str]:
    """Read one proxy per line.

    Accepted forms::

        127.0.0.1:20100
        http://127.0.0.1:20100
        hk-01<TAB>http://127.0.0.1:20100
        hk-01 http://127.0.0.1:20100
    """

    proxies: list[str] = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            # A leading label is optional; the URL is the last field.
            parts = line.replace("\t", " ").split()
            url = parts[-1]
            if "://" not in url:
                url = "http://" + url
            proxies.append(url)
    return proxies
