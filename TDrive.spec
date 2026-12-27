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

# Vendor runtimes (vlc, ffmpeg, LibreOffice) are intentionally excluded from the installer payload
# and downloaded either during Inno Setup installation or on demand inside TDrive.
datas = [
    ('VERSION', '.'),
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
        'aiohttp_socks',
        'python_socks',
        'telethon',
        'cryptg',
        'cryptography',
        'keyring',
        'keyring.backends.Windows',
        'machineid',
        'qrcode',
        'PIL',
        'fitz',
        'vlc',
        'chardet',
        'cv2',
        'pydub',
        'pypdf',
        'olefile',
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
    excludes=['tkinter', 'pytest', 'py7zr', 'docx', 'openpyxl', 'pptx', 'et_xmlfile'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Prune unused Qt6 modules, debug/devtools PAKs, QML, unused plugins, and unneeded locales
# while preserving the verified transitive DLL closure for QtWidgets + QtWebEngineWidgets + IME.
_REQUIRED_QT6_DLLS = frozenset({
    'qt6core.dll',
    'qt6gui.dll',
    'qt6network.dll',
    'qt6opengl.dll',
    'qt6openglwidgets.dll',
    'qt6pdf.dll',
    'qt6positioning.dll',
    'qt6printsupport.dll',
    'qt6qml.dll',
    'qt6qmlmeta.dll',
    'qt6qmlmodels.dll',
    'qt6qmlworkerscript.dll',
    'qt6quick.dll',
    'qt6quickwidgets.dll',
    'qt6svg.dll',
    'qt6webchannel.dll',
    'qt6webenginecore.dll',
    'qt6webenginewidgets.dll',
    'qt6widgets.dll',
})
_DROP_PLUGIN_DIRS = frozenset({
    'assetimporters',
    'canbus',
    'designer',
    'geometryloaders',
    'geoservices',
    'multimedia',
    'platforminputcontexts',
    'position',
    'qmllint',
    'qmltooling',
    'renderers',
    'renderplugins',
    'sceneparsers',
    'scxmldatamodel',
    'sensors',
    'sqldrivers',
    'texttospeech',
    'webview',
})
_KEEP_WEBENGINE_LOCALES = frozenset({
    'en-us.pak',
    'zh-tw.pak',
    'zh-cn.pak',
    'ja.pak',
    'ko.pak',
    'de.pak',
    'fr.pak',
    'es.pak',
    'pt-pt.pak',
    'ru.pak',
    'hi.pak',
})
_KEEP_PDFJS_LOCALES = frozenset({
    'en-us',
    'zh-tw',
    'zh-cn',
    'ja',
    'ko',
    'de',
    'fr',
    'es-es',
    'pt-pt',
    'ru',
    'hi-in',
})
_KEEP_QT_QM_SUFFIXES = (
    '_zh_tw.qm',
    '_zh_cn.qm',
    '_en.qm',
    '_ja.qm',
    '_ko.qm',
    '_de.qm',
    '_fr.qm',
    '_es.qm',
    '_pt_br.qm',
    '_ru.qm',
)


def _should_keep_bundle_entry(entry) -> bool:
    norm = entry[0].replace('\\', '/').lower()
    base = norm.rsplit('/', 1)[-1]

    if norm.startswith('pyside6/qml/'):
        return False

    if norm.startswith('pyside6/resources/'):
        if base.endswith('.debug.pak') or base.endswith('.debug.bin') or base == 'qtwebengine_devtools_resources.pak':
            return False

    if norm.startswith('pyside6/translations/qtwebengine_locales/'):
        return base in _KEEP_WEBENGINE_LOCALES

    if norm.startswith('pyside6/translations/') and base.endswith('.qm'):
        return base.endswith(_KEEP_QT_QM_SUFFIXES)

    if norm.startswith('pyside6/plugins/'):
        parts = norm.split('/')
        if len(parts) >= 3 and parts[2] in _DROP_PLUGIN_DIRS:
            return False

    if norm.startswith('pyside6/') and '/' not in norm[len('pyside6/'):]:
        if base.startswith('qt6') and base.endswith('.dll') and base not in _REQUIRED_QT6_DLLS:
            return False

    if norm.startswith('web/vendor/pdfjs/web/locale/'):
        parts = norm.split('/')
        # Keep locale.json at root of locale/ and selected language directories
        if len(parts) >= 6 and '.' not in parts[5]:
            return parts[5] in _KEEP_PDFJS_LOCALES

    return True


a.binaries = [entry for entry in a.binaries if _should_keep_bundle_entry(entry)]
a.datas = [entry for entry in a.datas if _should_keep_bundle_entry(entry)]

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
