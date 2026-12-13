"""通过 adb 读取本机信息，反查出对应的全量包。

用法：
    honor-adb                     # 自动读第一台设备，联网取 packages.json
    honor-adb --serial ABC123     # 指定设备
    honor-adb --packages ./packages.json --kernel ./versionID-kernel.json   # 全离线
    honor-adb --json              # 输出机器可读结果

只依赖 adb 命令本身和标准库，不需要额外安装包。
"""
import argparse
import json
import re
import subprocess
import sys
import urllib.request

PKG_URL = "https://lovelisy.github.io/honor-img/packages.json"
KERNEL_URL = "https://lovelisy.github.io/honor-img/versionID-kernel.json"

# 读取设备信息的 prop 列表：(prop 名, 中文标签)
PROPS = [
    ("ro.product.marketname", "机型名"),
    ("ro.product.model", "型号"),
    ("ro.product.name", "产品名"),
    ("ro.product.device", "设备代号"),
    ("ro.build.product", "构建产品"),
    ("ro.board.platform", "平台"),
    ("ro.build.version.magic", "MagicOS 版本"),
    ("ro.build.version.incremental", "版本号"),
    ("ro.build.display.id", "显示版本"),
    ("ro.build.version.release", "Android 版本"),
    ("ro.build.version.sdk", "SDK"),
    ("ro.build.version.security_patch", "安全补丁"),
    ("ro.boot.hardware", "硬件"),
]


def adb(serial, *args, timeout=15):
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise SystemExit("找不到 adb，请先安装 android-tools / platform-tools")
    except subprocess.TimeoutExpired:
        raise SystemExit("adb 命令超时，检查设备是否卡住或未授权")
    if p.returncode != 0:
        msg = (p.stderr or p.stdout).strip()
        raise SystemExit(f"adb 执行失败：{msg}")
    return p.stdout.strip()


def pick_serial(explicit):
    if explicit:
        return explicit
    out = adb(None, "devices")
    devices = [ln.split("\t")[0] for ln in out.splitlines()[1:] if ln.strip().endswith("device")]
    if not devices:
        raise SystemExit("没有已授权的设备：先 `adb devices` 确认，并在手机上点“允许调试”")
    if len(devices) > 1:
        print(f"检测到多台设备，默认用 {devices[0]}（可用 --serial 指定）：{', '.join(devices)}", file=sys.stderr)
    return devices[0]


def read_props(serial):
    info = {}
    for prop, label in PROPS:
        try:
            val = adb(serial, "shell", "getprop", prop)
        except SystemExit:
            val = ""
        info[label] = val
        info[prop] = val
    try:
        info["内核版本"] = adb(serial, "shell", "uname", "-r")
    except SystemExit:
        info["内核版本"] = ""
    for key, label in (("ro.product.cpu.abi", "ABI"), ("ro.build.characteristics", "设备类型")):
        try:
            info[label] = info[key] = adb(serial, "shell", "getprop", key)
        except SystemExit:
            info[label] = info[key] = ""
    return info


def load_json(src):
    if isinstance(src, str) and re.match(r"https?://", src):
        req = urllib.request.Request(src, headers={"User-Agent": "honor-adb/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    with open(src, encoding="utf-8") as f:
        return json.load(f)


def clean_version(text):
    """把 `11.0.0.139(SP1C00E120R103P1)` 这类版本号取出主干。"""
    if not text:
        return ""
    m = re.match(r"([0-9]+(?:\.[0-9]+){2,})", text.strip())
    return m.group(1) if m else ""


def device_tokens(info):
    """从若干 prop 里提取可用于匹配包 model 的前缀/全名。"""
    tokens = []
    for key in ("ro.product.model", "ro.product.name", "ro.product.device", "ro.build.product"):
        v = (info.get(key) or "").strip().upper()
        if v:
            tokens.append(v)
    return tokens


def score(pkg, tokens, version):
    model = (pkg.get("model") or "").upper()
    s = 0
    if model and model in tokens:
        s += 60
    else:
        head = model.split("-")[0]
        for t in tokens:
            if head and (t == head or t.split("-")[0] == head):
                s += 45
                break
    if version and clean_version(pkg.get("version")) == version:
        s += 40
    base = (pkg.get("base_version") or "").upper()
    if base:
        for t in tokens:
            if t and t in base:
                s += 10
                break
    return s


def kernel_hits(kernel_json, release):
    if not kernel_json or not release:
        return []
    hits = []
    for row in kernel_json:
        k = row.get("kernel") or ""
        if release and release in k:
            hits.append(row)
    return hits


def human(n):
    if not isinstance(n, (int, float)) or n <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return "-"


def main():
    ap = argparse.ArgumentParser(description="用 adb 读本机信息，反查对应的荣耀全量包")
    ap.add_argument("--serial", help="adb 设备序列号（多设备时指定）")
    ap.add_argument("--packages", default=PKG_URL, help=f"packages.json 路径或 URL（默认 {PKG_URL}）")
    ap.add_argument("--kernel", default=KERNEL_URL, help=f"versionID-kernel.json 路径或 URL（默认 {KERNEL_URL}）")
    ap.add_argument("--top", type=int, default=10, help="最多列出多少个候选包")
    ap.add_argument("--no-kernel", action="store_true", help="不加载 versionID-kernel.json（离线/省流量）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出，便于脚本调用")
    args = ap.parse_args()

    serial = pick_serial(args.serial)
    info = read_props(serial)

    version = clean_version(info.get("ro.build.version.incremental") or info.get("ro.build.version.magic"))
    tokens = device_tokens(info)
    release = (info.get("内核版本") or "").strip()

    try:
        data = load_json(args.packages)
    except Exception as e:
        raise SystemExit(f"读取 packages.json 失败：{e}")
    packages = data["packages"] if isinstance(data, dict) else data

    ranked = sorted(
        ((score(p, tokens, version), p) for p in packages),
        key=lambda x: (x[0], pkg_key(x[1])),
        reverse=True,
    )
    ranked = [(s, p) for s, p in ranked if s > 0][: args.top]

    kjson = None
    if not args.no_kernel:
        try:
            kjson = load_json(args.kernel)
        except Exception:
            kjson = None

    kernel_rows = kernel_hits(kjson, release) if kjson else []
    kernel_by_vid = {}
    if kjson:
        for row in kjson:
            kernel_by_vid.setdefault(row.get("versionID"), row.get("kernel"))

    if args.json:
        print(json.dumps({
            "serial": serial,
            "device": {label: info.get(label, "") for _, label in PROPS}
            | {"内核版本": release},
            "version": version,
            "tokens": tokens,
            "candidates": [{"score": s, **p} for s, p in ranked],
            "kernel_match": kernel_rows,
        }, ensure_ascii=False, indent=2))
        return

    print(f"设备 {serial}")
    for _, label in PROPS:
        if info.get(label):
            print(f"  {label}: {info[label]}")
    if release:
        print(f"  内核版本: {release}")
    print()

    if not ranked:
        print("没匹配到包：可能是新型号/新版本还没被索引到，或 packages.json 太旧。")
    else:
        print(f"匹配到的全量包（按相关度排序，最多 {args.top} 条）：")
        for i, (s, p) in enumerate(ranked, 1):
            mark = "★" if version and clean_version(p.get("version")) == version else " "
            k = kernel_by_vid.get(p.get("version_id")) or ""
            rel = ""
            if k:
                m = re.search(r"Linux version ([^ ]+)", k)
                rel = f" | 内核 {m.group(1)}" if m else ""
            print(f"{mark}{i}. versionID {p.get('version_id')} | {p.get('model')} | {p.get('version')}"
                  f" | {human(p.get('size'))}{rel}")
            print(f"     {p.get('url')}")
        if any(version and clean_version(p.get("version")) == version for _, p in ranked):
            print("\n★ = 与你机器当前版本号完全一致的包（同版本全量包，可直接刷回/提取）")

    if kernel_rows:
        print(f"\n按内核版本 {release} 反查到 {len(kernel_rows)} 条记录：")
        for row in kernel_rows[:10]:
            print(f"  versionID {row.get('versionID')} | {row.get('model')} | {row.get('version')}")
    elif release:
        print(f"\n内核版本 {release} 未命中版本库（该包可能还没被解析到内核信息）。")


def pkg_key(p):
    try:
        return int(p.get("version_id") or 0)
    except (TypeError, ValueError):
        return 0


if __name__ == "__main__":
    main()
