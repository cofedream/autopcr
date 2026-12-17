import asyncio
import json
import os
import shutil
import sys
import tempfile
import zipfile

# 默认从你自己的前端仓库读取 release；可用环境变量 AUTOPCR_WEB_REPO=owner/repo 覆盖
DEFAULT_REPO = os.environ.get("AUTOPCR_WEB_REPO", "cofedream/AutoPCR_Web")

path = os.path.dirname(os.path.abspath(__file__))
WEB_PATH = os.path.join(path, "autopcr", "http_server", "ClientApp")
VERSION_PATH = os.path.join(path, "autopcr", "http_server", "client_version")


async def get_latest_release_info(repo):
    import aiohttp

    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers) as response:
            if response.ok:
                release_info = await response.json()
                tag_name = release_info["tag_name"]
                assets = release_info["assets"]
                asset_download_urls = [
                    asset["browser_download_url"]
                    for asset in assets
                    if asset["name"].endswith(".zip")
                ]
                return tag_name, asset_download_urls
            elif response.status == 404:
                print(f"仓库 {repo} 还没有 published release（HTTP 404）")
                return None, None
            else:
                print(response.status)
                print(await response.text())
                return None, None


def read_web_version():
    if not os.path.exists(VERSION_PATH):
        return None
    with open(VERSION_PATH, "r", encoding="utf-8") as f:
        return f.read().strip()


def save_version(version):
    os.makedirs(os.path.dirname(VERSION_PATH), exist_ok=True)
    with open(VERSION_PATH, "w", encoding="utf-8") as f:
        f.write(version.strip())


def _replace_web_dir(new_dir):
    """用 new_dir 的内容整体替换 ClientApp（尽量原子，失败时回滚旧目录）。"""
    parent = os.path.dirname(WEB_PATH)
    os.makedirs(parent, exist_ok=True)
    backup = None
    if os.path.exists(WEB_PATH):
        backup = WEB_PATH + f".old.{os.getpid()}"
        if os.path.exists(backup):
            shutil.rmtree(backup)
        os.replace(WEB_PATH, backup)
    try:
        os.replace(new_dir, WEB_PATH)
    except Exception:
        if backup and not os.path.exists(WEB_PATH):
            os.replace(backup, WEB_PATH)
        raise
    if backup:
        shutil.rmtree(backup, ignore_errors=True)


def resolve_local_dist(target):
    """接受 dist 目录，或 AutoPCR_Web 仓库根目录（要求已构建出 dist/index.html）。"""
    target = os.path.abspath(target)
    if not os.path.isdir(target):
        raise FileNotFoundError(f"目录不存在：{target}")
    # 仓库根目录有 package.json（且源码里也有 index.html，不能当成构建产物）
    if os.path.isfile(os.path.join(target, "package.json")):
        dist = os.path.join(target, "dist")
        if os.path.isfile(os.path.join(dist, "index.html")):
            return dist
        raise FileNotFoundError(
            f"{target} 里还没有构建产物 dist/index.html；"
            f"请先在仓库内执行 `pnpm install && pnpm build`（或 npm 等价命令）后重试"
        )
    if os.path.isfile(os.path.join(target, "index.html")):
        return target
    raise FileNotFoundError(f"{target} 既不是 dist 目录也不是 AutoPCR_Web 仓库根目录")


def install_zip(zip_paths):
    if not zip_paths:
        raise ValueError("没有可用的前端 zip")
    parent = os.path.dirname(WEB_PATH)
    os.makedirs(parent, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="autopcr_web_", dir=parent)
    try:
        for filepath in zip_paths:
            if not os.path.isfile(filepath):
                raise FileNotFoundError(f"找不到 zip 文件：{filepath}")
            print(f"Unzipped {filepath}")
            with zipfile.ZipFile(filepath, "r") as zip_ref:
                zip_ref.extractall(tmp_dir)
        content_dir = tmp_dir
        if not os.path.isfile(os.path.join(content_dir, "index.html")):
            # 兼容手动把 dist 目录整个打包（zip 内是 dist/index.html）的情况
            entries = [e for e in os.listdir(tmp_dir) if not e.startswith("__MACOSX")]
            if len(entries) == 1:
                nested = os.path.join(tmp_dir, entries[0])
                if os.path.isdir(nested) and os.path.isfile(os.path.join(nested, "index.html")):
                    content_dir = nested
        if not os.path.isfile(os.path.join(content_dir, "index.html")):
            raise ValueError("zip 解压后根目录没有 index.html，无法作为前端资源")
        _replace_web_dir(content_dir)
    finally:
        if os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
    print(f"Installed web assets -> {WEB_PATH}")


def local_web_version(target):
    """尽量从 AutoPCR_Web/package.json 读版本号（仅作本地缓存标记）。"""
    target = os.path.abspath(target)
    for base in (target, os.path.dirname(target)):
        pkg = os.path.join(base, "package.json")
        if os.path.isfile(pkg):
            try:
                with open(pkg, "r", encoding="utf-8") as f:
                    return json.load(f).get("version")
            except Exception:
                return None
    return None


async def download_assets(asset_download_urls, dest_dir):
    import aiohttp

    ret = []
    async with aiohttp.ClientSession() as session:
        for url in asset_download_urls:
            async with session.get(url) as response:
                if response.status == 200:
                    filename = url.split("/")[-1]
                    if not filename.endswith(".zip"):
                        filename += ".zip"
                    filepath = os.path.join(dest_dir, filename)
                    print(f"Downloading {filename} -> {filepath}")
                    with open(filepath, "wb") as f:
                        while True:
                            chunk = await response.content.read(1024)
                            if not chunk:
                                break
                            f.write(chunk)
                    ret.append(filepath)
                else:
                    print(f"Failed to download {url}")
                    raise Exception(f"Failed to download {url}")
    return ret


async def do_download(repo):
    latest_release_tag, asset_download_urls = await get_latest_release_info(repo)
    if not latest_release_tag or not asset_download_urls:
        print(
            f"无法从 {repo} 获取 release 前端资源。\n"
            f"可选做法：\n"
            f"  1) 在 AutoPCR_Web 仓库推送 tag（例如 git tag 1.9.0 && git push origin 1.9.0）触发 release 工作流，"
            f"产出 web.zip 后用本脚本下载；\n"
            f"  2) 本地已构建好前端时直接指定目录：python3 _download_web.py /path/to/AutoPCR_Web\n"
            f"  3) 或用环境变量 AUTOPCR_WEB_REPO=owner/repo 指定有 release 的仓库。"
        )
        raise SystemExit(1)

    print(f"Latest release tag: {latest_release_tag}")
    if read_web_version() == latest_release_tag:
        print("Already up to date")
        return

    tmp_dir = tempfile.mkdtemp(prefix="autopcr_web_dl_", dir=path)
    try:
        filepaths = await download_assets(asset_download_urls, tmp_dir)
        install_zip(filepaths)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    save_version(latest_release_tag)


def is_repo_spec(value):
    if os.path.exists(value):
        return False
    parts = value.split("/")
    return len(parts) == 2 and all(p.strip() for p in parts) and not value.startswith(".")


async def main(targets):
    if not targets:
        await do_download(DEFAULT_REPO)
        return

    if len(targets) == 1 and os.path.isdir(targets[0]):
        target = targets[0]
        dist = resolve_local_dist(target)
        parent = os.path.dirname(WEB_PATH)
        os.makedirs(parent, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix="autopcr_web_", dir=parent)
        try:
            shutil.rmtree(tmp_dir)
            shutil.copytree(dist, tmp_dir)
            _replace_web_dir(tmp_dir)
            tmp_dir = None
        finally:
            if tmp_dir and os.path.isdir(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)
        version = local_web_version(target)
        save_version(version or "local")
        print(f"Installed local web assets from {dist} (version={version or 'local'})")
        return

    if len(targets) == 1 and is_repo_spec(targets[0]):
        await do_download(targets[0])
        return

    if all(os.path.isfile(t) for t in targets):
        install_zip(targets)
        return

    raise SystemExit(
        "用法：\n"
        "  python3 _download_web.py                     # 从默认仓库 release 下载\n"
        "  python3 _download_web.py owner/repo          # 从指定 GitHub 仓库 release 下载\n"
        "  python3 _download_web.py /path/to/web.zip    # 安装本地 zip（可传多个）\n"
        "  python3 _download_web.py /path/to/AutoPCR_Web  # 安装本地仓库已构建的 dist/"
    )


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
