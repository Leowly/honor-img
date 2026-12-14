
import pytest

from honor_img.config import ConfigError, load_config, parse_id_list


def test_load_config_missing_default_is_empty(tmp_path):
    cfg = load_config(cwd=tmp_path)
    assert cfg.data == {}
    assert cfg.path is None


def test_load_config_relative_paths_and_values(tmp_path):
    (tmp_path / "honor-img.toml").write_text(
        """
[general]
db = "data/index.db"
host = "example.com"

[scan.list]
start = 100
rate = 2.5
stats = true

[proxy.build]
out_dir = "proxy-out"
mihomo = "mihomo"
""",
        encoding="utf-8",
    )
    cfg = load_config(cwd=tmp_path)
    assert cfg.get("general", "db") == str(tmp_path / "data/index.db")
    assert cfg.get("scan.list", "start") == 100
    assert cfg.get("scan.list", "rate") == 2.5
    assert cfg.get("scan.list", "stats") is True
    assert cfg.get("proxy.build", "out_dir") == str(tmp_path / "proxy-out")
    assert cfg.get("proxy.build", "mihomo") == "mihomo"


def test_load_config_explicit_missing(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.toml", cwd=tmp_path)


def test_load_config_mixed_parent_and_child_sections(tmp_path):
    path = tmp_path / "mixed.toml"
    path.write_text(
        """
[export]
output = "out/packages.json"
dedupe = true

[export.kernel]
output = "out/kernel.json"

[scan.all]
threads = 6

[proxy]
check_proxies = false

[proxy.check]
threads = 3
""",
        encoding="utf-8",
    )
    cfg = load_config(path, cwd=tmp_path)
    assert cfg.get("export", "output") == str(tmp_path / "out/packages.json")
    assert cfg.get("export", "dedupe") is True
    assert cfg.get("export.kernel", "output") == str(tmp_path / "out/kernel.json")
    assert cfg.get("scan.all", "threads") == 6
    assert cfg.get("proxy", "check_proxies") is False
    assert cfg.get("proxy.check", "threads") == 3


def test_example_config_is_valid():
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "honor-img.example.toml"
    cfg = load_config(example)
    assert cfg.get("scan.all", "threads") == 8
    assert cfg.get("export", "dedupe") is False
    assert cfg.get("export.kernel", "dedupe") is False
    assert cfg.get("proxy.check", "threads") == 20


@pytest.mark.parametrize(
    "text",
    [
        "[unknown]\na = 1\n",
        "[scan.list]\nnope = 1\n",
        "[scan.list]\nstart = true\n",
        "[scan.list]\nrate = \"fast\"\n",
        "[scan.list]\nstart = 1\n",
    ],
)
def test_load_config_rejects_bad_data(tmp_path, text):
    path = tmp_path / "bad.toml"
    path.write_text(text, encoding="utf-8")
    if "start = 1" in text:
        # 合法配置不应报错
        assert load_config(path, cwd=tmp_path).get("scan.list", "start") == 1
    else:
        with pytest.raises(ConfigError):
            load_config(path, cwd=tmp_path)


def test_parse_id_list():
    assert parse_id_list("970903, 977725\n977147") == [970903, 977725, 977147]
    with pytest.raises(ConfigError):
        parse_id_list("abc")
