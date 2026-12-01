# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller Onedir specification for packaging TDrive desktop client."""

import os
import sys
from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VSVersionInfo,
    VarFileInfo,
    VarStruct,
)

sys.path.insert(0, os.path.abspath('.'))
from core_app.core.app_info import (
    APP_COPYRIGHT,
    APP_DESCRIPTION,
    APP_NAME,
    APP_PUBLISHER,
    APP_VERSION,
    get_app_version_tuple,
)

block_cipher = None
ver_tuple = get_app_version_tuple(APP_VERSION)

version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=ver_tuple,
        prodvers=ver_tuple,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,
        fileType=0x1,
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo([
            StringTable(
                '040904B0',
                [
                    StringStruct('CompanyName', APP_PUBLISHER),
                    StringStruct('FileDescription', APP_DESCRIPTION),
                    StringStruct('FileVersion', APP_VERSION),
                    StringStruct('InternalName', APP_NAME),
                    StringStruct('LegalCopyright', APP_COPYRIGHT),
                    StringStruct('OriginalFilename', f'{APP_NAME}.exe'),
                    StringStruct('ProductName', APP_NAME),
                    StringStruct('ProductVersion', APP_VERSION),
                ],
            )
        ]),
        VarFileInfo([VarStruct('Translation', [0x0409, 1200])]),
    ],
)

# Vendor runtimes (vlc, LibreOffice) are intentionally excluded from the installer payload
# and downloaded either during Inno Setup installation or on demand inside TDrive.
datas = [
    ('web', 'web'),
]

hiddenimports = sorted(set(
    collect_submodules('core_app')
    + [
        'PySide6.QtWebEngineWidgets',
        'PySide6.QtWebEngineCore',
        'PySide6.QtWebChannel',
        'PySide6.QtNetwork',
        'qasync',
        'aiohttp',
        'telethon',
        'cryptography',
        'keyring',
        'keyring.backends.Windows',
        'machineid',
        'qrcode',
        'PIL',
        'py7zr',
        'fitz',
        'vlc',
        'chardet',
        'cv2',
        'pydub',
        'pypdf',
        'olefile',
        'docx',
        'openpyxl',
        'pptx',
    ]
))

a = Analysis(
    ['main.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'pytest'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TDrive',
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
    icon='web/icon.ico',
    version=version_info,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='TDrive',
)
