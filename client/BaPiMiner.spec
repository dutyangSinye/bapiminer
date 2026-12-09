# -*- mode: python ; coding: utf-8 -*-


import os
import ssl

# 防止在标准库 ssl.py 被外部工具打补丁（如 codex-rejected-cas.pem）的环境误打包，
# 否则打包后的 exe 缺少该 pem 文件会在导入 ssl 时直接崩溃。
try:
    with open(ssl.__file__, encoding='utf-8', errors='replace') as _sf:
        if 'codex-rejected-cas' in _sf.read():
            raise SystemExit(
                '错误：当前 Python 的 ssl.py 含 codex-rejected-cas.pem 补丁，打包产物会启动崩溃！\n'
                '请改用纯净 Python 环境（如 minrigs-build2）执行 PyInstaller。'
            )
except OSError:
    pass

from PyInstaller.utils.win32 import versioninfo as vi

_BRAND_ICO = os.path.join(SPECPATH, '..', 'brand', 'export', 'bapiminer.ico')

# exe 属性（资源管理器右键 → 属性 → 详细信息）统一品牌信息
_APP_VERSION = (1, 13, 0, 21)
_VERSION_INFO = vi.VSVersionInfo(
    ffi=vi.FixedFileInfo(
        filevers=_APP_VERSION, prodvers=_APP_VERSION,
        mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
    kids=[
        vi.StringFileInfo([
            vi.StringTable('080404b0', [
                vi.StringStruct('CompanyName', '芯烨 Sinye'),
                vi.StringStruct('FileDescription', '扒皮矿工·矿机端'),
                vi.StringStruct('FileVersion', '1.13.0.21'),
                vi.StringStruct('InternalName', 'BaPiMiner'),
                vi.StringStruct('LegalCopyright', 'Copyright (C) 2026 芯烨 Sinye'),
                vi.StringStruct('OriginalFilename', 'BaPiMiner.exe'),
                vi.StringStruct('ProductName', '扒皮矿工 BaPiMiner'),
                vi.StringStruct('ProductVersion', '1.13.0.21'),
            ])]),
        vi.VarFileInfo([vi.VarStruct('Translation', [2052, 1200])]),
    ])

a = Analysis(
    ['miner_client.py'],
    pathex=[],
    binaries=[],
    datas=[('bapiminer-64.png', '.'), ('bapiminer-256.png', '.'),
           ('web', 'web')],
    hiddenimports=['pystray._win32', 'pystray._util', 'PIL.Image', 'PIL.ImageDraw'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'scipy', 'pandas', 'matplotlib', 'tkinter'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='BaPiMiner',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    # 单文件解压使用当前用户目录，避免系统 TEMP 权限导致启动前退出。
    runtime_tmpdir=r'%LOCALAPPDATA%\BaPiMiner\Temp',
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_BRAND_ICO,
    version=_VERSION_INFO,
)
