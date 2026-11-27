"""更新器和主程序共享的本地会话。标记只传状态，不传命令及路径。"""

import os
import re
import stat
import time
from pathlib import Path


class HandoffError(ValueError):
    pass


def is_retired_folder(folder):
    return bool(re.fullmatch(r'\.mt5-update-[0-9a-f]{32}\.(new|previous)', Path(folder).name, re.IGNORECASE))


def safe_child(root, *parts):
    root = Path(root).resolve(strict=True)
    child = root.joinpath(*parts)
    if child.resolve() != child or not child.is_relative_to(root) or child == root:
        raise HandoffError('更新工作路径无效，请检查符号链接或目录权限。')
    for entry in (child, *child.parents):
        if entry == root:
            break
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise HandoffError('更新工作路径不能使用重解析点。')
    return child


def job_folder(data, token):
    if not isinstance(token, str) or not re.fullmatch(r'[0-9a-f]{32}', token):
        raise HandoffError('更新会话标识无效。')
    return safe_child(data, 'updates', 'jobs', token)


def mark(job, name):
    with safe_child(job, name).open('xb') as marker:
        marker.write(b'1')
        marker.flush()
        os.fsync(marker.fileno())


def wait_for(job, name, seconds, process=None):
    marker = safe_child(job, name)
    aborted = safe_child(job, 'abort')
    deadline = time.monotonic() + seconds
    while True:
        if aborted.exists() or (process is not None and process.poll() is not None):
            raise HandoffError('更新进程未完成握手，已中止切换。')
        if marker.is_file():
            return
        if time.monotonic() >= deadline:
            raise HandoffError('等待更新进程超时，未继续切换。')
        time.sleep(0.10)


def candidate_probe(data, expected, token):
    from contextlib import closing
    import sqlite3
    from . import __version__
    from .store import Store

    if expected != __version__:
        raise HandoffError('包内实际程序版本与签名清单不一致。')
    job = job_folder(data, token)
    probe = safe_child(job, 'probe.sqlite3')
    with closing(Store(probe)) as store:
        store.schedule()
    with closing(sqlite3.connect(probe.as_uri() + '?mode=ro', uri=True)) as checked:
        if checked.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise HandoffError('数据库副本检查失败。')
