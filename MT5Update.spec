import os
from pathlib import Path

root = Path(SPECPATH)
key = os.environ.get('MT5_BUILD_UPDATE_PUBLIC_KEY')
analysis = Analysis([str(root / 'update_helper.py')], pathex=[str(root)], binaries=[],
    datas=[(key, '.')] if key else [], hiddenimports=[],
    excludes=['PySide6.QtWidgets', 'PySide6.QtGui', 'PySide6.QtQml', 'PySide6.QtQuick',
              'MetaTrader5', 'numpy', 'tkinter', 'pytest', 'IPython'], noarchive=False)
archive = PYZ(analysis.pure)
executable = EXE(archive, analysis.scripts, analysis.binaries, analysis.datas, [],
    name='MT5Update', console=False, debug=False, strip=False, upx=False)
