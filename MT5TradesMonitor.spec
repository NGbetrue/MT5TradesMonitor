from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH)
packages = ("PySide6-Essentials", "shiboken6", "MetaTrader5", "numpy")
analysis = Analysis(
    [str(root / "run.py")],
    pathex=[str(root)],
    binaries=[],
    datas=[entry for name in packages for entry in copy_metadata(name)],
    hiddenimports=["MetaTrader5._core", "numpy", "PySide6.QtWidgets"],
    excludes=["pytest", "tkinter", "IPython", "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtDesigner", "PySide6.QtWebEngineWidgets"],
    noarchive=False,
)
archive = PYZ(analysis.pure)
executable = EXE(
    archive,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="MT5TradesMonitor",
    console=False,
    debug=False,
    strip=False,
    upx=False,
)
collection = COLLECT(executable, analysis.binaries, analysis.datas, strip=False, upx=False, name="MT5TradesMonitor")
