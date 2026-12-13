# HonorOtaFinder

荣耀官方 CDN（`update-mobile.hihonorcdn.com` / `update.hihonorcdn.com`）全量固件索引、远程单分区提取（无需下载完整 9 GB 压缩包）与内核构建版本检索工具集。

在线站点：<https://lovelisy.github.io/honor-img/>（筛选 / 排序 / 详情 / 直链下载）

两条独立工作流：**HonorCdnFinder**（CDN 扫描，`honor-cdn-finder.yml`）与 **Kernel index**（内核补全，`kernel.yml`），后者由前者在扫描成功后自动触发。

> 依赖说明：所有脚本均只使用 Python 标准库与系统 `curl`，配合 `uv run` 可零依赖直接运行。

---

## 目录结构

```text
honor-img/
├── src/honor_img/
│   ├── crawler.py             # 扫描 versionId 区间，过滤出全量包并写 SQLite 底库与 packages.json
│   ├── kernel_index.py        # 内存提取内核构建字符串，批量/分片维护 versionID-kernel.json
│   ├── adb_device.py          # 用 adb 读 prop + uname 反查设备对应的全量包
│   ├── fetch_boot.py          # HTTP Range 远程单抽 boot.img / init_boot.img
│   ├── find_version_kernel.py # 按系统版本补全内核索引并按内核构建号筛选
│   ├── find_max.py            # 探测当前 CDN 的最高 versionId
│   ├── clash_pool.py          # 可选：Clash 订阅转每节点一个本地端口的 mihomo 配置
│   └── proxy_pool.py          # 可选：代理轮询与代理列表读取
├── web/
│   ├── index.html             # HonorOtaFinder 单文件前端（筛选 / 排序 / 详情 / 直链下载）
│   ├── build.py               # 由 db 与 json 生成 site/ 静态站点
│   ├── prepare_db.py          # 从上一轮 honor-db-* artifact 恢复数据库状态
│   ├── seed_db.py             # 无 db 时从 packages.json 重建最小底库
│   └── merge_kernel.py        # 合并多分片内核结果，按 versionID 取并集
├── .github/workflows/
│   ├── honor-cdn-finder.yml   # 「HonorCdnFinder」：CDN 扫描 → 建站 → 提交索引 → 上传 db artifact → 触发内核
│   └── kernel.yml             # 「Kernel index」：4 分片补全内核 → merge 发布
├── honor_firmwares.db         # SQLite 底库（packages 表 + scanned_ids 探测记录，含断点续传）
├── packages.json              # 干净全量主包列表（按构建去重）
├── versionID-kernel.json      # versionID → 内核版本索引
├── blocked.json               # 3 轮重试仍失败的 versionId，下一轮优先补扫
└── site/                      # build.py 产物，发布到 gh-pages
```

---

## 1. `crawler.py` —— 全量包扫描与建库

以指定 `versionId` 为起点默认向下（`-1` 方向）扫描 `filelist.xml`，自动过滤增量包与杂项小文件，仅保留全量系统主包（`packageType == full` 且 `packageSolution == base`），通过 HTTP `Range` 读取 ZIP 尾部的 `VERSION.mbn` 与 `SOFTWARE_VER.mbn` 识别机型，支持 SQLite 断点续传；导出 `packages.json` 时按 `model + version + base_version + sha256` 去重，只保留 `version_id`、`model`、`version`、`url`、`payload_offset`、`metadata_size` 六个字段，其余字段只存在数据库中。扫描时每个 `versionId` 独立起线程，所有请求由一个全局限速器按 `--rate` 均匀发射，不瞬间并发；任务按连续在飞窗口运行（最多 `--batch` 个 ID 同时进行），完成一个立即补一个，不再整批等待。日志默认只打印全量包 `[FULL]`；普通 `200`（非 full/base）、`404` 与 `[FULL-SKIP]` 仅在 `DEBUG` 级别显示；HTTP 错误和请求异常重试前两次降为 `DEBUG`，从第 3 次起才用 `WARNING`。

### 支持参数

| 参数 | 类型 / 默认值 | 说明 |
| --- | --- | --- |
| `--start` | `int`，默认 `960000` | 扫描起始 `versionId` |
| `--up-only` | 开关，默认关闭 | 仅向上（`+1` 方向）扫描 |
| `--both` | 开关，默认关闭 | 双向扫描（默认仅向下） |
| `--batch` | `int`，默认 `0` | 最大同时在飞的 `versionId` 数；`0` 表示自动（直连 50，代理池按节点数放大） |
| `--rate` | `float`，默认 `10.0` | 每秒最多发起的 HTTP 请求数；启用代理池后为**每个节点**各自的速率（默认每 0.1s 一个） |
| `--stats` | 开关，默认关闭 | 每秒打印一次最近 1 秒的吞吐：`包/s`、`full包/s`、`404包/s`、`403包/s`，以及当前 UP/DOWN 游标；此模式下不逐条打印 `[FULL]` 和 403 重试/错误日志 |
| `--stop-404` | `int`，默认 `2000` | 单方向连续出现多少个 `404` 后停止该方向扫描 |
| `--recheck-404-days` | `int`，默认 `7` | `404` 记录多少天后允许重查；`200` 记录仍永久跳过 |
| `--export` | `str`，默认 `packages.json` | 导出 JSON 文件路径 |
| `--export-only` | 开关，默认关闭 | 仅从 `honor_firmwares.db` 导出最新 JSON，不执行网络扫描 |
| `--proxy` | 可重复 | HTTP 代理地址，如 `http://127.0.0.1:20100`；默认不使用代理 |
| `--proxy-file` | `str`，可选 | 代理列表文件，每行一个地址（也支持 `名称<TAB>地址`） |
| `--no-proxy-scan` | 开关，默认关闭 | 关闭后 `filelist.xml` 直连，仅 `Range` 走代理 |
| `--proxy-check-existing` | `str`，默认 `970903,977725,977147` | 预检要求全部返回 `200` 且 XML 完整的已知存在 `versionId`，逗号分隔 |
| `--proxy-check-missing` | `str`，默认 `970904,970906` | 预检要求全部返回可信 `404`（`NoSuchKey` 或正常 nginx 404）的已知不存在 `versionId`，逗号分隔 |
| `--no-proxy-check` | 开关，默认关闭 | 跳过代理池启动预检 |
| `--host` | `str`，可选 | 覆盖 CDN 域名；启用代理池时默认用 `update.hihonorcdn.com` |

### 使用方法

```bash
# 从 960000 开始默认向下扫描（每秒 10 个请求）
uv run src/honor_img/crawler.py

# 仅向上追新，并降低到每秒 4 个请求
uv run src/honor_img/crawler.py --start 960000 --up-only --rate 4

# 仍然双向扫描
uv run src/honor_img/crawler.py --start 960000 --both

# 扫描中途可随时在另一个终端单独导出最新 packages.json
uv run src/honor_img/crawler.py --export-only
```

### 可选：Clash/mihomo 多节点代理池

默认完全直连，不启用任何代理。需要把 `filelist.xml` 和 ZIP `Range` 请求都分摊到多个节点时：

```bash
# 1. 把订阅保存成本地文件（敏感，勿提交；.gitignore 已忽略 .tmp-proxy/）
mkdir -p .tmp-proxy
# 将订阅内容保存为 .tmp-proxy/sub-clash.txt

# 2. 生成每节点一个本地端口的 mihomo 配置，并启动 mihomo
#    --download 会在 .clash-pool/ 下载 linux-amd64-compatible 的 mihomo
uv run src/honor_img/clash_pool.py \
  --sub .tmp-proxy/sub-clash.txt \
  --out-dir .clash-pool --download

# 3. 另开终端运行 crawler；代理列表每行是 名称<TAB>http://127.0.0.1:端口
uv run src/honor_img/crawler.py \
  --proxy-file .clash-pool/proxies.txt --rate 10
```

代理池模式下默认 `filelist.xml` 和 `Range` 都走代理。关键点是 **UA 要分开**：

- 直连 `update-mobile.hihonorcdn.com` 时用 `curl/8.0.0`，不存在的 ID 才会返回 `404`；
- CDN 的 WAF 对 UA 的策略会变：代理 `filelist` 现在优先用 `curl/8.0.0`，若返回 `403` 再自动回退浏览器 UA；`Range` 仍用浏览器 UA。这样不存在的 ID 能拿到真正的 `404 NoSuchKey`，不会被 WAF 的 `403` 误判。

因此代理池模式也能正常使用 `--stop-404`，不会把 403 当成 404。若只想让 `Range` 走代理、`filelist` 直连，加 `--no-proxy-scan`。代理节点均为海外出口，不同节点对 `update.hihonorcdn.com` / `update-mobile.hihonorcdn.com` 的可达性会变：默认走前者，若前者不可用而节点能访问后者，可显式加 `--host update-mobile.hihonorcdn.com`，预检会对该域名重新验证。订阅 token、生成的 `config.yaml`、`proxies.txt` 都属于敏感信息，不要提交到仓库。

为避免把节点抖动误记成“包不存在”：

- 启动预检要求 `--proxy-check-existing` 里的 ID 全部返回 `200` 且 XML 完整，`--proxy-check-missing` 里的 ID 全部返回可信 `404`（`NoSuchKey` 或正常 nginx 404），两项都通过才保留节点；默认多测 3 个存在 ID 和 2 个不存在 ID。
- 代理返回 `404` 时，只要响应体通过可信 404 判断（`NoSuchKey` 或正常 nginx 404）就直接记录，不再逐 ID 换节点复核；`403`、超时、XML 不完整等仍不写 `scanned_ids`，下次会重试。
- `200` 响应必须是完整 XML（含 `packageType/packageSolution` 或 `files/file` 结构），WAF/截断页面不写 `scanned_ids`。
- `404` 记录默认 7 天后允许重查（`--recheck-404-days`），`200` 记录仍永久跳过。

---

## 2. `fetch_boot.py` —— 远程单抽 `boot.img` / 指定分区

利用 `filelist.xml` 中的 `payloadOffset` 和 `metadataSize`，仅通过 HTTP `Range` 拉取目标分区数据块（约 10～40 MB）并按荣耀私有枚举（`8 = replace_xz`）在本地还原为 `.img`，无需下载数 GB 的整包。

### 支持参数

| 参数 | 类型 / 默认值 | 说明 |
| --- | --- | --- |
| `version_id` | 位置参数（必填 `int`） | 目标全量包的 `versionId`，如 `968429` |
| `--part` | `str`，默认 `boot` | 要提取的分区名（如 `boot`、`init_boot`、`vendor_boot`） |
| `--out` | `str`，默认 `<part>_v<id>.img` | 输出镜像文件名 |

### 使用方法

```bash
# 提取 boot.img（默认保存为 boot_v968429.img）
uv run src/honor_img/fetch_boot.py 968429

# 自定义输出文件名
uv run src/honor_img/fetch_boot.py 968429 --out boot.img

# 单独提取 init_boot.img
uv run src/honor_img/fetch_boot.py 968429 --part init_boot
```

---

## 3. `kernel_index.py` —— 内存提取内核版本与批量索引

全程在内存中解析 `boot` 分区与内核构建字符串（不生成 `.img` 或临时文件）。批量模式下会先检查已有的 `versionID-kernel.json`，自动跳过四字段（`versionID`、`kernel`、`model`、`version`）齐全的条目，并对缺失字段自动补全。

### 支持参数

| 参数 | 类型 / 默认值 | 说明 |
| --- | --- | --- |
| `--id` | `int`，可选 | 单查指定 `versionID` 的内核构建信息（不写任何文件） |
| `--packages` | `str`，默认 `packages.json` | 输入的 `packages.json` 路径 |
| `--out` | `str`，默认 `versionID-kernel.json` | 输出的内核索引 JSON 路径 |
| `--rate` | `float`，默认 `1.0` | 每秒启动多少个全量包解析任务（默认每秒 1 个包）；任务内部 HTTP 请求不再额外限速 |

### 使用方法

```bash
# 单查某个 versionID 的内核版本（不生成任何文件）
uv run src/honor_img/kernel_index.py --id 582302

# 批量处理 packages.json，生成或补全 versionID-kernel.json
uv run src/honor_img/kernel_index.py --rate 1
```

> 注意：请勿同时运行 `crawler.py` 与 `kernel_index.py`，共享同一公网 IP 时并发叠加容易触发 CDN `403` 限流。

---

## 4. 快速检索与统计命令

### 按系统版本批量补全内核索引，并筛选指定内核构建

给定系统版本（如 `8.0.0.204`）和内核构建号（如 `ge59d9bc7b81b`），脚本会找出该版本的所有构建，把缺失的内核信息补进 `versionID-kernel.json`，然后打印匹配构建的 `versionID`、完整内核字符串和下载链接。默认把 `8.0.0.204(log)`、`8.0.0.204(SPx)` 等同一版本的变体也算进来；只想精确匹配时加 `--exact`。

```bash
# 位置参数依次为：系统版本、内核构建号（或其中一段）
uv run src/honor_img/find_version_kernel.py 8.0.0.204 ge59d9bc7b81b

# 只匹配精确版本，不包含 (log)/(SPx) 变体
uv run src/honor_img/find_version_kernel.py 8.0.0.204 ge59d9bc7b81b --exact

# 调整任务启动速度和最大并发（默认 4/s、32 个）
uv run src/honor_img/find_version_kernel.py 8.0.0.204 ge59d9bc7b81b --rate 8 --max-active 64
```

### 统计当前已收录的全量包总数与机型分布

```bash
uv run python -c "
import json
rows = json.load(open('packages.json', encoding='utf-8'))
print('全量包总数:', len(rows))
from collections import Counter
for k, v in Counter(r['model'] for r in rows).most_common(20):
    print(f'  {k or \"未识别\"}: {v}')
"
```

### 按内核构建号与编译时间反查 `versionID` 与下载链接

将下面示例中的 `6.1.157-android14-11-gce4c681b9fb2` 和 `Thu Nov 26 09:53:14 UTC 2026` 替换为手机 `uname -a` 里的目标字符串即可：

```bash
uv run python -c "
import json
urls = {r['version_id']: r['url'] for r in json.load(open('packages.json', encoding='utf-8'))}
for r in json.load(open('versionID-kernel.json', encoding='utf-8')):
    k = r.get('kernel') or ''
    if '6.1.157-android14-11-gce4c681b9fb2' in k and 'Thu Nov 26 09:53:14 UTC 2026' in k:
        print(r['versionID'], r['model'], r['version'])
        print('  url:', urls.get(r['versionID'], ''))
"
```

## 5. `adb_device.py` —— 用 adb 反查本机对应的全量包

插上手机（开启 USB 调试、弹窗点“允许”），一条命令就能看到这台机器当前版本对应的全量包，以及同机型的其它候选版本。只依赖 `adb` 命令和标准库。

```bash
# 联网取线上 packages.json，自动选第一台设备
uv run honor-adb

# 多设备时指定序列号；也可以完全离线用本地文件
uv run honor-adb --serial ABC123 --packages ./packages.json --kernel ./versionID-kernel.json

# 机器可读输出，便于脚本/前端调用
uv run honor-adb --json
```

输出内容：

- 设备信息：机型名、型号、产品名、MagicOS 版本、版本号、Android/SDK、安全补丁、内核版本（`uname -r`）
- 候选全量包：按“同型号 + 版本一致”加权排序，`★` 表示与你机器当前版本号完全一致的那一条，直接给出 `versionID`、体积、下载链接
- 内核反查：拿 `uname -r` 去 `versionID-kernel.json` 里匹配，列出同内核的其它 versionID

匹配规则很轻：先把设备 prop（`ro.product.model` / `ro.product.name` / `ro.product.device` / `ro.build.product`）与包的 `model` 做前缀比对，再叠加版本号完全一致的加分，所以 `LYN-AN00` 会命中 `LYN-LGRP7-CHN 9.0.0.235(SP1)` 这类同族包。
