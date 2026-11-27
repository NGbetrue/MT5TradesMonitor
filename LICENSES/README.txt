MT5TradesMonitor – third-party software in the Windows binary distribution

The project license applies to the project's own source, not to its dependencies.
The same notices apply to libraries used in the bundled MT5Update.exe helper.

Qt 6.8.3 (Qt Core, GUI, Widgets, Network, SVG and plugins), Qt for Python
(PySide6 Essentials 6.8.3) and Shiboken 6.8.3 are provided under LGPL v3;
their copyrights belong to The Qt Company Ltd. and the respective contributors.
The LGPL and its incorporated GPL v3 text are provided alongside this file.
See Qt-attributions-6.8.3.txt for upstream third-party notices, including
notices for optional features in these upstream source modules.

The unmodified corresponding library sources are available without charge:
https://download.qt.io/archive/qt/6.8/6.8.3/submodules/qtbase-everywhere-src-6.8.3.tar.xz
https://download.qt.io/archive/qt/6.8/6.8.3/submodules/qtsvg-everywhere-src-6.8.3.tar.xz
https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.8.3-src/pyside-setup-everywhere-src-6.8.3.tar.xz
Qt translations: https://download.qt.io/archive/qt/6.8/6.8.3/submodules/qttranslations-everywhere-src-6.8.3.tar.xz
Qt/PySide build instructions: https://doc.qt.io/qtforpython-6.8/building_from_source/index.html

You may replace the dynamically loaded Qt DLLs and bindings in _internal with
interface-compatible modified versions or rebuild the entire application and
standalone helper from their source tag in https://github.com/NGbetrue/MT5TradesMonitor
using your modified wheels and the included .spec files. Debugging modifications
to the LGPL-covered libraries is permitted. For a local build without the
publisher's release-signing identity, use scripts/package.ps1 -AllowUnsignedDev.
If the public key is present in your checkout, you may build in a source copy
without update-release.pub. No publisher private key is required to run locally.

CPython: see CPython-LICENSE.txt (including bundled software notices).
NumPy: the wheel's LICENSE.txt includes the notices for its linked numerical
libraries. MetaTrader5, cryptography, truststore, CFFI, pycparser and the PyInstaller
bootloader each retain their own terms; see the versioned folders.
The Windows CRT and Visual C++ runtime are Microsoft software. The Qt package
also includes the Windows software-rendering fallback; upstream materials:
https://download.qt.io/development_releases/prebuilt/llvmpipe/windows/
