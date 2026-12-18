# honor-img

荣耀固件全量包索引工具：扫描 CDN 的 `versionId`、记录全量包元数据、从 boot 分区提取 Linux 内核版本，并导出 JSON 或 boot 镜像。

<p align="center">
  <a href="https://lovelisy.github.io/honor-img/">
    <img src="https://lovelisy.github.io/honor-img/stats.svg" alt="已收录全量包实时统计" width="760">
  </a>
</p>

## 在线站点与自动化

- 站点：<https://lovelisy.github.io/honor-img/>，数据源为根目录的 `packages.json`（4 字段，内核已内联）与 `kernel.json`
- `HonorCdnFinder`（`.github/workflows/honor-cdn-finder.yml`）：`honor-img scan all` 扫描并提取内核 → `honor-img export` 导出 JSON → 构建并发布站点。带 20h gate（`scan-state.json`），每天最多真扫一次；因 fork 仓库 GitHub 原生 schedule 不派发，每日触发由外部 cron 调 `workflow_dispatch`（`force=false`）完成
- `Kernel index`（`.github/workflows/kernel.yml`）：`honor-img scan kernel` 补内核，支持单 versionID 查询
- 前端源码在 `gh-pages` 分支的 `web/`（`index.html` + `build.py`），工作流构建前从该分支取出；`honor_img_index.db` 由 Git LFS 跟踪，工作流通过 artifact 在各轮之间接续

## 安装

需要 Python 3.13+、`curl`。

```bash
uv sync
uv run honor-img --help
```

## 快速开始

```bash
# 扫描 filelist（直连，默认 rate=10）
uv run honor-img scan list -s 960000 -r 10

# 扫描全量包并自动提取内核
uv run honor-img scan all -P .proxy/proxies.txt -r 8 -t 8 --stats

# 单独补全内核
uv run honor-img scan kernel

# 导出 packages.json / kernel.json
uv run honor-img export
uv run honor-img export kernel

# 导出 boot / init_boot 镜像
uv run honor-img export boot 977725
uv run honor-img export init_boot 977725

# 按系统版本补全内核并筛选构建号
uv run honor-img find kernel 11.0.0.125 ge59d9bc7b81b

# 探测 CDN 当前最大有效 versionId
uv run honor-img find max
```

完整命令与参数见 `honor-img --help` 及各子命令 `--help`，配置项见 `honor-img.example.toml`。

## 配置

仅跟踪示例 `honor-img.example.toml`。自定义时复制为 `honor-img.toml`（已忽略，勿提交），不存在则使用内置默认值：

```bash
cp honor-img.example.toml honor-img.toml
```

## 数据文件

- `honor_img_index.db`：唯一数据源（SQLite，Git LFS 跟踪；克隆后 `git lfs install && git lfs pull`）
- `packages.json` / `kernel.json`：上游 `honor-img export` 导出结果
- `scan-state.json`：定时扫描心跳（20h gate）
- `logs/`、`export/`、`backups/`：本地运行产物（已忽略）

数据库要点：`scanned_ids` 只记录可信 200/404；`packages` 只存 `packageType=full`、`packageSolution=base` 且 ≥1GB 的包；`kernel` 三态（`NULL` 未处理 / `''` 失败 / 非空为版本号）。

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
  log.py            日志配置
  cdn.py            curl 封装与响应校验
  payload.py        payload.bin/protobuf、ZIP 尾部、boot 内核解析
  models.py         Package 数据模型
  storage/          SQLite 存储、导出、旧库迁移
  services/         scan/export/find 业务逻辑
  proxy/            代理池、Clash 构建、代理预检
```
