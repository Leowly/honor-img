import json

from honor_img.cli import main
from honor_img.models import Package
from honor_img.storage.db import Database


def make_pkg(vid, **overrides):
    values = {
        "version_id": vid,
        "model": "M",
        "version": "1.0.0.1",
        "base_version": "M 1.0.0.1",
        "patch": "2026-12-01",
        "size": 2_000_000_000,
        "sha256": "a" * 64,
        "payload_offset": 828,
        "metadata_size": 1000,
        "spath": "update_full_base.zip",
        "kernel": "Linux version 6.1",
    }
    values.update(overrides)
    return Package(**values)


def test_cli_version_and_help(capsys):
    try:
        main(["-V"])
    except SystemExit as exc:
        assert exc.code == 0
    out = capsys.readouterr()
    assert "honor-img" in (out.out + out.err)

    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0


def test_cli_export_packages_and_kernel(tmp_path):
    db_path = tmp_path / "cli.db"
    with Database(db_path) as db:
        db.upsert_package(make_pkg(2))
        db.upsert_package(make_pkg(1, kernel=None))
        db.upsert_scanned(2, 200)
        db.commit()
    log_dir = tmp_path / "logs"
    pkg_out = tmp_path / "packages.json"
    kernel_out = tmp_path / "kernel.json"

    assert main(["-D", str(db_path), "--log-dir", str(log_dir), "export", "-o", str(pkg_out)]) == 0
    rows = json.loads(pkg_out.read_text(encoding="utf-8"))
    assert [r["version_id"] for r in rows] == [2, 1]
    assert rows[0]["url"].startswith("https://update-mobile.hihonorcdn.com/")
    assert rows[0]["kernel"] == "Linux version 6.1"

    assert main(
        ["-D", str(db_path), "--log-dir", str(log_dir), "export", "kernel", "-o", str(kernel_out)]
    ) == 0
    rows = json.loads(kernel_out.read_text(encoding="utf-8"))
    assert rows == [
        {
            "version_id": 2,
            "version": "1.0.0.1",
            "kernel": "Linux version 6.1",
            "url": "https://update-mobile.hihonorcdn.com/TDS/data/bl/files/v2/f1/full/update_full_base.zip",
            "payload_offset": 828,
            "metadata_size": 1000,
        }
    ]
    assert (log_dir / "export.log").is_file()
    assert (log_dir / "error.log").is_file()


def test_cli_export_kernel_dedupe_option():
    from honor_img.cli import build_parser

    args = build_parser().parse_args(["export", "kernel", "--dedupe"])
    assert args.kernel_dedupe is True
    args = build_parser().parse_args(["export", "kernel", "--no-dedupe"])
    assert args.kernel_dedupe is False


def test_cli_export_kernel_dedupe_runs(tmp_path):
    db_path = tmp_path / "cli.db"
    with Database(db_path) as db:
        db.upsert_package(make_pkg(2, version="10.0.0.1"))
        db.upsert_package(make_pkg(1, version="9.0.0.1"))
        db.commit()
    out = tmp_path / "kernel.json"
    log_dir = tmp_path / "logs"
    assert main(
        ["-D", str(db_path), "--log-dir", str(log_dir), "export", "kernel", "--dedupe", "-o", str(out)]
    ) == 0
    rows = json.loads(out.read_text(encoding="utf-8"))
    assert len(rows) == 1
    assert rows[0]["version_id"] == 2
    assert rows[0]["version"] == "10.0.0.1"
    assert rows[0]["payload_offset"] == 828
    assert rows[0]["metadata_size"] == 1000
    assert rows[0]["url"].endswith("/v2/f1/full/update_full_base.zip")

    assert main(
        ["-D", str(db_path), "--log-dir", str(log_dir), "export", "kernel", "-o", str(out)]
    ) == 0
    rows = json.loads(out.read_text(encoding="utf-8"))
    assert [r["version_id"] for r in rows] == [2, 1]


def test_cli_config_error_returns_2(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[unknown]\nx = 1\n", encoding="utf-8")
    assert main(["-c", str(bad), "export"]) == 2
