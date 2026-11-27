"""当前 Windows 用户的本机数据目录。"""

import os
from pathlib import Path


def data_folder():
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise OSError("无法定位当前 Windows 用户的本地数据目录。")
    return Path(base) / "MT5TradesMonitor"
