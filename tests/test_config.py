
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
