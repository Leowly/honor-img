from honor_img.cdn import CdnClient, CdnResponse


def test_get_range_accepts_partial_content(monkeypatch):
    client = CdnClient(host="example.test", alt_host="")
    calls = []

    def fake_curl(url, *, byte_range, ua, proxy, timeout):
        calls.append((url, byte_range))
        return CdnResponse(status=206, body=b"PK\x05\x06tail", url=url)

    monkeypatch.setattr(client, "_curl", fake_curl)
    body = client.get_range("https://example.test/pkg.zip", "100-109", attempts=1)
    assert body == b"PK\x05\x06tail"
    assert calls == [("https://example.test/pkg.zip", "100-109")]


def test_get_range_rejects_html_partial_content(monkeypatch):
    client = CdnClient(host="example.test", alt_host="")
    monkeypatch.setattr(
        client,
        "_curl",
        lambda url, **kw: CdnResponse(status=206, body=b"<html>403</html>", url=url),
    )
    try:
        client.get_range("https://example.test/pkg.zip", "100-109", attempts=1)
    except Exception as exc:
        assert "status=206" in str(exc)
    else:
        raise AssertionError("HTML 206 响应不应被接受")
