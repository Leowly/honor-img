"""配置文件读取与公共默认值。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "honor-img.toml"

MOBILE_HOST = "update-mobile.hihonorcdn.com"
HOST_ALT = "update.hihonorcdn.com"
CURL_UA = "curl/8.0.0"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) "
    "Gecko/20100101 Firefox/123.0"
)

DEFAULT_DB = "honor_img_index.db"
DEFAULT_HOST = MOBILE_HOST
DEFAULT_LOG_DIR = "logs"
DEFAULT_EXPORT_DIR = "export"

# 每个 section 允许的 key 及类型。类型只做基础校验，未知 key 直接报错。
SCHEMA: dict[str, dict[str, type | tuple[type, ...]]] = {
    "general": {"db": str, "host": str, "log_dir": str},
    "scan.list": {
        "start": int,
        "end": int,
        "direction": str,
        "rate": (int, float),
        "window": int,
        "stop_404": int,
        "limit": int,
        "rescan": str,
        "stats": bool,
        "host": str,
        "proxy_check": bool,
        "proxy_scan": bool,
    },
    "scan.all": {
        "start": int,
        "end": int,
        "direction": str,
        "rate": (int, float),
        "window": int,
        "stop_404": int,
        "limit": int,
        "rescan": str,
        "stats": bool,
        "host": str,
        "proxy_check": bool,
        "proxy_scan": bool,
        "threads": int,
    },
    "scan.kernel": {
        "threads": int,
        "limit": int,
        "model": str,
        "retry_failed": bool,
        "list_failed": bool,
        "force": bool,
        "dry_run": bool,
        "stats": bool,
        "host": str,
    },
    "find.kernel": {
        "threads": int,
        "limit": int,
        "model": str,
        "exact": bool,
        "retry_failed": bool,
        "dry_run": bool,
        "host": str,
    },
    "find.max": {
        "start": int,
        "step": int,
        "window": int,
        "threads": int,
        "json": bool,
        "host": str,
    },
    "export": {"output": str, "dedupe": bool, "host": str},
    "export.kernel": {"output": str, "dedupe": bool, "host": str},
    "export.boot": {"out_dir": str, "threads": int, "force": bool, "host": str},
    "proxy": {
        "proxy": (str, list),
        "proxy_file": str,
        "check_proxies": bool,
        "proxy_scan": bool,
        "check_existing": str,
        "check_missing": str,
        "host": str,
    },
    "proxy.build": {
        "sub": str,
        "out_dir": str,
        "start_port": int,
        "max_nodes": int,
        "download": bool,
        "test": bool,
        "save_sub": str,
        "mihomo": str,
    },
    "proxy.run": {
        "dir": str,
        "config": str,
        "mihomo": str,
        "test": bool,
    },
    "proxy.check": {
        "threads": int,
        "timeout": int,
        "existing": str,
        "missing": str,
        "output": str,
        "json": bool,
        "host": str,
    },
}

# 这些 key 的值是路径；配置文件里的相对路径相对于配置文件目录。
PATH_KEYS: dict[str, set[str]] = {
    "general": {"db", "log_dir"},
    "export": {"output"},
    "export.kernel": {"output"},
    "export.boot": {"out_dir"},
    "proxy": {"proxy_file"},
    "proxy.build": {"sub", "out_dir", "save_sub", "mihomo"},
    "proxy.run": {"dir", "config", "mihomo"},
    "proxy.check": {"output"},
}


class ConfigError(ValueError):
    """配置文件格式或内容错误。"""


@dataclass
class Config:
    data: dict[str, dict[str, Any]]
    path: Path | None = None
    base_dir: Path = field(default_factory=Path.cwd)

    def section(self, name: str) -> dict[str, Any]:
        value = self.data.get(name, {})
        return dict(value) if isinstance(value, dict) else {}

    def get(self, section: str, key: str, default: Any = None) -> Any:
        return self.section(section).get(key, default)

    def has(self, section: str, key: str) -> bool:
        return key in self.section(section)


def _resolve_path(value: str, base_dir: Path) -> str:
    if not value or value == "-" or "://" in value:
        return value
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return str(path)


# mihomo 可以是 PATH 里的命令名；只有包含路径分隔符时才按相对路径解析。
COMMAND_KEYS = {"proxy.build": {"mihomo"}, "proxy.run": {"mihomo"}}


def _flatten_tables(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """把 TOML 的嵌套 table 映射为 scan.list 这样的点分节名。"""
    result: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}.{key}" if prefix else key
        if not isinstance(value, dict):
            section = prefix or name
            result.setdefault(section, {})[key] = value
            continue
        if name in SCHEMA:
            # 一个节既可以直接有键，也可以有子节，如 export 与 export.kernel。
            scalars: dict[str, Any] = {}
            nested: dict[str, Any] = {}
            for child_key, child_value in value.items():
                if isinstance(child_value, dict):
                    nested[child_key] = child_value
                else:
                    scalars[child_key] = child_value
            if scalars:
                result[name] = scalars
            if nested:
                result.update(_flatten_tables(nested, prefix=name))
        else:
            result.update(_flatten_tables(value, prefix=name))
    return result


def validate_config(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层必须是 table")
    data = _flatten_tables(data)
    checked: dict[str, dict[str, Any]] = {}
    for section, values in data.items():
        if section not in SCHEMA:
            raise ConfigError(f"未知配置节: [{section}]")
        if not isinstance(values, dict):
            raise ConfigError(f"[{section}] 必须是 table")
        allowed = SCHEMA[section]
        section_values: dict[str, Any] = {}
        for key, value in values.items():
            if key not in allowed:
                raise ConfigError(f"未知配置项: [{section}].{key}")
            expected = allowed[key]
            # bool 是 int 的子类，需要先判断 bool。
            if expected is int and isinstance(value, bool):
                raise ConfigError(f"[{section}].{key} 应为整数")
            if not isinstance(value, expected):
                raise ConfigError(f"[{section}].{key} 类型不正确")
            section_values[key] = value
        checked[section] = section_values
    return checked


def load_config(path: str | Path | None = None, *, cwd: Path | None = None) -> Config:
    """读取配置。

    path 为空时，只在当前目录查找 honor-img.toml；文件不存在不是错误。
    显式指定的路径不存在则报错。
    """

    cwd = cwd or Path.cwd()
    if path is None:
        candidate = cwd / CONFIG_FILENAME
        if not candidate.is_file():
            return Config(data={}, path=None, base_dir=Path.cwd())
        config_path = candidate
    else:
        config_path = Path(path).expanduser()
        if not config_path.is_absolute():
            config_path = cwd / config_path
        if not config_path.is_file():
            raise ConfigError(f"配置文件不存在: {config_path}")
    try:
        with config_path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件解析失败 {config_path}: {exc}") from exc

    data = validate_config(raw)
    base_dir = config_path.parent
    for section, keys in PATH_KEYS.items():
        if section not in data:
            continue
        for key in keys:
            if key in data[section] and isinstance(data[section][key], str):
                value = data[section][key]
                if key in COMMAND_KEYS.get(section, set()) and "/" not in value and "\\" not in value:
                    continue
                data[section][key] = _resolve_path(value, base_dir)

    return Config(data=data, path=config_path, base_dir=base_dir)


def parse_id_list(text: str) -> list[int]:
    import re

    try:
        return [int(item) for item in re.split(r"[,\s]+", text.strip()) if item]
    except ValueError as exc:
        raise ConfigError(f"ID 列表必须是逗号分隔的整数: {text!r}") from exc
