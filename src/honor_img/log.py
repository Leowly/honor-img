"""loguru 日志初始化。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from loguru import logger

LOG_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} {level: <7} "
    "{extra[command]: <12} {message}"
)


def console_filter(stats: bool):
    def _filter(record):
        if record["level"].no >= 30:  # WARNING / ERROR 始终显示
            return True
        kind = record["extra"].get("kind")
        if stats:
            return kind in (None, "stats", "summary")
        return kind != "stats"

    return _filter


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def setup_logging(
    command: str,
    log_name: str,
    *,
    log_dir: str | Path = "logs",
    console_level: str = "INFO",
    stats: bool = False,
    log_file: str | Path | None = None,
) -> None:
    """配置控制台、命令日志和 error.log。

    业务模块不在 import 时配置日志，只由 CLI 启动时调用一次。
    """

    logger.remove()
    logger.configure(extra={"command": command})

    logger.add(
        sys.stderr,
        level=console_level,
        format=LOG_FORMAT,
        colorize=sys.stderr.isatty(),
        filter=console_filter(stats),
        backtrace=False,
        diagnose=False,
    )

    log_dir = Path(log_dir)
    main_path = Path(log_file) if log_file else log_dir / f"{log_name}.log"
    error_path = log_dir / "error.log"
    _touch(main_path)
    _touch(error_path)

    common = {
        "level": "DEBUG",
        "format": LOG_FORMAT,
        "rotation": "10 MB",
        "retention": 5,
        "encoding": "utf-8",
        "enqueue": True,
        "backtrace": False,
        "diagnose": False,
    }
    logger.add(main_path, **common)
    logger.add(error_path, **{**common, "level": "WARNING"})


def finish_logging() -> None:
    """等待异步日志线程写完；CLI 退出前调用。"""

    logger.complete()
