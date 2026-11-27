"""Collect distribution notices from the exact interpreter/wheels used for the offline build."""

import argparse
from importlib.metadata import distribution
from pathlib import Path
import shutil
import sys


ROOT = Path(__file__).resolve().parents[1]
STATIC = ('GPL-3.0-only.txt', 'LGPL-3.0-only.txt', 'Qt-attributions-6.8.3.txt', 'README.txt')
WHEELS = ('MetaTrader5', 'numpy', 'cryptography', 'truststore', 'cffi', 'pycparser', 'PyInstaller')


def collect(destination):
    dest = Path(destination)
    dest.mkdir(parents=True, exist_ok=False)
    for name in STATIC:
        shutil.copyfile(ROOT / 'LICENSES' / name, dest / name)
    shutil.copyfile(Path(sys.base_prefix) / 'LICENSE.txt', dest / 'CPython-LICENSE.txt')
    for project in WHEELS:
        wheel = distribution(project)
        path = dest / (project + '-' + wheel.version)
        path.mkdir()
        sources = [file for file in wheel.files or () if any(part.endswith('.dist-info') for part in file.parts)
                   and file.name.casefold().startswith(('license', 'copying', 'notice'))]
        if not sources:
            raise ValueError(f'Missing wheel license text: {project} {wheel.version}')
        for item in sources:
            shutil.copyfile(wheel.locate_file(item), path / item.name)
    if {distribution(p).version for p in ('PySide6-Essentials', 'shiboken6')} != {'6.8.3'}:
        raise ValueError('Updated Qt wheel: refresh corresponding sources, notices and license files before release.')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('destination', type=Path)
    collect(cli.parse_args().destination)
