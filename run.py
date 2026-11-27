"""Windows 桌面入口；子进程在加载 Qt 或打开数据库之前分流。"""

import multiprocessing


def main():
    import argparse
    import sqlite3
    import sys

    from PySide6.QtCore import QLibraryInfo, QLocale, QLockFile, QTranslator
    from PySide6.QtWidgets import QApplication, QMessageBox

    from monitor.preferences import data_folder
    from monitor.theme import apply_theme

    parser = argparse.ArgumentParser(description="MT5TradesMonitor 本机只读浮亏与保证金比监控")
    parser.add_argument("--self-test", action="store_true", help="用临时空库检查桌面与组件，退出码 0 表示通过")
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    app.setApplicationName("MT5TradesMonitor")
    app.setQuitOnLastWindowClosed(False)
    QLocale.setDefault(QLocale("zh_CN"))
    translation = QTranslator(app)
    if translation.load("qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translation)
    apply_theme(app)
    if args.self_test:
        from monitor.selfcheck import run_self_check
        return run_self_check(app)

    from monitor.ui import MainWindow

    lock = None
    window = None
    try:
        folder = data_folder()
        folder.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(folder / "monitor.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            occupied = lock.error() == QLockFile.LockError.LockFailedError
            QMessageBox.information(None, "MT5TradesMonitor", "监控程序已运行，请从任务栏或系统托盘打开已有窗口。" if occupied else
                                    "无法锁定本机数据目录，请检查当前用户的写权限。")
            return 2
        window = MainWindow(folder)
        app.aboutToQuit.connect(window.shutdown)
        work_area = app.primaryScreen().availableGeometry()
        window.resize(min(window.width(), work_area.width()), min(window.height(), max(560, work_area.height() - 45)))
        window.show()
        return app.exec()
    except (OSError, sqlite3.Error, ValueError):
        QMessageBox.critical(None, "无法启动监控", "监控未启动。请检查本机账户数据库、磁盘空间与目录权限。")
        return 1
    finally:
        if window is not None:
            window.shutdown()
        if lock is not None and lock.isLocked():
            lock.unlock()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
