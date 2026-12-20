"""NOTE4 移动工作助手的发布工具（note4-mobile 和 note4-work 同步发布）。

  python tools/release.py check                 # 泄露检查：仓库里的文件
  python tools/release.py bundle [--firmware X] # 把编译好的通用固件放进 server/bundled_firmware（要提交进仓库，Ubuntu 安装用）
  python tools/release.py exe                   # 打 Windows 安装程序 → dist/（同 tools/build_exe.py）
  python tools/release.py publish [--notes ...] # 核对两个 main → 同时发布一份安装包

推送和发 Release 是对外的操作：等用户说了再运行 publish。提交说明里不加 Claude 的共同作者行（publish 会检查）。
两个仓库都是公开仓库。先同步两个 main，再执行 publish。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package as pk  # noqa: E402

REPOS = ("yunyi-zhao/note4-mobile", "yunyi-zhao/note4-work")
EXE_NAME = "NOTE4MobileSetup.exe"
STAGE = Path(r"C:\dev\note4\mobile-exe") / "release"


def run(args: list[str], check_rc: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check_rc and r.returncode != 0:
        raise SystemExit(f"失败：{' '.join(args)}\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    return r


def git(*args: str, check_rc: bool = True) -> subprocess.CompletedProcess:
    return run(["git", "-C", str(pk.REPO), *args], check_rc)


def check() -> None:
    bad = pk.leak_check(pk.repo_files())
    if bad:
        raise SystemExit("不能发出去：\n  " + "\n  ".join(bad))
    print(f"泄露检查通过（{len(pk.repo_files())} 个文件）")


def bundle(fw_path: Path) -> str:
    if not fw_path.is_file():
        raise SystemExit(f"找不到固件 {fw_path}：先运行 tools\\build_firmware.ps1")
    data = fw_path.read_bytes()
    version = pk.check_firmware(data)
    pk.BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
    for old in pk.BUNDLE_DIR.glob("*.bin"):
        old.unlink()
    (pk.BUNDLE_DIR / f"note4-mobile-{version}.bin").write_bytes(data)
    print(f"固件 {version} → {pk.BUNDLE_DIR}")
    return version


def _newest_source() -> float:
    paths = [src for src, _ in pk.server_files()] + list((pk.INSTALLER / "exe").iterdir())
    paths += [pk.SERVER / "requirements-lock.txt", pk.REPO / "tools" / "build_exe.py"]
    return max(p.stat().st_mtime for p in paths)


def ensure_exe() -> Path:
    fw = pk.bundled_firmware()
    if fw is None:
        raise SystemExit("server/bundled_firmware 里没有固件：先运行 tools\\release.py bundle")
    version = pk.check_firmware(fw.read_bytes())
    exe = pk.DIST / f"NOTE4MobileSetup-{version}.exe"
    if not exe.is_file() or exe.stat().st_mtime < _newest_source():
        print("代码比安装程序新，重新打 exe …")
        import build_exe

        exe = build_exe.build()
    return exe


def _trailer_free() -> None:
    log = git("log", "--format=%B", "main").stdout
    if re.search(r"(?im)^\s*(co-authored-by:\s*claude|claude-session:)", log):
        raise SystemExit("提交说明里有 Claude 的共同作者 / 会话行：先改掉（GitHub 会把它列进贡献者）")


def publish(notes: str, installer: Path | None = None) -> None:
    """只对两个 main 已经指向同一源码树的版本发布，安装包只构建一次。"""
    if git("status", "--porcelain").stdout.strip():
        raise SystemExit("还有没提交的改动：先提交")
    check()
    _trailer_free()
    local_tree = git("rev-parse", "HEAD^{tree}").stdout.strip()
    heads = {}
    for repo in REPOS:
        result = run(["gh", "api", f"repos/{repo}/commits/main", "--jq", "[.sha,.commit.tree.sha] | @tsv"])
        head, tree = result.stdout.split()
        if tree != local_tree:
            raise SystemExit(f"{repo} 的 main 与本地源码不同，请先同步两个仓库")
        heads[repo] = head
    if installer is None:
        exe = ensure_exe()
        STAGE.mkdir(parents=True, exist_ok=True)
        installer = STAGE / EXE_NAME
        shutil.copy2(exe, installer)
    if installer.name != EXE_NAME or installer.stat().st_mtime < _newest_source():
        raise SystemExit("请重新构建 NOTE4MobileSetup.exe")
    version = pk.check_firmware(pk.bundled_firmware().read_bytes())
    tag = time.strftime("v%Y.%m.%d-%H%M")
    digest = hashlib.sha256(installer.read_bytes()).hexdigest()
    body = (f"**Windows** 下载 `{EXE_NAME}`。离线安装包自带 Python，未做 Windows 代码签名。\n\n"
            "**Ubuntu** 从任一仓库获取源码后执行 `./install.sh`。两个系统使用同一数据文件夹。\n\n"
            f"安装包 SHA-256 为 `{digest}`。\n\n"
            f"内含移动固件 `{version}`。仅已知移动固件接收自动更新，旧工作固件不会自动切换。")
    if notes:
        body = notes.strip() + "\n\n" + body
    # 两份草稿都完成上传并核对 SHA-256 后，才将它们设为最新版。
    print(f"准备发布 {tag} / {digest}", flush=True)
    for repo, head in heads.items():
        run(["gh", "release", "create", tag, str(installer), "--repo", repo, "--target", head, "--draft",
             "--title", f"NOTE4 移动工作助手 {tag[1:]}", "--notes", body])
        info = json.loads(run(["gh", "release", "view", tag, "--repo", repo, "--json",
                               "databaseId,isDraft,targetCommitish"]).stdout)
        assets = json.loads(run(["gh", "api", f"repos/{repo}/releases/{info['databaseId']}/assets"]).stdout)
        if (not info["isDraft"] or info["targetCommitish"] != head or len(assets) != 1
                or assets[0]["name"] != EXE_NAME or assets[0].get("digest") != "sha256:" + digest):
            raise SystemExit(f"{repo} 发布草稿未通过一致性检查")
        print(f"{repo} 草稿校验通过", flush=True)
    for repo in heads:
        run(["gh", "release", "edit", tag, "--repo", repo, "--draft=false", "--latest"])
        print(f"已发布 https://github.com/{repo}/releases/tag/{tag}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("check", "bundle", "exe", "publish"))
    ap.add_argument("--installer", type=Path, help="已在本地解包核验的 NOTE4MobileSetup.exe")
    ap.add_argument("--firmware", type=Path, default=pk.DEFAULT_FW)
    ap.add_argument("--notes", default="", help="Release 说明（写在最前面）")
    args = ap.parse_args()
    if args.action == "check":
        check()
    elif args.action == "bundle":
        bundle(args.firmware)
    elif args.action == "exe":
        print(ensure_exe())
    else:
        publish(args.notes, args.installer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
