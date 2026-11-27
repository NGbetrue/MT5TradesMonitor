"""桌面端：启动独立、同用户运行的更新器；仅握手成功后才同意退出。"""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

from . import __version__
from .update_handoff import HandoffError, job_folder, mark, safe_child, wait_for
from .update_trust import public_key_bytes


HELPER_NAME = 'MT5Update.exe'
APP_NAME = 'MT5TradesMonitor.exe'


def bundled_helper():
    if os.name != 'nt' or not getattr(sys, 'frozen', False) or Path(sys.executable).name.lower() != APP_NAME.lower():
        raise HandoffError('源码模式不自动更新；请使用 Windows 完整运行包。')
    return Path(sys.executable).resolve().parent / '_internal' / HELPER_NAME


def available():
    try:
        public_key_bytes()
        return bundled_helper().is_file()
    except (OSError, ValueError):
        return False


def last_result(data_dir):
    try:
        result = safe_child(data_dir, 'updates', 'last-result.txt')
        with result.open('rb') as source:
            return source.read(2048).decode('utf-8')
    except (OSError, ValueError):
        return ''


def launch(arguments, cwd):
    return subprocess.Popen([str(arg) for arg in arguments], cwd=cwd,
        env={**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT': '1'}, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def start_install(data_dir, version):
    from .preferences import data_folder
    from .update_feed import verify_cached

    public_key_bytes()
    source = bundled_helper()
    install = source.parent.parent
    data = Path(data_dir).resolve(strict=True)
    if data != data_folder().resolve() or install.is_relative_to(data) or data.is_relative_to(install):
        raise HandoffError('程序和数据须放在不同目录；未开始安装。')
    verify_cached(safe_child(data, 'updates', 'cache'), __version__, version)
    token = uuid.uuid4().hex
    job = job_folder(data, token)
    job.mkdir(parents=True)
    repair = safe_child(data, 'updates', 'repair')
    repair.mkdir(exist_ok=True)
    helper = safe_child(repair, HELPER_NAME)
    copy = safe_child(job, HELPER_NAME)
    shutil.copyfile(source, copy)
    os.replace(copy, helper)
    location = safe_child(job, 'install-location.txt')
    location.write_text(str(install), encoding='utf-8')
    os.replace(location, safe_child(repair, 'install-location.txt'))
    process = launch([helper, '--apply', token, install, version, str(os.getpid())], repair)
    try:
        wait_for(job, 'ready', 90, process)
        mark(job, 'go')
    except (OSError, ValueError) as error:
        try:
            mark(job, 'abort')
        except OSError:
            pass
        try:
            with safe_child(job, 'error.txt').open('rb') as failure:
                detail = failure.read(2048).decode('utf-8')
        except (OSError, ValueError):
            detail = ''
        if detail:
            raise HandoffError(detail) from error
        raise
