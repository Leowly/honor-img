"""恢复最新一轮扫描产出的 db（Actions artifact），避免每轮都从仓库里那份旧库起跑。

CI 里 db 只作为 artifact 上传、不提交仓库，所以“已扫过哪些 ID”的状态必须靠这个脚本接续：
  - 找到最新的 honor-db-<run_id> artifact（未过期）
  - 与仓库根目录 honor_firmwares.db 的最后提交时间比较，取更新的那份
  - 下载并解压出 honor_firmwares.db
没有 artifact、也没有仓库 db 时，回落到 web/seed_db.py 从 packages.json 自举。

用法：GITHUB_TOKEN=... python3 web/prepare_db.py
"""
import io
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
import zipfile

TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
REPO = os.environ.get("GITHUB_REPOSITORY") or "lovelisy/honor-img"
API = "https://api.github.com"
DB = "honor_firmwares.db"


def api(path):
    req = urllib.request.Request(API + path, headers={
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/vnd.github+json",
        "User-Agent": "honor-img-ci",
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def db_commit_time():
    """仓库根目录 db 最后一次被提交的时间（ISO8601），没有则返回空串。"""
    if not os.path.exists(DB):
        return ""
    try:
        rows = api(f"/repos/{REPO}/commits?path={DB}&per_page=1")
        return rows[0]["commit"]["committer"]["date"] if rows else ""
    except Exception:
        return ""


def newest_artifact():
    try:
        data = api(f"/repos/{REPO}/actions/artifacts?per_page=100")
    except Exception as e:
        print(f"查询 artifact 失败：{e}")
        return None
    best = None
    for a in data.get("artifacts", []):
        if a.get("expired") or not a["name"].startswith("honor-db-"):
            continue
        if best is None or a["created_at"] > best["created_at"]:
            best = a
    return best


def download_artifact(a):
    # 用 curl 下载：接口 302 到签名 URL，python 的 urllib 会把 Authorization 一起带过去导致 401
    import subprocess
    import tempfile
    url = f"{API}/repos/{REPO}/actions/artifacts/{a['id']}/zip"
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
        tmp = f.name
    try:
        subprocess.run(["curl", "-sL", "--max-time", "600", "-o", tmp,
                        "-H", f"Authorization: Bearer {TOKEN}", url], check=True)
        blob = open(tmp, "rb").read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            if name.endswith(DB) or name == DB:
                with z.open(name) as src, open(DB + ".new", "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(DB + ".new", DB)
                return True
    return False


def main():
    commit_time = db_commit_time()
    had_db = os.path.exists(DB)
    art = newest_artifact()

    if art and (not had_db or not commit_time or art["created_at"] > commit_time):
        print(f"恢复 {art['name']}（{art['created_at']}，{art['size_in_bytes'] / 1048576:.1f} MB）")
        try:
            if download_artifact(art):
                print("db 已替换为最新 artifact")
            else:
                print("artifact 里没有 honor_firmwares.db，保留仓库里的 db")
        except Exception as e:
            print(f"下载 artifact 失败，保留现有 db：{e}")
    elif had_db:
        print(f"仓库里的 db 更新（{commit_time}），直接使用，不拉 artifact")
    else:
        print("没有 db 也没有 artifact，走 seed_db 自举")

    if not os.path.exists(DB):
        os.system(f"{sys.executable} web/seed_db.py")

    try:
        import sqlite3
        c = sqlite3.connect(DB)
        print("packages=%d scanned_ids=%d"
              % (c.execute("select count(*) from packages").fetchone()[0],
                 c.execute("select count(*) from scanned_ids").fetchone()[0]))
    except Exception as e:
        print(f"db 打开失败：{e}")


if __name__ == "__main__":
    main()
