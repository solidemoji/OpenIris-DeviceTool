#!/usr/bin/env python
"""OpenIris 设备工具 —— 一条命令出安装包（PyInstaller onedir + Inno Setup）

用法：
    python tools/build_installer.py               # 构建 exe + 自检 + 生成 .iss + 编安装包
    python tools/build_installer.py --skip-build  # 只重生成 .iss 并编安装包（复用现有 dist）
    python tools/build_installer.py --bump        # 先把 VERSION 末位 +1 再构建
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")
INSTALLER_DIR = os.path.join(TOOLS, "installer")
DIST = os.path.join(ROOT, "dist")
DIST_APP = os.path.join(DIST, "OpenIrisDeviceTool")
DIST_INST = os.path.join(ROOT, "dist_installer")
APP_NAME = "OpenIris 设备工具"
EXE_NAME = "OpenIrisDeviceTool.exe"
APP_ID = "{{98f6b512-69e3-4c60-9ae6-32e24fa5ffcf}}"

ISCC_CANDIDATES = [
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"),
    r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    r"C:\Program Files\Inno Setup 6\ISCC.exe",
    r"D:\Program Files (x86)\Inno Setup 6\ISCC.exe",
]

ISS_TMPL = r"""; OpenIris 设备工具 安装包（本文件由 tools/build_installer.py 自动生成 ⇒ 别手改）
#define AppName "OpenIris 设备工具"
#define AppVersion "@VER@"
#define AppExe "OpenIrisDeviceTool.exe"

[Setup]
AppId=@APPID@
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
VersionInfoVersion=@VERNUM@
DefaultDirName={localappdata}\Programs\OpenIrisDeviceTool
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=@OUTDIR@
OutputBaseFilename=OpenIrisDeviceTool_Setup_@VER@
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName} {#AppVersion}
UninstallDisplayIcon={app}\{#AppExe}
SetupIconFile=@ICON@
CloseApplications=yes
RestartApplications=no

[Files]
Source: "@DISTAPP@\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autodesktop}\OpenIris 设备工具"; Filename: "{app}\{#AppExe}"
Name: "{group}\OpenIris 设备工具"; Filename: "{app}\{#AppExe}"

[Run]
Filename: "{app}\{#AppExe}"; Description: "启动 OpenIris 设备工具"; Flags: nowait postinstall skipifsilent
"""


def read_version() -> str:
    with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
        return f.read().strip()


def bump_version(ver: str) -> str:
    parts = ver.split(".")
    parts[-1] = str(int(re.sub(r"\D.*", "", parts[-1]) or 0) + 1)
    return ".".join(parts)


def kill_running() -> None:
    """在跑的本程序会锁住 dist 里的文件 ⇒ 先按镜像名结束（只针对我们自己的 exe）。"""
    subprocess.run(["taskkill", "/F", "/IM", EXE_NAME], capture_output=True)


def write_version_info(ver: str) -> str:
    os.makedirs(INSTALLER_DIR, exist_ok=True)
    nums = [int(x) for x in re.findall(r"\d+", ver)[:4]]
    while len(nums) < 4:
        nums.append(0)
    t = tuple(nums)
    text = (
        "VSVersionInfo(\n"
        f"  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0, OS=0x40004, "
        "fileType=0x1, subtype=0x0, date=(0, 0)),\n"
        "  kids=[\n"
        "    StringFileInfo([StringTable('040904B0', [\n"
        "      StringStruct('CompanyName', 'PPFT'),\n"
        "      StringStruct('FileDescription', 'OpenIris Device Tool'),\n"
        f"      StringStruct('FileVersion', '{ver}'),\n"
        "      StringStruct('InternalName', 'OpenIrisDeviceTool'),\n"
        "      StringStruct('OriginalFilename', 'OpenIrisDeviceTool.exe'),\n"
        "      StringStruct('ProductName', 'OpenIris Device Tool'),\n"
        f"      StringStruct('ProductVersion', '{ver}'),\n"
        "    ])]),\n"
        "    VarFileInfo([VarStruct('Translation', [1033, 1200])]),\n"
        "  ]\n"
        ")\n"
    )
    path = os.path.join(INSTALLER_DIR, "version_info.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def run_or_die(cmd, *, env=None, timeout=600, tail=25):
    print("$", " ".join(str(c) for c in cmd), flush=True)
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    if r.returncode != 0:
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip().splitlines()
        print("\n".join(out[-tail:]))
        raise SystemExit(f"[FAIL] rc={r.returncode}: {' '.join(str(c) for c in cmd)}")
    return r


def dir_size_mb(path: str) -> float:
    total = 0
    for base, _dirs, files in os.walk(path):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(base, n))
            except OSError:
                pass
    return total / 1048576.0


def build_exe(ver: str) -> str:
    kill_running()
    write_version_info(ver)
    if os.path.isdir(DIST):
        shutil.rmtree(DIST, ignore_errors=True)
    env = dict(os.environ, OIDT_ROOT=ROOT)
    spec = os.path.join(ROOT, "OpenIrisDeviceTool.spec")
    run_or_die([sys.executable, "-m", "PyInstaller", spec, "--noconfirm", "--clean",
                "--distpath", DIST, "--workpath", os.path.join(ROOT, "build_inst")], env=env, timeout=900)

    exe = os.path.join(DIST_APP, EXE_NAME)
    if not os.path.isfile(exe):
        raise SystemExit(f"[FAIL] exe 没生成: {exe}")
    internal = os.path.join(DIST_APP, "_internal")
    if not os.path.isdir(internal):
        raise SystemExit("[FAIL] 缺 _internal（onedir 布局异常）")
    if not os.path.isdir(os.path.join(internal, "customtkinter")):
        raise SystemExit("[FAIL] 包里缺 customtkinter 资源（界面主题会丢）")
    if not os.path.isdir(os.path.join(internal, "esptool")):
        raise SystemExit("[FAIL] 包里缺 esptool（刷写不可用）")

    # 冻结版自检 1：esptool 工人模式（真跑一次 `--esptool version`，stdout 必须经管道回来）
    r = subprocess.run([exe, "--esptool", "version"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    got = (r.stdout or "") + (r.stderr or "")
    print(f"[selfcheck] --esptool version rc={r.returncode} out={got.strip()[:120]!r}")
    if r.returncode != 0 or "esptool" not in got.lower():
        raise SystemExit("[FAIL] 冻结版 --esptool 不可用（刷写会失败）")

    # 冻结版自检 2：界面能构建并自动退出
    r = subprocess.run([exe, "--smoke"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    print(f"[selfcheck] --smoke rc={r.returncode}")
    if r.returncode != 0:
        print(((r.stdout or "") + (r.stderr or ""))[-1500:])
        raise SystemExit("[FAIL] 冻结版 --smoke 退出码非 0")

    print(f"[exe] {exe}  ({dir_size_mb(DIST_APP):.1f} MB)")
    return exe


def write_iss(ver: str) -> str:
    os.makedirs(INSTALLER_DIR, exist_ok=True)
    os.makedirs(DIST_INST, exist_ok=True)
    nums = [int(x) for x in re.findall(r"\d+", ver)[:4]]
    while len(nums) < 4:
        nums.append(0)
    vernum = ".".join(str(n) for n in nums)
    s = (ISS_TMPL
         .replace("@VER@", ver)
         .replace("@VERNUM@", vernum)
         .replace("@APPID@", APP_ID)
         .replace("@OUTDIR@", DIST_INST)
         .replace("@DISTAPP@", DIST_APP)
         .replace("@ICON@", os.path.join(ROOT, "assets", "OpenIrisDeviceTool.ico")))
    path = os.path.join(INSTALLER_DIR, "OpenIrisDeviceTool.iss")
    with open(path, "w", encoding="utf-8-sig", newline="\n") as f:
        f.write(s)
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-build", action="store_true", help="复用现有 dist，只生成 .iss 并编译安装包")
    ap.add_argument("--bump", action="store_true", help="先把 VERSION 末位 +1")
    args = ap.parse_args()

    ver = read_version()
    if args.bump:
        ver = bump_version(ver)
        with open(os.path.join(ROOT, "VERSION"), "w", encoding="utf-8", newline="\n") as f:
            f.write(ver + "\n")
        print(f"[version] bumped -> {ver}")

    iscc = next((p for p in ISCC_CANDIDATES if os.path.isfile(p)), None)
    if not iscc:
        raise SystemExit("[FAIL] 没找到 Inno Setup 编译器 ISCC.exe")

    if not args.skip_build:
        build_exe(ver)
    else:
        if not os.path.isfile(os.path.join(DIST_APP, EXE_NAME)):
            raise SystemExit(f"[FAIL] --skip-build 但没有现成产物: {DIST_APP}")

    iss = write_iss(ver)
    out = os.path.join(DIST_INST, f"OpenIrisDeviceTool_Setup_{ver}.exe")
    if os.path.isfile(out):
        try:
            os.remove(out)
        except OSError as e:
            raise SystemExit(f"[FAIL] 旧安装包被占用，删不掉：{e}")

    r = run_or_die([iscc, iss], timeout=600)
    if not os.path.isfile(out):
        raise SystemExit(f"[FAIL] 安装包没生成: {out}")
    print(f"[installer] {out}  ({os.path.getsize(out) / 1048576.0:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
