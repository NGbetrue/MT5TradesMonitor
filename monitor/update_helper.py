"""同用户独立更新进程。只在原进程退出且数据锁独占时动程序目录。"""

import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

from . import __version__
from .preferences import data_folder
from .update_feed import verify_cached
from .update_handoff import HandoffError, job_folder, mark, safe_child, wait_for
from .update_install import install_update, journal_path, preflight_install, recover_update, snapshot_database
from .update_runner import APP_NAME, HELPER_NAME, launch


@contextmanager
def _parent_exited(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    if not 0 < pid < 2**32:
        raise HandoffError('无法识别原监控进程。')
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        raise HandoffError('无法等待原监控进程正常退出。')
    try:
        def wait():
            if kernel.WaitForSingleObject(handle, 120_000) != 0:
                raise HandoffError('原进程未完全退出，未修改程序。')
        yield wait
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _exclusive(path, timeout):
    from PySide6.QtCore import QLockFile

    lock = QLockFile(str(path))
    lock.setStaleLockTime(0)
    if not lock.tryLock(timeout):
        raise HandoffError('本机监控或另一更新任务仍占用目录。')
    try:
        yield
    finally:
        lock.unlock()


def _record(data, message):
    result = safe_child(data, 'updates', 'last-result.txt')
    temp = result.with_name(uuid.uuid4().hex + '.tmp')
    with temp.open('x', encoding='utf-8') as output:
        output.write(message)
    os.replace(temp, result)


def _file_io(path):
    if os.name == 'nt' and path.is_absolute() and len(str(path)) >= 248:
        if str(path).startswith('\\\\'):
            return Path('\\\\?\\UNC\\' + str(path)[2:])
        return Path('\\\\?\\' + str(path))
    return path


def _snapshot(data, job):
    backup = safe_child(data, 'updates', 'backups', job.name)
    backup.mkdir(parents=True)
    saved_db = backup / 'live.sqlite3'
    if snapshot_database(data, saved_db):
        shutil.copyfile(saved_db, safe_child(job, 'probe.sqlite3'))
    vault = safe_child(data, 'credentials')
    if vault.is_dir():
        (backup / 'credentials').mkdir()
        for entry in vault.glob('*.dpapi'):
            source = safe_child(vault, entry.name)
            dest_path = safe_child(backup, 'credentials', entry.name)
            with _file_io(source).open('rb') as original, _file_io(dest_path).open('xb') as dest:
                shutil.copyfileobj(original, dest)
                dest.flush()
                os.fsync(dest.fileno())


def _clear_probe(job):
    for suffix in ('', '-shm', '-wal', '-journal'):
        safe_child(job, 'probe.sqlite3' + suffix).unlink(missing_ok=True)


def _smoke(candidate, data, version, token):
    for args in (['--self-test'], ['--update-probe', version, token]):
        process = launch([candidate / APP_NAME, *args], data)
        try:
            if process.wait(120) != 0:
                raise HandoffError('新版程序未通过自检或数据库副本检查。')
        except subprocess.TimeoutExpired as error:
            process.kill()
            process.wait(10)
            raise HandoffError('新版程序自检超时。') from error


def apply(data, install, token, version, pid):
    job = job_folder(data, token)
    current = install / APP_NAME
    if (not current.is_file() or not (install / '_internal' / HELPER_NAME).is_file()
            or install.is_relative_to(data) or data.is_relative_to(install)):
        raise HandoffError('不是支持更新的独立程序目录。')
    cache = safe_child(data, 'updates', 'cache')
    release = verify_cached(cache, __version__, version)
    preflight_install(install, data, release.archive)
    with tempfile.TemporaryFile(dir=install.parent):
        pass
    with _exclusive(safe_child(data, 'updates', 'install.lock'), 0), _parent_exited(pid) as wait_parent:
        if journal_path(install, data).exists():
            raise HandoffError('上次切换未完成。请先使用本地更新修复入口。')
        mark(job, 'ready')
        wait_for(job, 'go', 120)
        wait_parent()
        with _exclusive(safe_child(data, 'monitor.lock'), 15_000):
            candidate_process = None
            def start_candidate(new_dir):
                nonlocal candidate_process
                candidate_process = launch([new_dir / APP_NAME, '--update-resume', token], data)
                try:
                    wait_for(job, 'started', 45, candidate_process)
                except (OSError, ValueError):
                    candidate_process.kill()
                    candidate_process.wait(10)
                    raise
            try:
                try:
                    _snapshot(data, job)
                    install_update(install, data, release.archive, version,
                        expected_sha256=release.sha256, verify_candidate=lambda candidate: _smoke(candidate, data, version, token),
                        after_switch=start_candidate)
                finally:
                    try:
                        _clear_probe(job)
                    except (OSError, ValueError):
                        pass
            except Exception:
                if candidate_process is not None and candidate_process.poll() is None:
                    candidate_process.kill()
                    candidate_process.wait(10)
                recover_update(install, data)
                if current.is_file() and not journal_path(install, data).exists():
                    restart_job = job_folder(data, uuid.uuid4().hex)
                    restart_job.mkdir()
                    mark(restart_job, 'commit')
                    launch([current, '--update-resume', restart_job.name], data)
                raise
            try:
                mark(job, 'commit')
            except OSError as error:
                raise HandoffError(f'程序已切换到 {version}，但未能通知新进程。请直接重开新版，勿回退数据。') from error
            try:
                _record(data, f'已切换到 {version}。升级前数据备份：updates/backups/{token}。')
            except OSError:
                pass


def repair(data):
    repair_dir = safe_child(data, 'updates', 'repair')
    if Path(sys.executable).resolve() != safe_child(repair_dir, HELPER_NAME):
        raise HandoffError('请运行用户数据目录 updates/repair 中的专用修复入口。')
    with safe_child(repair_dir, 'install-location.txt').open(encoding='utf-8') as saved:
        install = Path(saved.read(2048))
    if not install.is_absolute() or install != install.resolve() or install.is_relative_to(data) or data.is_relative_to(install):
        raise HandoffError('原安装路径无效，未修改程序。')
    with _exclusive(safe_child(data, 'updates', 'install.lock'), 0), _exclusive(safe_child(data, 'monitor.lock'), 0):
        recovered = recover_update(install, data)
        if not (install / APP_NAME).is_file():
            raise HandoffError('未找到可启动的程序。保留现有数据、备份和切换记录。')
        if recovered:
            _record(data, '未完成的程序切换已修复；未覆盖实盘数据。')
        job = job_folder(data, uuid.uuid4().hex)
        job.mkdir(parents=True)
        mark(job, 'commit')
        launch([install / APP_NAME, '--update-resume', job.name], data)


def main():
    if sys.argv[1:] == ['--self-test']:
        return 0
    data = data_folder().resolve()
    try:
        args = sys.argv[1:]
        if not args or args == ['--repair']:
            repair(data)
        elif len(args) == 5 and args[0] == '--apply':
            if (not getattr(sys, 'frozen', False) or Path(sys.executable).resolve() != safe_child(data, 'updates', 'repair', HELPER_NAME)):
                raise HandoffError('不能从非更新会话启动。')
            install = Path(args[2])
            if not install.is_absolute() or install != install.resolve(strict=True):
                raise HandoffError('安装目录无效。')
            apply(data, install, args[1], args[3], int(args[4]))
        else:
            return 2
        return 0
    except Exception as error:
        detail = f'更新未完成：{str(error)[:360]}'
        if len(sys.argv) == 6 and sys.argv[1] == '--apply':
            try:
                with safe_child(job_folder(data, sys.argv[2]), 'error.txt').open('x', encoding='utf-8') as output:
                    output.write(detail)
            except (OSError, ValueError):
                pass
        try:
            _record(data, detail + f'。若监控未启动，请运行用户数据目录 updates/repair/{HELPER_NAME}。')
        except (OSError, ValueError):
            pass
        return 1
