# -*- mode: python ; coding: utf-8 -*-
# WeatherCastUpdater.exe — маленький помощник автообновления (onefile).
# Его запускает GUI из временной копии; он ждёт завершения старого процесса,
# меняет только программные файлы и перезапускает новую версию.

from PyInstaller.utils.hooks import collect_data_files


a = Analysis(
    ['updater.py'],
    pathex=[],
    binaries=[],
    # Корневые сертификаты для HTTPS GitHub: системного хранилища Windows
    # может не хватать для цепочки Sectigo/USERTrust.
    datas=collect_data_files('certifi'),
    hiddenimports=['applock', 'certifi'],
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
    name='WeatherCastUpdater',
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
