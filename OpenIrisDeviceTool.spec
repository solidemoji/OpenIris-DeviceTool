# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec —— OpenIris 设备工具（onedir / windowed）

由 tools/build_installer.py 调用（它会设置 OIDT_ROOT 并生成 tools/installer/version_info.txt）。
"""
import os

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = os.environ.get("OIDT_ROOT") or os.getcwd()

datas = []
binaries = []
hiddenimports = []
for _m in ("customtkinter", "esptool", "serial"):
    _d, _b, _h = collect_all(_m)
    datas += _d
    binaries += _b
    hiddenimports += _h
hiddenimports += collect_submodules("oi")

_icon = os.path.join(ROOT, "assets", "OpenIrisDeviceTool.ico")
if os.path.isfile(_icon):
    datas.append((_icon, "assets"))

_version_file = os.path.join(ROOT, "tools", "installer", "version_info.txt")
_has_version = os.path.isfile(_version_file)

a = Analysis(
    [os.path.join(ROOT, "app.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OpenIrisDeviceTool",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_icon if os.path.isfile(_icon) else None,
    version=_version_file if _has_version else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="OpenIrisDeviceTool",
)
