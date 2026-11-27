"""仅打包可复现项目所需的源码、测试和文档；不遍历用户数据目录。"""

import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def archive(destination):
    root = Path(__file__).resolve().parents[1]
    patterns = ("run.py", "update_helper.py", "README.md", "LICENSE", "MT5TradesMonitor.spec", "MT5Update.spec", "update-release.pub", "requirements*.txt", "monitor/*.py",
                "tests/test_*.py", "docs/*.md", "scripts/*.ps1", "scripts/*.py", "LICENSES/*.txt")
    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as output:
        for pattern in patterns:
            for path in sorted(root.glob(pattern)):
                if path.is_file():
                    output.write(path, "MT5TradesMonitor/" + path.relative_to(root).as_posix())


if __name__ == "__main__":
    archive(sys.argv[1])
