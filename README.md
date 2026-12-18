# honor-img

<p align="center">
  <a href="https://lovelisy.github.io/honor-img/">
    <img src="https://lovelisy.github.io/honor-img/stats.svg" alt="已收录全量包统计" width="760">
  </a>
</p>

扫描荣耀 OTA CDN，记录全量包元数据，从 boot 分区提取 Linux 内核版本，导出 JSON 或 boot 镜像。

## 在线站点

<https://lovelisy.github.io/honor-img/> 的数据来自 `packages.json`（4 字段，内核已内联）和 `kernel.json`。两个工作流负责更新和发布：

- `HonorCdnFinder`：`honor-img scan all` 扫描并提取内核，`honor-img export` 导出数据，然后构建发布站点。内置 20 小时门限（`scan-state.json`），一天最多真正扫描一次；fork 仓库的 GitHub 原生 schedule 不会派发，每日由外部 cron 调 `workflow_dispatch` 触发。
- `Kernel index`：`honor-img scan kernel` 补全内核，也可指定单个 versionID 查询。

前端源码在 `gh-pages` 分支的 `web/`（`index.html` + `build.py`），构建前从该分支拉取。`honor_img_index.db` 由 Git LFS 跟踪，工作流之间用 artifact 传递。

## 安装

Python 3.13+ 和 `curl`。

```bash
uv sync
uv run honor-img --help
```

## 用法

```bash
uv run honor-img scan list -s 960000 -r 10                           # 扫描 filelist
uv run honor-img scan all -P .proxy/proxies.txt -r 8 -t 8 --stats    # 扫描全量包并提取内核
uv run honor-img scan kernel                                         # 补全内核
uv run honor-img export                                              # 导出 packages.json
uv run honor-img export kernel                                       # 导出 kernel.json
uv run honor-img export boot 977725                                  # 导出 boot 镜像
uv run honor-img export init_boot 977725                             # 导出 init_boot 镜像
uv run honor-img find kernel 11.0.0.125 ge59d9bc7b81b                # 筛选内核
uv run honor-img find max                                            # 探测最大有效 versionId
```

各子命令的完整参数见 `--help`。

## 配置

默认值开箱可用。需要调整时，把 `honor-img.example.toml` 复制为 `honor-img.toml`（已忽略，勿提交）。

## 数据

- `honor_img_index.db`：SQLite 唯一数据源，Git LFS 跟踪（`git lfs install && git lfs pull`）。`scanned_ids` 只记可信的 200/404；`packages` 只收 `packageType=full`、`packageSolution=base` 且 ≥1GB 的包；`kernel` 三态：`NULL` 未处理、空串失败、非空为版本号
- `packages.json` / `kernel.json`：`honor-img export` 的导出结果
- `scan-state.json`：上次扫描时间，供 20 小时门限判断
- `logs/`、`export/`、`backups/`：本地产物，已忽略

## 开发

```bash
uv run pytest -q
uv run ruff check src tests
```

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
