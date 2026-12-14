import pytest
import yaml

from honor_img.proxy.clash import build_config, parse_proxy_names
from honor_img.proxy.pool import (
    ProxyError,
    ProxyPool,
    RateLimiter,
    load_proxy_file,
)


def test_load_proxy_file(tmp_path):
    path = tmp_path / "proxies.txt"
    path.write_text(
        "# comment\nhttp://127.0.0.1:20100\nnode-a\t127.0.0.1:20101\nnode-b http://127.0.0.1:20102\n",
        encoding="utf-8",
    )
    assert load_proxy_file(str(path)) == [
        "http://127.0.0.1:20100",
        "http://127.0.0.1:20101",
        "http://127.0.0.1:20102",
    ]
    bad = tmp_path / "bad.txt"
    bad.write_text("socks5://127.0.0.1:1080\n", encoding="utf-8")
    with pytest.raises(ProxyError):
        load_proxy_file(str(bad))


def test_proxy_pool_round_robin_and_cooldown():
    pool = ProxyPool(["http://a:1", "http://b:1", "http://a:1"], cooldown=60)
    assert len(pool) == 2
    assert pool.next() == "http://a:1"
    assert pool.next() == "http://b:1"
    assert pool.next() == "http://a:1"
    pool.mark_failure("http://a:1")
    assert pool.next() == "http://b:1"
    assert pool.next() == "http://b:1"
    # 全部冷却时仍返回一个节点，不降级为直连
    pool.mark_failure("http://b:1")
    assert pool.next() in ("http://a:1", "http://b:1")
    pool.mark_success("http://a:1")
    assert pool.next() in ("http://a:1", "http://b:1")


def test_rate_limiter_rejects_bad_rate():
    with pytest.raises(ValueError):
        RateLimiter(0)
    limiter = RateLimiter(10)
    assert limiter.interval == 0.1


SUBSCRIPTION = """
mixed-port: 7890
allow-lan: true
proxies:
  - name: node one
    type: vless
    server: 1.2.3.4
    port: 443
  - name: node-two
    type: trojan
    server: 1.2.3.5
    port: 443
"""


def test_parse_and_build_config(tmp_path):
    names = parse_proxy_names(SUBSCRIPTION)
    assert names == ["node one", "node-two"]
    config_text, proxies = build_config(SUBSCRIPTION, names, 20100)
    assert proxies == [
        ("node one", "http://127.0.0.1:20100"),
        ("node-two", "http://127.0.0.1:20101"),
    ]
    data = yaml.safe_load(config_text)
    assert "mixed-port" not in data
    assert data["allow-lan"] is False
    assert data["bind-address"] == "127.0.0.1"
    assert [item["port"] for item in data["listeners"]] == [20100, 20101]
    assert all(
        item["type"] == "mixed" and item["listen"] == "127.0.0.1"
        for item in data["listeners"]
    )


class _FakePoolClient:
    def __init__(self):
        self.proxy_pool = ProxyPool(["http://a:1", "http://b:1"])

    def get_filelist(self, vid, *, proxy=None, use_proxy=True, attempts=1):
        class Resp:
            pass

        r = Resp()
        if proxy == "http://a:1":
            if vid == 100:
                r.status = 200
                r.body = (
                    b"<root><file><packageType>full</packageType>"
                    b"<packageSolution>base</packageSolution>"
                    b"<spath>update_full_base.zip</spath><size>2000000000</size>"
                    b"<sha256>aa</sha256><payloadOffset>828</payloadOffset>"
                    b"<metadataSize>1000</metadataSize></file></root>"
                )
            else:
                r.status = 404
                r.body = b"<Error><Code>NoSuchKey</Code></Error>"
        else:
            r.status = 403
            r.body = b"<html>403 forbidden</html>"
        r.url = "http://x"
        return r


def test_check_proxy_pool():
    from honor_img.proxy.check import check_proxy_pool

    good = check_proxy_pool(_FakePoolClient(), [100], [200])
    assert good == ["http://a:1"]
