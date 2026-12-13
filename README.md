# honor-img

荣耀官方 CDN（`update-mobile.hihonorcdn.com` / `update.hihonorcdn.com`）全量固件索引、远程单分区提取（无需下载完整 9 GB 压缩包）与内核构建版本检索工具集。

> 依赖说明：所有脚本均只使用 Python 标准库与系统 `curl`，配合 `uv run` 可零依赖直接运行。

---

## 目录结构

```text
honor-img/
├── src/honor_img/
│   ├── crawler.py        # 扫描 versionId 区间，过滤并建立全量包 SQLite 索引与 packages.json
│   ├── fetch_boot.py     # 通过 HTTP Range 远程单抽 boot.img / init_boot.img
│   └── kernel_index.py   # 纯内存提取内核构建字符串，批量维护 versionID-kernel.json
├── honor_firmwares.db    # crawler.py 生成的 SQLite 底库（含断点续传记录）
├── packages.json         # crawler.py 导出的干净全量主包列表
└── versionID-kernel.json # kernel_index.py 生成的内核版本索引
```

---

## 1. `crawler.py` —— 全量包扫描与建库

以指定 `versionId` 为起点默认向下（`-1` 方向）扫描 `filelist.xml`，自动过滤增量包与杂项小文件，仅保留全量系统主包（`packageType == full` 且 `packageSolution == base`），通过 HTTP `Range` 读取 ZIP 尾部的 `VERSION.mbn` 与 `SOFTWARE_VER.mbn` 识别机型，支持 SQLite 断点续传与自动去重。扫描时每个 `versionId` 独立起线程，所有请求由一个全局限速器按 `--rate` 均匀发射，不瞬间并发；任务按连续在飞窗口运行（最多 `--batch` 个 ID 同时进行），完成一个立即补一个，不再整批等待。日志默认只打印全量包 `[FULL]`；普通 `200`（非 full/base）与 `404` 仅在 `DEBUG` 级别显示，其他状态码、重试与异常用 `WARNING`。

### 支持参数

| 参数 | 类型 / 默认值 | 说明 |
| --- | --- | --- |
| `--start` | `int`，默认 `960000` | 扫描起始 `versionId` |
| `--up-only` | 开关，默认关闭 | 仅向上（`+1` 方向）扫描 |
| `--both` | 开关，默认关闭 | 双向扫描（默认仅向下） |
| `--batch` | `int`，默认 `50` | 最大同时在飞的 `versionId` 数（连续窗口，不再整批等待） |
| `--rate` | `float`，默认 `10.0` | 每秒最多发起的 HTTP 请求数，所有 XML/Range 请求共用同一节奏（默认每 0.1s 一个） |
| `--stop-404` | `int`，默认 `2000` | 单方向连续出现多少个 `404` 后停止该方向扫描 |
| `--export` | `str`，默认 `packages.json` | 导出 JSON 文件路径 |
| `--export-only` | 开关，默认关闭 | 仅从 `honor_firmwares.db` 导出最新 JSON，不执行网络扫描 |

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
| `--rate` | `float`，默认 `4.0` | 每秒最多发起几次 HTTP 请求（批量跑建议 `1.5`～`2.0` 防断流） |

### 使用方法

```bash
# 单查某个 versionID 的内核版本（不生成任何文件）
uv run src/honor_img/kernel_index.py --id 582302

# 批量处理 packages.json，生成或补全 versionID-kernel.json
uv run src/honor_img/kernel_index.py --rate 1.5
```

> 注意：请勿同时运行 `crawler.py` 与 `kernel_index.py`，共享同一公网 IP 时并发叠加容易触发 CDN `403` 限流。

---

## 4. 快速检索与统计命令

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
