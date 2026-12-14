"""少量通用工具。"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any


def ensure_dir(path: str | Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    path = Path(path)
    ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: str | Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: str | Path, data: Any) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, text)


def resolve_cli_path(value: str | Path, base: Path | None = None) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (base or Path.cwd()) / path
    return path


def version_sort_key(value: str | None) -> tuple:
    """把版本字符串转成自然排序 key，数字段按数值比较。"""
    tokens = re.findall(r"\d+|[A-Za-z]+|[^\dA-Za-z]+", (value or "").strip())
    return tuple(
        (0, int(token)) if token.isdigit() else (1, token.lower())
        for token in tokens
    )


def version_matches(value: str | None, target: str, exact: bool = False) -> bool:
    value = (value or "").strip()
    target = target.strip()
    if exact:
        return value == target
    if value == target:
        return True
    # 默认把 8.0.0.204(log)、(SP1) 等同一版本的变体也算进来
    return any(value.startswith(target + sep) for sep in ("(", "[", " "))
