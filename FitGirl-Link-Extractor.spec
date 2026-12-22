# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# nodriver and selenium are imported lazily in driver_layer.py, and nodriver
# ships a large generated nodriver.cdp.* tree, so collect them explicitly.
hiddenimports = collect_submodules('nodriver') + [
    'driver_layer',
    'selenium.webdriver.firefox',
    'selenium.webdriver.firefox.options',
    'selenium.webdriver.firefox.service',
    'selenium.webdriver.firefox.webdriver',
    'setuptools',
]
datas = collect_data_files('nodriver')


a = Analysis(
    ['ff_grabber.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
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
    name='FitGirl-Link-Extractor',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
