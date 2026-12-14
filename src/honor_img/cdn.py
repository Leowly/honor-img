"""CDN 访问层：curl 请求、重试、响应校验和 URL 拼接。"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from .config import (
    BROWSER_UA,
    CURL_UA,
    DEFAULT_HOST,
    HOST_ALT,
)

log = logger.bind(kind="item")


@dataclass
class CdnResponse:
    status: int
    body: bytes
    url: str


class CdnError(RuntimeError):
    """网络请求最终失败。"""


def is_html_body(body: bytes | str) -> bool:
    if isinstance(body, bytes):
        head = body[:512].lstrip().lower()
        return (
            head.startswith((b"<html", b"<!doctype html"))
            or b"403 forbidden" in head
            or b"<title>403" in head
        )
    head = body[:512].lstrip().lower()
    return (
        head.startswith(("<html", "<!doctype html"))
        or "403 forbidden" in head
        or "<title>403" in head
    )


def is_valid_filelist(xml: str) -> bool:
    if not xml or len(xml.strip()) < 20:
        return False
    low = xml.lower()
    if "<html" in low or "<!doctype html" in low:
        return False
    if "<root" not in low or "</root>" not in low:
        return False
    return "<file>" in low and "</file>" in low


def is_nosuchkey(text: str) -> bool:
    if not text or "<html" in text.lower():
        return False
    return bool(re.search(r"<Code>\s*NoSuchKey\s*</Code>", text, re.I))


def is_valid_404(text: str) -> bool:
    if is_nosuchkey(text):
        return True
    low = text.lower()
    if "403 forbidden" in low or "access denied" in low:
        return False
    return "404 not found" in low and "<html" in low


def xml_tag(xml: str, name: str) -> str:
    m = re.search(rf"<{name}>([^<]+)</{name}>", xml)
    return m.group(1) if m else ""


def is_full_base_filelist(xml: str) -> bool:
    if not is_valid_filelist(xml):
        return False
    required = (
        "packageType",
        "packageSolution",
        "spath",
        "size",
        "sha256",
        "payloadOffset",
        "metadataSize",
    )
    if any(f"<{tag}>" not in xml for tag in required):
        return False
    if xml_tag(xml, "packageType").strip() != "full":
        return False
    if xml_tag(xml, "packageSolution").strip() != "base":
        return False
    if not xml_tag(xml, "spath").strip():
        return False
    try:
        return int(xml_tag(xml, "size").strip() or 0) >= 1_000_000_000
    except ValueError:
        return False


class CdnClient:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        *,
        alt_host: str = HOST_ALT,
        proxy_pool=None,
        rate_limiter=None,
        curl_bin: str = "curl",
        xml_ua: str = CURL_UA,
        range_ua: str = BROWSER_UA,
        xml_timeout: int = 15,
        range_timeout: int = 120,
        connect_timeout: int = 10,
    ):
        self.host = host
        self.alt_host = alt_host if alt_host and alt_host != host else None
        self.proxy_pool = proxy_pool
        self.rate_limiter = rate_limiter
        self.curl_bin = curl_bin
        self.xml_ua = xml_ua
        self.range_ua = range_ua
        self.xml_timeout = xml_timeout
        self.range_timeout = range_timeout
        self.connect_timeout = connect_timeout

    def pick_proxy(self) -> str | None:
        if self.proxy_pool is None:
            return None
        return self.proxy_pool.next()

    def make_url(self, version_id: int, filename: str = "filelist.xml", host: str | None = None) -> str:
        host = host or self.host
        return f"https://{host}/TDS/data/bl/files/v{version_id}/f1/full/{filename}"

    def filelist_url(self, version_id: int, host: str | None = None) -> str:
        return self.make_url(version_id, "filelist.xml", host)

    def package_url(self, version_id: int, spath: str, host: str | None = None) -> str:
        return self.make_url(version_id, spath, host)

    def _alternate_url(self, url: str) -> str | None:
        if not self.alt_host:
            return None
        for a, b in ((self.host, self.alt_host), (self.alt_host, self.host)):
            if a and a in url:
                return url.replace(a, b, 1)
        return None

    def _curl(
        self,
        url: str,
        *,
        byte_range: str | None,
        ua: str,
        proxy: str | None,
        timeout: int,
    ) -> CdnResponse:
        cmd = [
            self.curl_bin,
            "-sS",
            "-L",
            "--max-time",
            str(timeout),
            "--connect-timeout",
            str(self.connect_timeout),
            "-A",
            ua,
            "-w",
            "\n%{http_code}",
        ]
        if proxy:
            cmd += ["-x", proxy]
        else:
            cmd += ["--noproxy", "*"]
        if byte_range:
            cmd += ["-r", byte_range]
        cmd.append(url)
        try:
            proc = subprocess.run(cmd, capture_output=True)
        except OSError as exc:
            raise CdnError(f"无法执行 curl: {exc}") from exc
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "ignore").strip()
            raise CdnError(f"curl 退出码 {proc.returncode}: {detail}")
        raw = proc.stdout
        if b"\n" not in raw:
            raise CdnError("curl 没有返回 HTTP 状态码")
        body, status_raw = raw.rsplit(b"\n", 1)
        try:
            status = int(status_raw.strip())
        except ValueError as exc:
            raise CdnError(f"无法解析 HTTP 状态码: {status_raw!r}") from exc
        return CdnResponse(status=status, body=body, url=url)

    def request(
        self,
        url: str,
        *,
        byte_range: str | None = None,
        ua: str | None = None,
        proxy: str | None = None,
        attempts: int = 1,
        ok_statuses: tuple[int, ...] = (200,),
        validate: Callable[[CdnResponse], bool] | None = None,
        alternate_after: int | None = None,
        timeout: int | None = None,
        label: str = "range",
    ) -> CdnResponse:
        """执行请求；失败时按次数重试。

        返回最后一次响应（即使状态或内容不合格）；如果一次响应都没有拿到则抛 CdnError。
        """

        ua = ua or self.range_ua
        timeout = timeout or self.range_timeout
        last_response: CdnResponse | None = None
        last_error: Exception | None = None

        for attempt in range(max(1, attempts)):
            current_proxy = proxy
            if current_proxy is None and self.proxy_pool is not None:
                current_proxy = self.pick_proxy()
            target = url
            if alternate_after is not None and attempt >= alternate_after:
                target = self._alternate_url(url) or url
            try:
                if self.rate_limiter is not None:
                    self.rate_limiter.wait(current_proxy)
                response = self._curl(
                    target,
                    byte_range=byte_range,
                    ua=ua,
                    proxy=current_proxy,
                    timeout=timeout,
                )
            except CdnError as exc:
                last_error = exc
                last_response = None
                if attempt + 1 < attempts:
                    log.debug(f"[HTTP] {label} 请求异常: {exc}，重试 ({attempt + 1}/{attempts})")
                else:
                    log.warning(f"[HTTP] {label} 请求失败: {exc}")
                if attempt + 1 < attempts:
                    time.sleep(0.3 if current_proxy else 1.5 * (attempt + 1))
                continue

            last_response = response
            valid = response.status in ok_statuses and (
                validate is None or validate(response)
            )
            if valid:
                return response

            if attempt + 1 < attempts:
                log.debug(
                    f"[HTTP] {label} status={response.status} 内容/状态不合格，"
                    f"重试 ({attempt + 1}/{attempts})"
                )
            else:
                log.warning(
                    f"[HTTP] {label} 最终失败 status={response.status} "
                    f"({attempt + 1}/{attempts})"
                )
            if attempt + 1 < attempts:
                time.sleep(0.3 if current_proxy else 1.5 * (attempt + 1))

        if last_response is not None:
            return last_response
        raise CdnError(str(last_error) if last_error else "请求失败")

    def get_filelist(
        self,
        version_id: int,
        *,
        proxy: str | None = None,
        use_proxy: bool = True,
        attempts: int | None = None,
        host: str | None = None,
    ) -> CdnResponse:
        """获取 filelist；200 必须是完整 XML，404 必须是可信不存在。"""

        url = self.filelist_url(version_id, host)
        use_proxy = use_proxy and self.proxy_pool is not None
        if attempts is None:
            attempts = 5 if use_proxy else 3

        last_response: CdnResponse | None = None
        last_error: Exception | None = None
        for attempt in range(max(1, attempts)):
            current_proxy = proxy
            if current_proxy is None and use_proxy:
                current_proxy = self.pick_proxy()
            try:
                if self.rate_limiter is not None:
                    self.rate_limiter.wait(current_proxy)
                response = self._curl(
                    url,
                    byte_range=None,
                    ua=self.xml_ua,
                    proxy=current_proxy,
                    timeout=self.xml_timeout,
                )
                # 代理 filelist 被 403 时回退浏览器 UA 再试一次。
                if current_proxy and response.status == 403 and self.xml_ua != BROWSER_UA:
                    log.debug(f"v{version_id} 代理 filelist 403，回退浏览器 UA")
                    if self.rate_limiter is not None:
                        self.rate_limiter.wait(current_proxy)
                    response = self._curl(
                        url,
                        byte_range=None,
                        ua=BROWSER_UA,
                        proxy=current_proxy,
                        timeout=self.xml_timeout,
                    )
            except CdnError as exc:
                last_error = exc
                last_response = None
                if attempt + 1 < attempts:
                    log.debug(f"v{version_id} 请求异常: {exc}，重试 ({attempt + 1}/{attempts})")
                else:
                    log.warning(f"v{version_id} 请求失败: {exc}")
                if attempt + 1 < attempts:
                    time.sleep(0.3 if current_proxy else 1.5 * (attempt + 1))
                continue

            last_response = response
            text = response.body.decode("utf-8", errors="ignore")
            if response.status == 200 and is_valid_filelist(text):
                return response
            if response.status == 404 and is_valid_404(text):
                return response

            if attempt + 1 < attempts:
                if response.status in (200, 404):
                    log.debug(
                        f"v{version_id} HTTP {response.status} 响应内容异常，"
                        f"重试 ({attempt + 1}/{attempts})"
                    )
                else:
                    log.debug(
                        f"v{version_id} HTTP {response.status}，"
                        f"重试 ({attempt + 1}/{attempts})"
                    )
            else:
                if response.status in (200, 404):
                    log.warning(
                        f"v{version_id} HTTP {response.status} 响应内容异常"
                    )
                else:
                    log.warning(f"v{version_id} HTTP {response.status}，重试次数用尽")
            if attempt + 1 < attempts:
                time.sleep(0.3 if current_proxy else 1.5 * (attempt + 1))

        if last_response is not None:
            return last_response
        raise CdnError(str(last_error) if last_error else f"v{version_id} 请求失败")

    def get_range(
        self,
        url: str,
        byte_range: str,
        *,
        proxy: str | None = None,
        attempts: int = 5,
        alternate_after: int | None = 3,
        timeout: int | None = None,
        label: str = "range",
    ) -> bytes:
        response = self.request(
            url,
            byte_range=byte_range,
            ua=self.range_ua,
            proxy=proxy,
            attempts=attempts,
            ok_statuses=(200, 206),
            validate=lambda r: bool(r.body) and not is_html_body(r.body),
            alternate_after=alternate_after,
            timeout=timeout or self.range_timeout,
            label=label,
        )
        if response.status not in (200, 206) or not response.body or is_html_body(response.body):
            raise CdnError(
                f"{label} 最终失败 status={response.status} "
                f"len={len(response.body)}"
            )
        return response.body
