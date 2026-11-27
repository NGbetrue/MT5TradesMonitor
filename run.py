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
    internal = parser.add_mutually_exclusive_group()
    internal.add_argument('--update-probe', nargs=2, help=argparse.SUPPRESS)
    internal.add_argument('--update-resume', help=argparse.SUPPRESS)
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

    if args.update_probe:
        from monitor.update_handoff import candidate_probe
        try:
            candidate_probe(data_folder(), *args.update_probe)
            return 0
        except (OSError, ValueError, sqlite3.Error):
            return 1

    from monitor.ui import MainWindow

    lock = None
    window = None
    try:
        folder = data_folder()
        folder.mkdir(parents=True, exist_ok=True)
        if args.update_resume:
            from monitor.update_handoff import HandoffError, job_folder, mark, wait_for
            try:
                job = job_folder(folder, args.update_resume)
                mark(job, 'started')
                wait_for(job, 'commit', 120)
            except (OSError, HandoffError):
                return 1
        lock = QLockFile(str(folder / "monitor.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(15000 if args.update_resume else 0):
            occupied = lock.error() == QLockFile.LockError.LockFailedError
            QMessageBox.information(None, "MT5TradesMonitor", "监控程序已运行，请从任务栏或系统托盘打开已有窗口。" if occupied else
                                    "无法锁定本机数据目录，请检查当前用户的写权限。")
            return 2
        if getattr(sys, 'frozen', False):
            from pathlib import Path
            from monitor.update_handoff import is_retired_folder
            from monitor.update_install import journal_path
            installation = Path(sys.executable).resolve().parent
            if is_retired_folder(installation):
                QMessageBox.warning(None, '不能从更新备份启动', '请使用原固定安装目录里的程序；未打开账户库。')
                return 1
            if journal_path(installation, folder).exists():
                QMessageBox.warning(None, '上次更新未完成', '未打开账户库。请运行 %LOCALAPPDATA%\\MT5TradesMonitor\\updates\\repair\\MT5Update.exe 修复。')
                return 1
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
