"""honor-img 命令行入口。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from loguru import logger

from . import __version__
from .config import (
    DEFAULT_DB,
    DEFAULT_EXPORT_DIR,
    DEFAULT_HOST,
    ConfigError,
    load_config,
)
from .log import finish_logging, setup_logging
from .proxy.check import check_proxy_file
from .proxy.clash import ProxySetupError, build_pool, run_pool
from .proxy.pool import load_proxy_file
from .services.export import ExportBootOptions, run_export_boot
from .services.find import FindMaxOptions, run_find_max
from .services.kernel import (
    FindKernelOptions,
    ScanKernelOptions,
    run_find_kernel,
    run_scan_kernel,
)
from .services.scan import (
    ScanAllOptions,
    ScanListOptions,
    run_scan_all,
    run_scan_list,
)
from .storage.db import Database, DatabaseError
from .storage.export import export_kernel_json, export_packages
from .utils import resolve_cli_path

summary_log = logger.bind(kind="summary")


def _add_host(parser):
    parser.add_argument("-H", "--host", default=None, help="CDN 域名（默认 update-mobile.hihonorcdn.com）")


def _add_proxy(parser, *, check_alias: bool = False):
    parser.add_argument(
        "-p", "--proxy", action="append", default=None,
        help="HTTP 代理地址，可重复，如 http://127.0.0.1:20100",
    )
    if check_alias:
        parser.add_argument(
            "-f", "-P", "--proxy-file", dest="proxy_file", default=None,
            help="代理列表文件，每行一个地址（或 名称<TAB>地址）",
        )
    else:
        parser.add_argument(
            "-P", "--proxy-file", default=None,
            help="代理列表文件，每行一个地址（或 名称<TAB>地址）",
        )


def _add_scan_list(parser):
    parser.add_argument("-s", "--start", type=int, default=None, help="起始 versionId（默认 960000）")
    parser.add_argument("-e", "--end", type=int, default=None, help="扫描边界（包含）")
    parser.add_argument(
        "-d", "--direction", choices=("down", "up", "both"), default=None,
        help="扫描方向（默认 down）",
    )
    parser.add_argument("-r", "--rate", type=float, default=None, help="每秒请求数（默认 10；代理池下为每节点）")
    parser.add_argument("-w", "--window", type=int, default=None, help="最大同时在飞数（0=自动）")
    parser.add_argument("--stop-404", type=int, default=None, help="连续 404 达到该数量后停止该方向（默认 2000）")
    parser.add_argument("-n", "--limit", type=int, default=None, help="最多发起多少个 versionId 请求（0=不限）")
    parser.add_argument("--rescan", choices=("all", "404"), default=None, help="重扫范围：all=全部，404=只重扫 404 记录")
    parser.add_argument("--stats", action=argparse.BooleanOptionalAction, default=None, help="每秒输出统计")
    parser.add_argument("--no-proxy-check", action="store_true", default=None, help="跳过代理池预检")
    parser.add_argument("--no-proxy-scan", action="store_true", default=None, help="filelist 直连，仅 Range 走代理")
    parser.add_argument("--proxy-check-existing", default=None, help="预检要求 200 的已知存在 ID，逗号分隔")
    parser.add_argument("--proxy-check-missing", default=None, help="预检要求可信 404 的已知不存在 ID，逗号分隔")
    _add_host(parser)
    _add_proxy(parser)


def _add_scan_kernel(parser):
    parser.add_argument("ids", nargs="*", type=int, help="只处理指定 versionId（可多个）；显式 ID 会无条件重新提取")
    parser.add_argument("-t", "--threads", type=int, default=None, help="并发线程数（默认 20）")
    parser.add_argument("-n", "--limit", type=int, default=None, help="最多处理多少条（0=不限）")
    parser.add_argument("-m", "--model", default=None, help="只处理指定 model（精确匹配）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--retry-failed", action=argparse.BooleanOptionalAction, default=None, help="只处理上次失败（kernel=''）的条目")
    group.add_argument("--force", action=argparse.BooleanOptionalAction, default=None, help="重新提取全部（含成功、失败、未处理）")
    parser.add_argument("--list-failed", action=argparse.BooleanOptionalAction, default=None, help="列出失败条目后退出")
    parser.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=None, help="只显示待处理条目，不联网不写库")
    parser.add_argument("--stats", action=argparse.BooleanOptionalAction, default=None, help="每秒输出统计")
    _add_host(parser)
    _add_proxy(parser)


def _add_export_boot(parser, *, part: str):
    parser.add_argument("ids", nargs="+", type=int, metavar="VERSION_ID", help="要导出的 versionId")
    parser.add_argument("-o", "--out-dir", default=None, help="输出目录（默认 export/boot）")
    parser.add_argument("-t", "--threads", type=int, default=None, help="并发线程数（默认 4）")
    parser.add_argument("-f", "--force", action=argparse.BooleanOptionalAction, default=None, help="覆盖已存在的文件")
    _add_host(parser)
    _add_proxy(parser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="honor-img",
        description="荣耀固件全量包扫描、内核索引、镜像导出与代理池工具",
    )
    parser.add_argument("-D", "--db", default=None, help=f"SQLite 数据库路径（默认 {DEFAULT_DB}）")
    parser.add_argument("-c", "--config", dest="config_file", default=None, help="配置文件（默认 ./honor-img.toml）")
    parser.add_argument("--log-dir", default=None, help="日志目录（默认 logs）")
    parser.add_argument("--log-file", default=None, help="覆盖当前命令的日志文件路径")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true", help="控制台输出 DEBUG")
    verbosity.add_argument("-q", "--quiet", action="store_true", help="控制台只输出 WARNING/ERROR")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="扫描 versionId")
    scan_sub = p_scan.add_subparsers(dest="scan_command", required=True)
    p_scan_list = scan_sub.add_parser("list", help="扫描 CDN filelist 并写入 packages/scanned_ids")
    _add_scan_list(p_scan_list)
    p_scan_all = scan_sub.add_parser("all", help="扫描全量包并立即提取其内核")
    _add_scan_list(p_scan_all)
    p_scan_all.add_argument("-t", "--threads", type=int, default=None, help="内核提取并发线程数（默认 8）")
    p_scan_kernel = scan_sub.add_parser("kernel", help="从 packages 的 boot 分区提取内核版本")
    _add_scan_kernel(p_scan_kernel)

    p_export = sub.add_parser("export", help="导出 packages.json / kernel.json / boot 镜像")
    p_export.add_argument("-o", "--output", default=None, help="packages.json 输出路径（默认 export/packages.json）")
    p_export.add_argument("--dedupe", action=argparse.BooleanOptionalAction, default=None, help="按 model+version+base_version+sha256 去重")
    _add_host(p_export)
    export_sub = p_export.add_subparsers(dest="export_kind")
    p_export_kernel = export_sub.add_parser("kernel", help="导出 kernel.json")
    p_export_kernel.add_argument("-o", "--output", dest="kernel_output", default=None, help="kernel.json 输出路径（默认 export/kernel.json）")
    p_export_kernel.add_argument(
        "--dedupe", dest="kernel_dedupe", action=argparse.BooleanOptionalAction, default=None,
        help="按 kernel 去重，同一 kernel 只保留 version 最大的记录",
    )
    p_export_kernel.add_argument(
        "-H", "--host", dest="kernel_host", default=None,
        help="生成 url 时使用的 CDN 域名（默认 update-mobile.hihonorcdn.com）",
    )
    p_export_boot = export_sub.add_parser("boot", help="导出 boot.img")
    _add_export_boot(p_export_boot, part="boot")
    p_export_init = export_sub.add_parser("init_boot", help="导出 init_boot.img")
    _add_export_boot(p_export_init, part="init_boot")

    p_find = sub.add_parser("find", help="查找内核或探测最大 versionId")
    find_sub = p_find.add_subparsers(dest="find_command", required=True)
    p_find_kernel = find_sub.add_parser("kernel", help="按系统版本补全内核并按内核构建号筛选")
    p_find_kernel.add_argument("version", help="系统版本，如 8.0.0.204")
    p_find_kernel.add_argument("kernel", help="内核构建号或其中一段")
    p_find_kernel.add_argument("-m", "--model", default=None, help="只匹配指定 model（精确匹配）")
    p_find_kernel.add_argument("-t", "--threads", type=int, default=None, help="并发线程数（默认 8）")
    p_find_kernel.add_argument("-n", "--limit", type=int, default=None, help="最多补全多少条（0=不限）")
    p_find_kernel.add_argument("--exact", action=argparse.BooleanOptionalAction, default=None, help="只匹配完全相同 version")
    p_find_kernel.add_argument("--retry-failed", action=argparse.BooleanOptionalAction, default=None, help="同时重试 kernel='' 的失败条目")
    p_find_kernel.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=None, help="只显示待补全条目，不联网不写库")
    _add_host(p_find_kernel)
    _add_proxy(p_find_kernel)

    p_find_max = find_sub.add_parser("max", help="探测 CDN 上当前最大有效 versionId")
    p_find_max.add_argument("-s", "--start", type=int, default=None, help="起点（默认数据库最大 status=200）")
    p_find_max.add_argument("--step", type=int, default=None, help="初始步长（默认 10000）")
    p_find_max.add_argument("-w", "--window", type=int, default=None, help="每个探测点检查多少个连续 ID（默认 30）")
    p_find_max.add_argument("-t", "--threads", type=int, default=None, help="并发线程数（默认 5）")
    p_find_max.add_argument("--json", action=argparse.BooleanOptionalAction, default=None, help="额外输出 JSON 结果")
    _add_host(p_find_max)

    p_proxy = sub.add_parser("proxy", help="代理池构建、运行与预检")
    proxy_sub = p_proxy.add_subparsers(dest="proxy_command", required=True)
    p_proxy_build = proxy_sub.add_parser("build", help="从 Clash 订阅生成每节点一个本地端口")
    p_proxy_build.add_argument("-s", "--sub", default=None, help="订阅来源：本地文件、http(s) URL 或 -（stdin）")
    p_proxy_build.add_argument("-o", "--out-dir", default=None, help="输出目录（默认 .proxy）")
    p_proxy_build.add_argument("--start-port", type=int, default=None, help="第一个本地端口（默认 20100）")
    p_proxy_build.add_argument("--max-nodes", type=int, default=None, help="最多使用前多少个节点（0=全部）")
    p_proxy_build.add_argument("-m", "--mihomo", default=None, help="mihomo 可执行文件路径")
    p_proxy_build.add_argument("--download", action=argparse.BooleanOptionalAction, default=None, help="本地没有 mihomo 时自动下载")
    p_proxy_build.add_argument("--no-test", action="store_true", default=None, help="不执行 mihomo -t 配置检查")
    p_proxy_build.add_argument("--save-sub", default=None, help="把订阅原文保存到指定文件（权限 600）")
    p_proxy_run = proxy_sub.add_parser("run", help="前台运行 mihomo，Ctrl-C 停止")
    p_proxy_run.add_argument("-d", "--dir", default=None, help="mihomo 工作目录（默认 .proxy）")
    p_proxy_run.add_argument("-c", "--config", dest="proxy_config", default=None, help="配置文件（默认 <dir>/config.yaml）")
    p_proxy_run.add_argument("-m", "--mihomo", default=None, help="mihomo 可执行文件路径")
    p_proxy_run.add_argument("--no-test", action="store_true", default=None, help="启动前不执行配置检查")
    p_proxy_check = proxy_sub.add_parser("check", help="预检代理列表并可选写出可用节点")
    _add_proxy(p_proxy_check, check_alias=True)
    p_proxy_check.add_argument("-o", "--output", default=None, help="可用代理输出文件（可选）")
    p_proxy_check.add_argument("-t", "--threads", type=int, default=None, help="并发线程数（默认 20）")
    p_proxy_check.add_argument("--timeout", type=int, default=None, help="单次请求超时秒数（默认 10）")
    p_proxy_check.add_argument("--existing", default=None, help="要求 200 的已知存在 ID，逗号分隔")
    p_proxy_check.add_argument("--missing", default=None, help="要求可信 404 的已知不存在 ID，逗号分隔")
    p_proxy_check.add_argument("--json", dest="as_json", action=argparse.BooleanOptionalAction, default=None, help="输出代理列表写成 JSON")
    _add_host(p_proxy_check)

    return parser


def _pick(args, section: dict, key: str, default):
    value = getattr(args, key, None)
    if value is not None:
        return value
    return section.get(key, default)


def _host(args, section: dict, cfg) -> str:
    if getattr(args, "host", None) is not None:
        return args.host
    if "host" in section:
        return section["host"]
    general = cfg.section("general")
    if "host" in general:
        return general["host"]
    proxy_cfg = cfg.section("proxy")
    if "host" in proxy_cfg:
        return proxy_cfg["host"]
    return DEFAULT_HOST


def _db_path(args, cfg) -> str:
    if args.db is not None:
        return str(resolve_cli_path(args.db))
    general = cfg.section("general")
    return general.get("db", DEFAULT_DB)


def _proxy_urls(args, cfg) -> list[str]:
    proxy_cfg = cfg.section("proxy")
    cli_proxies = list(getattr(args, "proxy", None) or [])
    cli_file = getattr(args, "proxy_file", None)
    if cli_proxies or cli_file:
        urls = list(cli_proxies)
        if cli_file:
            urls.extend(load_proxy_file(str(resolve_cli_path(cli_file))))
        return urls
    cfg_proxies = proxy_cfg.get("proxy")
    urls = []
    if isinstance(cfg_proxies, str) and cfg_proxies:
        urls.append(cfg_proxies)
    elif isinstance(cfg_proxies, list):
        urls.extend(str(x) for x in cfg_proxies if str(x))
    cfg_file = proxy_cfg.get("proxy_file")
    if cfg_file:
        urls.extend(load_proxy_file(cfg_file))
    return urls


def _command_info(args, cfg) -> tuple[str, str, bool]:
    if args.command == "scan":
        if args.scan_command == "list":
            stats = bool(_pick(args, cfg.section("scan.list"), "stats", False))
            return "scan.list", "scan-list", stats
        if args.scan_command == "all":
            stats = bool(_pick(args, cfg.section("scan.all"), "stats", False))
            return "scan.all", "scan-all", stats
        stats = bool(_pick(args, cfg.section("scan.kernel"), "stats", False))
        return "scan.kernel", "scan-kernel", stats
    if args.command == "export":
        if args.export_kind == "kernel":
            return "export.kernel", "export", False
        if args.export_kind in ("boot", "init_boot"):
            return "export.boot", "export", False
        return "export.packages", "export", False
    if args.command == "find":
        if args.find_command == "kernel":
            return "find.kernel", "find", False
        return "find.max", "find", False
    if args.command == "proxy":
        return f"proxy.{args.proxy_command}", "proxy", False
    return "honor", "honor", False


def _scan_list_kwargs(args, cfg, db_path: str, sec: dict) -> dict:
    proxy_cfg = cfg.section("proxy")
    proxy_urls = _proxy_urls(args, cfg)
    if args.no_proxy_check:
        proxy_check = False
    else:
        proxy_check = bool(sec.get("proxy_check", proxy_cfg.get("check_proxies", True)))
    if args.no_proxy_scan:
        proxy_scan = False
    else:
        proxy_scan = bool(sec.get("proxy_scan", proxy_cfg.get("proxy_scan", True)))
    return {
        "db_path": db_path,
        "start": int(_pick(args, sec, "start", 960000)),
        "end": _pick(args, sec, "end", None),
        "direction": _pick(args, sec, "direction", "down"),
        "rate": float(_pick(args, sec, "rate", 10.0)),
        "window": int(_pick(args, sec, "window", 0)),
        "stop_404": int(_pick(args, sec, "stop_404", 2000)),
        "limit": int(_pick(args, sec, "limit", 0)),
        "rescan": _pick(args, sec, "rescan", "none"),
        "stats": bool(_pick(args, sec, "stats", False)),
        "host": _host(args, sec, cfg),
        "proxy_urls": proxy_urls,
        "proxy_check": proxy_check,
        "proxy_scan": proxy_scan,
        "check_existing": args.proxy_check_existing
        or proxy_cfg.get("check_existing", "970903,977725,977147"),
        "check_missing": args.proxy_check_missing
        or proxy_cfg.get("check_missing", "970904,970906"),
    }


def _dispatch(args, cfg) -> int:
    db_path = _db_path(args, cfg)

    if args.command == "scan" and args.scan_command in ("list", "all"):
        if args.scan_command == "list":
            sec = cfg.section("scan.list")
            opts = ScanListOptions(**_scan_list_kwargs(args, cfg, db_path, sec))
            run_scan_list(opts)
        else:
            sec = cfg.section("scan.all")
            opts = ScanAllOptions(
                **_scan_list_kwargs(args, cfg, db_path, sec),
                threads=int(_pick(args, sec, "threads", 8)),
            )
            run_scan_all(opts)
        return 0

    if args.command == "scan" and args.scan_command == "kernel":
        sec = cfg.section("scan.kernel")
        retry_failed = bool(_pick(args, sec, "retry_failed", False))
        force = bool(_pick(args, sec, "force", False))
        if retry_failed and force:
            raise ValueError("--retry-failed 与 --force 不能同时使用")
        opts = ScanKernelOptions(
            db_path=db_path,
            ids=list(args.ids or []),
            threads=int(_pick(args, sec, "threads", 20)),
            limit=int(_pick(args, sec, "limit", 0)),
            model=_pick(args, sec, "model", None),
            retry_failed=retry_failed,
            list_failed=bool(_pick(args, sec, "list_failed", False)),
            force=force,
            dry_run=bool(_pick(args, sec, "dry_run", False)),
            stats=bool(_pick(args, sec, "stats", False)),
            host=_host(args, sec, cfg),
            proxy_urls=_proxy_urls(args, cfg),
        )
        run_scan_kernel(opts)
        return 0

    if args.command == "export" and args.export_kind is None:
        sec = cfg.section("export")
        output = args.output if args.output is not None else sec.get("output", f"{DEFAULT_EXPORT_DIR}/packages.json")
        output = resolve_cli_path(output)
        dedupe = bool(_pick(args, sec, "dedupe", False))
        host = _host(args, sec, cfg)
        with Database(db_path) as db:
            result = export_packages(db, output, host=host, dedupe=dedupe)
        summary_log.info(
            f"已导出 {result['exported']} 条 packages 到 {output}"
            f"（去重 {result['deduped']} 条，数据库共 {result['total']} 条）"
        )
        return 0

    if args.command == "export" and args.export_kind == "kernel":
        sec = cfg.section("export.kernel")
        output = args.kernel_output if args.kernel_output is not None else sec.get("output", f"{DEFAULT_EXPORT_DIR}/kernel.json")
        output = resolve_cli_path(output)
        if args.kernel_dedupe is not None:
            dedupe = bool(args.kernel_dedupe)
        else:
            dedupe = bool(sec.get("dedupe", False))
        host = args.kernel_host if args.kernel_host is not None else _host(args, sec, cfg)
        with Database(db_path) as db:
            result = export_kernel_json(db, output, host=host, dedupe=dedupe)
        summary_log.info(
            f"已导出 {result['exported']} 条 kernel 到 {output}"
            f"（去重 {result['deduped']} 条，数据库共 {result['total']} 条）"
        )
        return 0

    if args.command == "export" and args.export_kind in ("boot", "init_boot"):
        sec = cfg.section("export.boot")
        out_dir = args.out_dir if args.out_dir is not None else sec.get("out_dir", f"{DEFAULT_EXPORT_DIR}/boot")
        out_dir = str(resolve_cli_path(out_dir))
        opts = ExportBootOptions(
            db_path=db_path,
            ids=list(args.ids),
            out_dir=out_dir,
            threads=int(_pick(args, sec, "threads", 4)),
            force=bool(_pick(args, sec, "force", False)),
            host=_host(args, sec, cfg),
            proxy_urls=_proxy_urls(args, cfg),
            part=args.export_kind,
        )
        run_export_boot(opts)
        return 0

    if args.command == "find" and args.find_command == "kernel":
        sec = cfg.section("find.kernel")
        opts = FindKernelOptions(
            db_path=db_path,
            version=args.version,
            kernel=args.kernel,
            model=_pick(args, sec, "model", None),
            threads=int(_pick(args, sec, "threads", 8)),
            limit=int(_pick(args, sec, "limit", 0)),
            exact=bool(_pick(args, sec, "exact", False)),
            retry_failed=bool(_pick(args, sec, "retry_failed", False)),
            dry_run=bool(_pick(args, sec, "dry_run", False)),
            host=_host(args, sec, cfg),
            proxy_urls=_proxy_urls(args, cfg),
        )
        run_find_kernel(opts)
        return 0

    if args.command == "find" and args.find_command == "max":
        sec = cfg.section("find.max")
        opts = FindMaxOptions(
            db_path=db_path,
            start=_pick(args, sec, "start", None),
            step=int(_pick(args, sec, "step", 10000)),
            window=int(_pick(args, sec, "window", 30)),
            threads=int(_pick(args, sec, "threads", 5)),
            host=_host(args, sec, cfg),
            as_json=bool(_pick(args, sec, "json", False)),
        )
        run_find_max(opts)
        return 0

    if args.command == "proxy" and args.proxy_command == "build":
        sec = cfg.section("proxy.build")
        source = args.sub if args.sub is not None else sec.get("sub")
        if not source:
            raise ValueError("proxy build 需要 --sub（文件、URL 或 -）")
        if source != "-" and "://" not in source:
            source = str(resolve_cli_path(source))
        out_dir = args.out_dir if args.out_dir is not None else sec.get("out_dir", ".proxy")
        out_dir = str(resolve_cli_path(out_dir))
        mihomo = args.mihomo if args.mihomo is not None else sec.get("mihomo")
        if mihomo and ("/" in mihomo or "\\" in mihomo):
            mihomo = str(resolve_cli_path(mihomo))
        save_sub = args.save_sub if args.save_sub is not None else sec.get("save_sub")
        if save_sub:
            save_sub = str(resolve_cli_path(save_sub))
        if args.no_test:
            test = False
        else:
            test = bool(sec.get("test", True))
        build_pool(
            source,
            out_dir=out_dir,
            start_port=int(_pick(args, sec, "start_port", 20100)),
            max_nodes=int(_pick(args, sec, "max_nodes", 0)),
            mihomo=mihomo,
            download=bool(_pick(args, sec, "download", False)),
            test=test,
            save_sub=save_sub,
        )
        return 0

    if args.command == "proxy" and args.proxy_command == "run":
        sec = cfg.section("proxy.run")
        directory = args.dir if args.dir is not None else sec.get("dir", ".proxy")
        directory = str(resolve_cli_path(directory))
        config_path = args.proxy_config if args.proxy_config is not None else sec.get("config")
        if args.proxy_config is not None and config_path:
            config_path = str(resolve_cli_path(config_path))
        mihomo = args.mihomo if args.mihomo is not None else sec.get("mihomo")
        if mihomo and ("/" in mihomo or "\\" in mihomo):
            mihomo = str(resolve_cli_path(mihomo))
        if args.no_test:
            test = False
        else:
            test = bool(sec.get("test", True))
        return run_pool(
            directory=directory,
            config=config_path,
            mihomo=mihomo,
            test=test,
        )

    if args.command == "proxy" and args.proxy_command == "check":
        check_sec = cfg.section("proxy.check")
        proxy_cfg = cfg.section("proxy")
        proxy_file = args.proxy_file if args.proxy_file is not None else proxy_cfg.get("proxy_file")
        if not proxy_file:
            raise ValueError("proxy check 需要 --proxy-file 或在 [proxy] 中配置 proxy_file")
        if args.proxy_file is not None:
            proxy_file = str(resolve_cli_path(proxy_file))
        existing_text = (
            args.existing
            if args.existing is not None
            else check_sec.get(
                "existing", proxy_cfg.get("check_existing", "970903,977725,977147")
            )
        )
        missing_text = (
            args.missing
            if args.missing is not None
            else check_sec.get(
                "missing", proxy_cfg.get("check_missing", "970904,970906")
            )
        )
        from .config import parse_id_list

        existing_ids = parse_id_list(existing_text)
        missing_ids = parse_id_list(missing_text)
        if not existing_ids or not missing_ids:
            raise ValueError("预检 ID 列表不能为空")
        output = args.output if args.output is not None else check_sec.get("output")
        if output:
            output = str(resolve_cli_path(output))
        host = _host(args, check_sec, cfg)
        good = check_proxy_file(
            proxy_file,
            existing_ids=existing_ids,
            missing_ids=missing_ids,
            host=host,
            output=output,
            threads=int(_pick(args, check_sec, "threads", 20)),
            timeout=int(_pick(args, check_sec, "timeout", 10)),
            as_json=bool(
                args.as_json if args.as_json is not None else check_sec.get("json", False)
            ),
        )
        if output:
            summary_log.info(f"已写出 {len(good)} 个可用代理到 {output}")
        if not good:
            summary_log.warning("没有可用代理节点")
        return 0

    raise ValueError("未知命令")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config_file)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2

    command_name, log_name, stats = _command_info(args, cfg)
    general = cfg.section("general")
    if args.log_dir is not None:
        log_dir = resolve_cli_path(args.log_dir)
    else:
        log_dir = Path(general.get("log_dir", "logs"))
    log_file = resolve_cli_path(args.log_file) if args.log_file else None
    if args.quiet:
        console_level = "WARNING"
    elif args.verbose:
        console_level = "DEBUG"
    else:
        console_level = "INFO"

    setup_logging(
        command_name,
        log_name,
        log_dir=log_dir,
        console_level=console_level,
        stats=stats,
        log_file=log_file,
    )
    try:
        return _dispatch(args, cfg)
    except KeyboardInterrupt:
        summary_log.info("收到中断，已保存当前结果")
        return 130
    except (
        ConfigError,
        ValueError,
        ProxySetupError,
        DatabaseError,
        RuntimeError,
        OSError,
    ) as exc:
        if args.verbose:
            logger.exception("命令失败")
        else:
            summary_log.error(f"错误: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        if args.verbose:
            logger.exception("命令失败")
        else:
            summary_log.error(f"未预期错误: {exc}")
        return 1
    finally:
        finish_logging()


if __name__ == "__main__":
    raise SystemExit(main())
