import zipfile
from io import BytesIO

from honor_img.models import Package
from honor_img.services import kernel as kernel_service
from honor_img.services.find import FindMaxOptions, run_find_max
from honor_img.services.kernel import (
    FindKernelOptions,
    ScanKernelOptions,
    run_find_kernel,
    run_kernel_tasks,
    run_scan_kernel,
)
from honor_img.services.scan import ScanListOptions, run_scan_list
from honor_img.storage.db import Database


def zip_bytes():
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("VERSION.mbn", "TEST-LGRP1-CHN 10.0.0.1\n")
        zf.writestr("SOFTWARE_VER.mbn", "base_version:TEST-LGRP1-CHN 10.0.0.1\n")
    return buf.getvalue()


FULL_XML = (
    "<root><file>"
    "<packageType>full</packageType>"
    "<packageSolution>base</packageSolution>"
    "<spath>update_full_base.zip</spath>"
    "<size>2000000000</size>"
    "<sha256>" + "A" * 64 + "</sha256>"
    "<payloadOffset>828</payloadOffset>"
    "<metadataSize>1000</metadataSize>"
    "<securityPatch>2026-12-01</securityPatch>"
    "</file></root>"
)
NON_FULL_XML = (
    "<root><file><packageType>cust</packageType>"
    "<packageSolution>cust</packageSolution><spath>update.zip</spath>"
    "<size>100</size></file></root>"
)
MISSING_XML = "<Error><Code>NoSuchKey</Code></Error>"


class FakeResponse:
    def __init__(self, status, body, url="http://fake"):
        self.status = status
        self.body = body if isinstance(body, bytes) else body.encode()
        self.url = url


class FakeClient:
    def __init__(self, filelists, zip_data=None, max_id=None):
        self.filelists = filelists
        self.zip_data = zip_data or zip_bytes()
        self.max_id = max_id
        self.calls = []

    def get_filelist(self, vid, **kwargs):
        self.calls.append(vid)
        if self.max_id is not None:
            if vid <= self.max_id:
                return FakeResponse(200, FULL_XML)
            return FakeResponse(404, MISSING_XML)
        if vid in self.filelists:
            status, body = self.filelists[vid]
            return FakeResponse(status, body)
        return FakeResponse(404, MISSING_XML)

    def package_url(self, vid, spath, host=None):
        return f"https://example.com/v{vid}/{spath}"

    def get_range(self, url, byte_range, **kwargs):
        start, end = (int(x) for x in byte_range.split("-"))
        return self.zip_data[start : end + 1]


def make_pkg(vid, version="10.0.0.1", model="TEST-LGRP1-CHN", kernel=None):
    return Package(
        version_id=vid,
        model=model,
        version=version,
        base_version=f"{model} 10.0.0.1",
        patch="2026-12-01",
        size=2_000_000_000,
        sha256="a" * 64,
        payload_offset=828,
        metadata_size=1000,
        spath="update_full_base.zip",
        kernel=kernel,
    )


def test_scan_list_writes_packages_and_scanned(tmp_path, monkeypatch):
    db_path = tmp_path / "scan.db"
    from honor_img.services import scan as scan_service

    def fake_parse_package(vid, xml, client):
        assert vid == 100
        return make_pkg(vid)

    monkeypatch.setattr(scan_service, "parse_package", fake_parse_package)
    client = FakeClient(
        {
            102: (200, NON_FULL_XML),
            101: (404, MISSING_XML),
            100: (200, FULL_XML),
        }
    )
    opts = ScanListOptions(
        db_path=str(db_path),
        start=103,
        end=100,
        direction="down",
        rate=100,
        window=2,
        stop_404=10,
        limit=3,
        proxy_urls=[],
        proxy_check=False,
    )
    result = run_scan_list(opts, client=client)
    assert result["processed"] == 3
    assert result["full"] == 1
    with Database(db_path) as db:
        assert db.status_of(100) == 200
        assert db.status_of(101) == 404
        assert db.status_of(102) == 200
        pkg = db.get_package(100)
        assert pkg.model == "TEST-LGRP1-CHN"
        assert pkg.version == "10.0.0.1"
        assert pkg.sha256 == "a" * 64
        assert pkg.kernel is None
        assert db.counts()["packages"] == 1


def test_scan_kernel_and_find_kernel(tmp_path, monkeypatch):
    db_path = tmp_path / "kernel.db"
    with Database(db_path) as db:
        for vid in (201, 202, 203, 205):
            db.upsert_package(make_pkg(vid, kernel=None))
        db.upsert_package(make_pkg(204, version="10.0.0.2(log)", kernel=None))
        db.commit()

    calls = []

    def fake_extract(client, pkg):
        calls.append(pkg.version_id)
        if pkg.version_id == 202:
            raise RuntimeError("bad")
        if pkg.version == "10.0.0.2(log)":
            return "Linux version 6.1-find"
        return f"Linux version 6.1-{pkg.version_id}"

    monkeypatch.setattr(kernel_service, "extract_kernel", fake_extract)
    client = FakeClient({})
    db = Database(db_path)
    result = run_kernel_tasks(
        db,
        client,
        db.packages(kernel_mode="null"),
        threads=2,
        retry_delay=0,
    )
    assert result["total"] == 5
    assert result["ok"] == 4
    assert result["fail"] == 1
    assert db.get_package(201).kernel == "Linux version 6.1-201"
    assert db.get_package(202).kernel == ""
    assert sorted(p.version_id for p in db.packages(kernel_mode="failed")) == [202]

    # 全部处理完后，默认 scan kernel 只补 NULL，不碰失败条目
    calls.clear()
    opts = ScanKernelOptions(db_path=str(db_path), threads=2, dry_run=False)
    result = run_scan_kernel(opts, client=client, db=db, retry_delay=0)
    assert result["total"] == 0
    assert calls == []

    # --retry-failed 才重新处理失败条目
    calls.clear()
    opts = ScanKernelOptions(
        db_path=str(db_path), threads=2, retry_failed=True, dry_run=False
    )
    result = run_scan_kernel(opts, client=client, db=db, retry_delay=0)
    assert result["total"] == 1
    assert calls == [202, 202]  # 失败后会重试一次
    assert db.get_package(202).kernel == ""

    calls.clear()
    find_opts = FindKernelOptions(
        db_path=str(db_path), version="10.0.0.2", kernel="6.1-find"
    )
    # 204 已有内核，无需联网
    result = run_find_kernel(find_opts, client=client, db=db, retry_delay=0)
    assert result["matched"] == 1
    assert result["found"] == 1
    assert calls == []
    db.close()


def test_scan_kernel_selection_and_list_failed(tmp_path):
    db_path = tmp_path / "select.db"
    with Database(db_path) as db:
        db.upsert_package(make_pkg(1, kernel=None))
        db.upsert_package(make_pkg(2, kernel=""))
        db.upsert_package(make_pkg(3, kernel="ok"))
        db.commit()
        assert [p.version_id for p in db.packages(kernel_mode="null")] == [1]
        assert [p.version_id for p in db.packages(kernel_mode="failed")] == [2]
        assert [p.version_id for p in db.packages(kernel_mode="nonempty")] == [3]
        assert [p.version_id for p in db.list_failed()] == [2]
    opts = ScanKernelOptions(db_path=str(db_path), list_failed=True)
    result = run_scan_kernel(opts)
    assert result == {"failed": 1}


def test_find_max(tmp_path):
    db_path = tmp_path / "max.db"
    with Database(db_path) as db:
        db.upsert_scanned(90, 200)
        db.commit()
    client = FakeClient({}, max_id=100)
    opts = FindMaxOptions(db_path=str(db_path), start=90, step=2, window=2, threads=2)
    assert run_find_max(opts, client=client) == 100
