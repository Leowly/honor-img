# honor-img

荣耀固件全量包索引工具：扫描 CDN 的 `versionId`、记录全量包元数据、从 boot 分区提取 Linux 内核版本，并按需导出 JSON 或镜像文件。

## 安装

需要 Python 3.13+、`curl`。在本目录执行：

```bash
uv sync
uv run honor-img --help
```

未安装时可用模块方式运行：`PYTHONPATH=src uv run python -m honor_img.cli --help`；推荐使用已安装的 `honor-img` 命令。

## 在线站点与自动化（本 fork 新增）

- 站点：<https://lovelisy.github.io/honor-img/>，数据源是本仓库的 `packages.json`（上游 `honor-img export` 的 4 字段，内核已内联）与 `kernel.json`
- `HonorCdnFinder`（`.github/workflows/honor-cdn-finder.yml`）：调用 `honor-img scan all` 扫描+提取内核 → `honor-img export` 导出两个 JSON → 构建并发布站点。带 20h gate（`scan-state.json` 心跳）保证每天最多真扫一次；schedule 每天北京 00:00，因本仓库是 fork、GitHub 原生 schedule 实测不派发，实际每日触发由外部 cron 调 `workflow_dispatch`（`force=false`）完成
- `Kernel index`（`.github/workflows/kernel.yml`）：调用 `honor-img scan kernel` 补内核，内置多线程，支持单 versionID 查询
- 前端源码在 `gh-pages` 分支的 `web/`（`index.html` + `build.py`），工作流构建前从该分支取出，发布时保留；`honor_img_index.db` 由上游 Git LFS 跟踪，工作流通过 artifact 在各轮之间接续

仓库里只跟踪示例配置 `honor-img.example.toml`，不会自动读取它。需要自定义默认参数时，手动复制并把文件名中的 `example.` 去掉：

```bash
cp honor-img.example.toml honor-img.toml
```

`honor-img.toml` 已被 `.gitignore` 忽略，不要提交；不存在时直接使用内置默认值。

## 数据文件

- `honor_img_index.db`：唯一数据源，SQLite 数据库。仓库通过 Git LFS 跟踪，克隆后执行 `git lfs install && git lfs pull` 获取实体文件。
- `honor-img.toml`：本地配置文件（已忽略，不提交），可从 `honor-img.example.toml` 复制。
- `logs/`：运行日志（已忽略）。
- `export/`：导出结果（已忽略）。
- `backups/`：本地备份（已忽略）。

### 数据库结构

```sql
CREATE TABLE scanned_ids (
  version_id INTEGER PRIMARY KEY,
  status INTEGER NOT NULL CHECK (status IN (200, 404)),
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE packages (
  version_id INTEGER PRIMARY KEY,
  model TEXT NOT NULL,
  version TEXT NOT NULL,
  base_version TEXT,
  patch TEXT,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  payload_offset INTEGER NOT NULL,
  metadata_size INTEGER NOT NULL,
  spath TEXT NOT NULL,
  kernel TEXT,
  found_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
```

- `scanned_ids` 只记录成功得到可信 200 或 404 的 ID；403、超时、TLS 失败、残缺 XML 等不写入，下次仍会重试。已扫描的 200 默认跳过；`--rescan all` 重扫全部，`--rescan 404` 只重扫 404。
- `packages` 中只保存 `packageType=full` 且 `packageSolution=base` 且大小不少于 1GB 的包。
- `kernel` 三态：`NULL` 未处理；`''` 已尝试但失败或无内核；非空字符串为提取到的 Linux 内核版本。
- `found_at`、`updated_at` 使用 UTC 的 `YYYY-MM-DD HH:MM:SS`。

数据库是扫描的唯一存储，扫描过程中实时写入；不会生成中间 JSON。按 version_id 查询的最新结果在其他进程看来最多滞后几十条未提交记录，正常结束或 Ctrl-C 收尾时会提交。

## 快速开始

```bash
# 直连向下扫描（默认 rate=10，窗口自动）
uv run honor-img scan list -s 960000 -r 10

# 使用本地代理池（--rate 为每个节点的速率）
uv run honor-img scan list -P .proxy/proxies.txt -r 8 --stats

# 扫描全量包，同时自动提取新包的内核
uv run honor-img scan all -P .proxy/proxies.txt -r 8 -t 8 --stats

# 单独提取尚未处理的内核
uv run honor-img scan kernel

# 导出 packages.json / kernel.json
uv run honor-img export
uv run honor-img export kernel

# 导出 boot / init_boot
uv run honor-img export boot 977725
uv run honor-img export init_boot 977725

# 按系统版本补全内核并筛选内核构建号
uv run honor-img find kernel 11.0.0.125 ge59d9bc7b81b

# 探测 CDN 当前最大有效 versionId
uv run honor-img find max
```

## 全局选项

`honor-img [全局选项] <命令> ...`

- `-D, --db PATH`：数据库路径，默认 `honor_img_index.db`。
- `-c, --config PATH`：配置文件，默认当前目录 `honor-img.toml`。
- `--log-dir DIR`：日志目录，默认 `logs`。
- `--log-file PATH`：覆盖当前命令的日志文件路径。
- `-v, --verbose` / `-q, --quiet`：控制台输出 DEBUG / 仅 WARNING、ERROR。
- `-V, --version`：显示版本号。

命令行参数优先于配置文件，配置文件优先于内置默认值。配置中的相对路径相对于配置文件所在目录。详见 `honor-img.example.toml`，支持所有命令参数的长期默认值。

## 命令

### scan list

扫描 CDN filelist，记录 200/404，并将 full/base 包写入 `packages`。不会直接写 JSON。

- `-s/--start`：起始 versionId，默认 960000。方向为 down 时从 `start-1` 开始；up 从 `start` 开始。
- `-e/--end`：边界（包含），默认不限。
- `-d/--direction {down,up,both}`：默认 down。
- `-r/--rate`：每秒请求数，默认 10；使用代理池时表示每个节点的速率。
- `-w/--window`：最大同时在飞的 versionId 数，0 为自动（直连 50，代理池为节点数的 3 倍且不少于 50）。
- `--stop-404`：连续 404 达到该数量后停止该方向，默认 2000。
- `-n/--limit`：最多发起的请求数，0 不限。
- `--rescan {all,404}`：重扫全部或仅重扫 404 记录。
- `--stats/--no-stats`：每秒输出速率、活跃数、游标统计。
- `--no-proxy-check`：跳过代理池预检。
- `--no-proxy-scan`：filelist 请求直连，仅 Range 请求走代理。
- `--proxy-check-existing`：预检要求返回 200 且为合法 full/base XML 的已知 ID，逗号分隔。
- `--proxy-check-missing`：预检要求返回可信 404 的已知不存在 ID，逗号分隔。
- `-H/--host`：CDN 域名，默认 `update-mobile.hihonorcdn.com`。
- `-p/--proxy`：HTTP 代理，可重复。
- `-P/--proxy-file`：代理列表文件，每行一个地址，或 `名称<TAB>地址`。

每个 versionId 使用独立线程，完成一个再补一个，直到达到窗口上限。代理模式下，同一个 versionId 固定使用一个节点，失败后重试才切换；404 必须响应体可信且不是 403 页面，否则重试。退出时提交已完成的数据库写入。

### scan all

`honor-img scan all` 是 `scan list` 与内核提取的合并模式：扫描参数与 `scan list` 完全相同，发现新的全量包并写入 `packages` 后，立即把 `kernel IS NULL` 的包交给内核提取线程池；每提取完一个就写回数据库，不会等整轮扫描结束。

- 复用 `scan list` 的全部选项，并新增 `-t/--threads`：内核提取并发线程数，默认 8。
- 扫描请求与内核 Range 请求共用同一个 CdnClient、代理池和全局限速器；`--rate` 控制每个节点的总请求速率，`--window` 控制扫描在飞数，`-t` 控制内核并发数。
- 已有有效内核的包不重复提取；默认不重试 `kernel=''` 的失败条目。
- 单个包提取失败会自动重试一次，仍失败则写入 `kernel=''`。
- Ctrl-C 时停止启动新的扫描和内核任务；已经运行的内核任务会收尾并写入数据库，排队但尚未开始的内核任务保持 `kernel=NULL`，之后可用 `scan kernel` 补全。
- `--stats` 输出同时在飞/排队的内核任务数和 `kernel pkg/s ok/s fail/s kactive kqueue`。
- 日志写入 `logs/scan-all.log`；配置节为 `[scan.all]`。

### scan kernel

从已入库包的 boot 分区提取 Linux 内核版本，写入 `packages.kernel`。默认只处理 `kernel IS NULL`。

- `VERSION_ID...`：显式指定时无条件重新提取。
- `-t/--threads`：并发线程数，默认 20。
- `-n/--limit`：最多处理数量，0 不限。
- `-m/--model`：精确匹配 model。
- `--retry-failed`：只处理 `kernel=''` 的失败条目。
- `--force`：重新提取全部。
- `--list-failed`：列出失败条目后退出。
- `--dry-run`：只显示待处理条目，不联网不写库。
- `--stats`：每秒输出 `pkg/s ok/s fail/s active done total eta`，终端不再逐条刷成功日志。
- `-H`、`-p`、`-P`：同 scan list。

单个条目失败会自动重试一次；仍失败写入 `kernel=''`，以后用 `--retry-failed` 重试。

### export

- `honor-img export [-o OUTPUT] [--dedupe]`：导出 packages.json，字段顺序为 `version_id, version, kernel, url`，按 version_id 降序；默认一个 version_id 一行；`--dedupe` 按 `(model, version, base_version, sha256)` 去重并保留最大 version_id。URL 由 `https://<host>/TDS/data/bl/files/v<version_id>/f1/full/<spath>` 现场生成。
- `honor-img export kernel [-o OUTPUT] [--dedupe] [-H HOST]`：导出 kernel.json，字段为 `version_id, version, kernel, url, payload_offset, metadata_size`，只包含非空内核；其中 `url` 可直接配合 `payload_offset`、`metadata_size` 通过 Range 提取 `boot.img`。默认保留全部记录，`--dedupe` 按 kernel 去重，同一 kernel 只保留 `version` 最大的一条（版本号按数字段比较，相同 version 时取较大的 version_id）。
- `honor-img export boot VERSION_ID... [-o OUT_DIR] [-t THREADS] [-f]`：导出 `boot_v<id>.img`。
- `honor-img export init_boot VERSION_ID...`：导出 `init_boot_v<id>.img`。

导出会先写临时文件再原子替换，输出目录默认 `export/`。

### find kernel

`honor-img find kernel <version> <kernel> [选项]`

先为匹配的软件版本补全缺失内核，再筛选内核字符串包含目标构建号的记录并打印 versionID、model、version、kernel 与包 URL。version 默认匹配目标本身及 `8.0.0.204(log)`、`(SPx)` 等变体；`--exact` 只匹配完全相等。

- `-m/--model`、`-t/--threads`（默认 8）、`-n/--limit`、`--exact`、`--retry-failed`、`--dry-run`、`-H`、`-p`、`-P`。

### find max

`honor-img find max` 仅在 CDN 上探测最大有效 versionId，不写数据库。

- `-s/--start`：起点，默认数据库中最大 status=200 的 ID，库空时 960000。
- `--step`：初始步长，默认 10000。
- `-w/--window`：每个探测点检查的连续 ID 数，默认 30。
- `-t/--threads`：并发线程数，默认 5。
- `--json`：额外输出 `{"max_version_id": ...}`。
- `-H/--host`。

### proxy build / run / check

- `proxy build -s <文件|URL|-> [-o .proxy] [--start-port 20100] [--max-nodes N] [-m mihomo] [--download] [--no-test] [--save-sub FILE]`：解析 Clash 订阅，为每个节点生成一个本地 mixed 监听端口（默认 127.0.0.1，从 20100 起），写出 `config.yaml` 与 `proxies.txt`（权限 600）。订阅 URL 的 path/query 不会写入日志；`--save-sub` 会完整保存订阅（权限 600，敏感）。
- `proxy run [-d .proxy] [-c config.yaml] [-m mihomo] [--no-test]`：前台运行 mihomo，Ctrl-C 停止；不做后台守护。
- `proxy check [-p PROXY]... [-f PROXY_FILE] [-o OUTPUT] [-t 20] [--timeout 10] [--existing IDS] [--missing IDS] [--json] [-H HOST]`：检查哪些代理能对已知存在 ID 返回完整 200 filelist、对已知不存在 ID 返回可信 404；可选把可用节点写为 txt 或 JSON，不覆盖输入文件。

代理池启用后，`scan list` 的 `--rate` 表示每节点速率；直连模式表示总速率。所有扫描/内核/导出请求均支持 `-P`，其中 `scan kernel`、`find kernel` 默认也会在配置了代理时走代理池。

## 日志

统一写入 `logs/`：

- `scan-list.log`、`scan-all.log`、`scan-kernel.log`、`find.log`、`export.log`、`proxy.log`：对应命令的 DEBUG 全量日志。
- `error.log`：所有 WARNING/ERROR 汇总。
- 轮转大小 10MB，保留 5 份。
- 终端默认显示 INFO 及以上；`-v` 显示 DEBUG，`-q` 仅 WARNING/ERROR；`--stats` 模式下终端只显示统计和汇总，逐条成功日志仍写入文件。
- 重试前两次为 DEBUG，最终失败只打一条 WARNING；业务模块不自行配置日志，由 CLI 启动时统一初始化。

## 开发与测试

```bash
uv sync
uv run pytest -q
uv run ruff check src tests
```

项目结构：

```text
src/honor_img/
  cli.py            命令行入口
  config.py         TOML 配置与校验
  log.py            loguru 日志配置
  cdn.py            curl 封装、filelist/Range 请求与响应校验
  payload.py        payload.bin/protobuf、ZIP 尾部、boot 内核解析
  models.py         Package 数据模型
  storage/          SQLite 存储、导出、旧库迁移
  services/         scan/export/find 业务逻辑
  proxy/            代理池、Clash 构建、代理预检
```
