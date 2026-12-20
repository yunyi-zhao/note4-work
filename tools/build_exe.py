"""打 Windows 安装程序：dist/NOTE4MobileSetup-<固件版本>.exe（一个文件，装的时候不用联网）。

  server\\.venv\\Scripts\\python tools\\build_exe.py

先用 release.py bundle 把编译好的通用固件放进 server/bundled_firmware。做法：
1. 把 uv 管理的独立 Python 3.12（python-build-standalone，可以整个目录拷走）复制一份，去掉 Tk、头文件、pip、ensurepip；
   用 uv 把 requirements-lock.txt（requirements-server.txt 展开后带 SHA-256 的完整清单）装进它的 site-packages
   （Windows x64 的轮子）。改了 requirements-server.txt 要重新生成：
   uv pip compile server/requirements-server.txt --universal --generate-hashes --python-version 3.12 --no-header -o server/requirements-lock.txt
2. 加上 server 代码（package.py 里的文件清单，含固件），打成 payload.zip。
3. 用 Windows 自带的 IExpress 把 payload.zip + setup.ps1（installer/exe/）包成自解压 exe，解压后运行 setup.ps1。
   IExpress 不认中文路径，所以在 C:\\dev\\note4\\mobile-exe 里打包，最后复制到 dist/。

exe 没有代码签名：从网上下载的话 Windows 会提示“已保护你的电脑”，点“更多信息 → 仍要运行”。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package as pk  # noqa: E402

BUILD = Path(r"C:\dev\note4\mobile-exe")
EXE_TEMPLATES = pk.INSTALLER / "exe"
UV = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv.exe")
PYTHON_VERSION = "3.12"
# 独立 Python 里服务器用不上的部分
DROP = ["tcl", "include", "libs", "Scripts", "Lib/tkinter", "Lib/idlelib", "Lib/turtledemo", "Lib/ensurepip",
        "Lib/site-packages", "DLLs/_tkinter.pyd", "DLLs/tcl86t.dll", "DLLs/tk86t.dll"]


def run(args: list[str], **kw) -> str:
    r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)
    if r.returncode != 0:
        raise SystemExit(f"失败：{' '.join(map(str, args))}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r.stdout


def standalone_python() -> Path:
    out = run([UV, "python", "find", "--managed-python", PYTHON_VERSION]).strip()
    root = Path(out).parent
    if not (root / "pythonw.exe").is_file():
        raise SystemExit(f"{root} 不是独立 Python（先运行 uv python install {PYTHON_VERSION}）")
    return root


def build() -> Path:
    fw = pk.bundled_firmware()
    if fw is None:
        raise SystemExit("server/bundled_firmware 里没有固件：先运行 tools\\release.py bundle")
    version = pk.check_firmware(fw.read_bytes())
    files = list(pk.server_files())
    bad = pk.leak_check([src for src, _ in files] + [EXE_TEMPLATES / "setup.ps1", EXE_TEMPLATES / "uninstall.ps1"])
    if bad:
        raise SystemExit("不能打包：\n  " + "\n  ".join(bad))
    if BUILD.exists():
        shutil.rmtree(BUILD)
    payload = BUILD / "payload"
    stage = BUILD / "stage"
    stage.mkdir(parents=True)

    print("复制 Python …")
    py_dst = payload / "python"
    shutil.copytree(standalone_python(), py_dst, ignore=shutil.ignore_patterns("__pycache__"))
    for rel in DROP:
        p = py_dst / rel
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
    (py_dst / "Lib" / "EXTERNALLY-MANAGED").unlink(missing_ok=True)
    site = py_dst / "Lib" / "site-packages"
    site.mkdir()

    print("安装依赖 …")
    # 按 requirements-lock.txt 装：间接依赖也定死版本，每个包都核对 SHA-256
    run([UV, "pip", "install", "--python", str(py_dst / "python.exe"), "--target", str(site),
         "--require-hashes", "-r", str(pk.SERVER / "requirements-lock.txt")])
    for d in list(site.rglob("__pycache__")):
        shutil.rmtree(d, ignore_errors=True)

    print("复制程序 …")
    srv = payload / "server"
    for src, rel in files:
        (srv / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, srv / rel)
    shutil.copy2(EXE_TEMPLATES / "uninstall.ps1", payload / "uninstall.ps1")
    _add_bom(payload / "uninstall.ps1")
    (payload / "version.txt").write_text(version, encoding="ascii")

    print("打包 payload.zip …")
    with zipfile.ZipFile(stage / "payload.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(payload.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(payload).as_posix())
    shutil.copy2(EXE_TEMPLATES / "setup.ps1", stage / "setup.ps1")
    _add_bom(stage / "setup.ps1")
    (stage / "setup.cmd").write_text(
        "@echo off\r\n"
        "powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%~dp0setup.ps1\" %*\r\n"
        "echo.\r\npause\r\n", encoding="ascii")

    exe = BUILD / f"NOTE4MobileSetup-{version}.exe"
    sed = BUILD / "setup.sed"
    sed.write_text(_sed(exe, stage), encoding="ascii")
    print("IExpress …")
    subprocess.run(["iexpress.exe", "/N", "/Q", str(sed)], check=False)
    for _ in range(600):  # iexpress 有时先返回，exe 稍后才写完
        if exe.is_file() and not (BUILD / "~setup.DDF").exists():
            break
        time.sleep(0.5)
    if not exe.is_file():
        raise SystemExit("IExpress 没有生成 exe")
    pk.DIST.mkdir(parents=True, exist_ok=True)
    out = pk.DIST / exe.name
    shutil.copy2(exe, out)
    return out


def _add_bom(path: Path) -> None:
    """Windows PowerShell 5.1 不认没有 BOM 的 UTF-8 脚本（中文会乱）；换行也换成 CRLF。"""
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    path.write_bytes(b"\xef\xbb\xbf" + data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))


def _sed(exe: Path, stage: Path) -> str:
    files = ["payload.zip", "setup.ps1", "setup.cmd"]
    lines = [
        "[Version]", "Class=IEXPRESS", "SEDVersion=3",
        # ShowInstallProgramWindow：0 = 正常显示（1 是隐藏：setup.ps1 要在控制台里问数据文件夹，看不见就一直卡着）
        "[Options]", "PackagePurpose=InstallApp", "ShowInstallProgramWindow=0", "HideExtractAnimation=0",
        "UseLongFileName=1", "InsideCompressed=0", "CAB_FixedSize=0", "CAB_ResvCodeSigning=0", "RebootMode=N",
        "InstallPrompt=%InstallPrompt%", "DisplayLicense=%DisplayLicense%", "FinishMessage=%FinishMessage%",
        "TargetName=%TargetName%", "FriendlyName=%FriendlyName%", "AppLaunched=%AppLaunched%",
        "PostInstallCmd=%PostInstallCmd%", "AdminQuietInstCmd=%AdminQuietInstCmd%",
        "UserQuietInstCmd=%UserQuietInstCmd%", "SourceFiles=SourceFiles",
        "[Strings]", "InstallPrompt=", "DisplayLicense=", "FinishMessage=",
        # 直接写 setup.cmd（wextract 自己用 cmd 跑它）。写成 “cmd.exe /c setup.cmd” 的话，新版 Windows 的
        # wextract 解压完什么都不运行、退出码还是 0（2026-12 在 Windows 11 26300 上实测；直接 .cmd 或 powershell.exe 可以）
        f"TargetName={exe}", "FriendlyName=NOTE4 Mobile Setup", "AppLaunched=setup.cmd",
        "PostInstallCmd=<None>", "AdminQuietInstCmd=", "UserQuietInstCmd=",
        *[f'FILE{i}="{f}"' for i, f in enumerate(files)],
        "[SourceFiles]", f"SourceFiles0={stage}\\",
        "[SourceFiles0]", *[f"%FILE{i}%=" for i in range(len(files))],
    ]
    return "\r\n".join(lines) + "\r\n"


def main() -> int:
    if os.name != "nt":
        print("只能在 Windows 上打 exe", file=sys.stderr)
        return 1
    out = build()
    print(f"{out}  ({out.stat().st_size / 1048576:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
