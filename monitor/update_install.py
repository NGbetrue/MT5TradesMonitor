"""离线整包切换。调用方必须持有更新互斥和实盘数据锁，且不能从待替换的目录运行。"""

from __future__ import annotations

from contextlib import closing, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
import tempfile
import time
import unicodedata
from uuid import uuid4
import zipfile


class UpdateInstallError(Exception):
    """未能安全完成更新；不能以忽略错误的方式启动真实监控。"""


_APP = 'MT5TradesMonitor'
_EXE = _APP + '.exe'
_GUIDE = '首次使用.md'
_QT = ('_internal', 'PySide6', 'plugins', 'platforms', 'qwindows.dll')
_ROOT = {_EXE, '_internal', 'docs', 'LICENSE', 'LICENSE.txt'}
_VERSION = re.compile(r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}')
_DEVICE = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|CLOCK\$|(?:COM|LPT)[0-9¹²³]', re.I)
_LIMIT_ARCHIVE = 384 * 1024 * 1024
_LIMIT_TOTAL = 768 * 1024 * 1024
_LIMIT_FILE = 256 * 1024 * 1024
_LIMIT_MEMBERS = 12_000
_CHUNK = 1024 * 1024


def _require(condition, message):
    if not condition:
        raise UpdateInstallError(message)


def _entry(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _require(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
             '更新路径包含链接或重解析点；未操作该路径。')
    return info


def _absolute(value):
    path = Path(value)
    _require(path.is_absolute() and '..' not in path.parts and path.parent != path,
             '更新必须使用独立目录的绝对路径。')
    if os.name == 'nt':
        _require(re.fullmatch(r'[a-zA-Z]:', path.drive), '仅支持本地盘的普通安装目录。')
        _require(all(part == part.rstrip(' .') and ':' not in part and not _DEVICE.fullmatch(part.split('.')[0].rstrip(' '))
                     for part in path.parts[1:]), '更新目录含有 Windows 路径别名。')
    for component in (*reversed(path.parents), path):
        _entry(component)
    return path


def _identity(path, *, directory):
    info = _entry(path)
    if info is None:
        return None
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    _require(kind(info.st_mode) and info.st_ino > 0, '更新对象类型或文件标识不符，已停止。')
    return (info.st_dev, info.st_ino)


def _directories(install_dir, data_dir):
    install, data = _absolute(install_dir), _absolute(data_dir)
    real_install, real_data = install.resolve(), data.resolve()
    _require(not (real_install.is_relative_to(real_data) or real_data.is_relative_to(real_install)),
             '程序目录和用户数据目录必须独立，更新未启动。')
    _require(_identity(install.parent, directory=True) and _identity(data, directory=True),
             '程序或用户数据所在目录不存在。')
    return install, data


def _move_new(source, destination):
    """同卷移动；从不替换目的地。Windows 还要求将移动写回磁盘。"""
    _require(_entry(destination) is None, '更新位置已被其他文件占用，未替换。')
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        move = ctypes.WinDLL('kernel32', use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        if not move(str(source), str(destination), 0x8):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        source.rename(destination)
        for parent in {source.parent, destination.parent}:
            descriptor = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def _validate_bundle(root):
    _require(_identity(root, directory=True), '未找到完整的桌面发行目录。')
    _require(all(child.name in _ROOT for child in root.iterdir()),
             '程序目录含非发行文件，请先移到别处或手动更新；原文件未被删除。')
    for child in root.iterdir():
        _identity(child, directory=child.name in ('docs', '_internal'))
    for parts in ((_EXE,), _QT, ('docs', _GUIDE)):
        file = _absolute(root.joinpath(*parts))
        _require(_identity(file, directory=False) and file.stat().st_size > 0, '桌面发行组件不完整。')
    with (root / _EXE).open('rb') as executable:
        _require(executable.read(2) == b'MZ', '不是 Windows 桌面发行程序。')
    _require(all(child.name == _GUIDE for child in (root / 'docs').iterdir()),
             '程序文档目录含非发行文件，请先移到别处。')

    def fail(error):
        raise error

    count = 0
    for parent, dirs, files in os.walk(root / '_internal', onerror=fail, followlinks=False):
        count += len(dirs) + len(files)
        _require(count <= _LIMIT_MEMBERS * 2, '运行库目录不符合发行包大小限制。')
        for name in dirs:
            _identity(Path(parent) / name, directory=True)
            _require(not _data_name(name), '运行库中包含用户数据目录，请先处理后再更新。')
        for name in files:
            _identity(Path(parent) / name, directory=False)
            _require(not _data_name(name), '程序目录内发现用户数据；为保留原位置，拒绝自动更新。')


def _data_name(name):
    lower = name.casefold()
    return lower.startswith('live.sqlite3') or lower in ('monitor.lock', 'credentials') or lower.endswith('.dpapi')


def _zip_path(member):
    name = member.orig_filename.replace('\\', '/')
    directory = name.endswith('/')
    parts = (name[:-1] if directory else name).split('/')
    _require(len(name) <= 245 and len(parts) <= 20 and parts[0] == _APP, '更新包不是预期的单一程序根目录。')
    for part in parts:
        _require(part and part not in ('.', '..') and part == part.strip() and not part.endswith('.') and len(part) <= 180
                 and unicodedata.normalize('NFC', part) == part and not _DEVICE.fullmatch(part.split('.')[0].rstrip(' '))
                 and all(ord(char) >= 32 and char not in '<>:"|?*~\x7f' for char in part) and not _data_name(part),
                 '更新包含无效或有歧义的 Windows 路径。')
    if len(parts) > 1:
        _require(parts[1] in _ROOT, '更新包包含不受支持的顶层文件。')
        if parts[1] not in ('docs', '_internal'):
            _require(len(parts) == 2 and not directory, '更新包顶层文件类型不符。')
        if parts[1] == 'docs' and len(parts) > 2:
            _require(parts[2:] == [_GUIDE] and not directory, '更新包文档与发行清单不符。')
    _require(len(parts) > 1 or directory, '更新包根目录不是文件夹。')
    kind = stat.S_IFMT(member.external_attr >> 16)
    _require(kind in (0, stat.S_IFDIR if directory else stat.S_IFREG)
             and not member.external_attr & (0x400 | 0x40) and not (member.external_attr & 0x10 and not directory)
             and not member.flag_bits & 1 and member.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
             '更新包包含链接、特殊文件、加密文件或不支持的压缩格式。')
    _require(0 <= member.file_size <= _LIMIT_FILE and (not directory or member.file_size == 0), '更新包文件大小不符。')
    return tuple(parts[1:]), directory


def _central_directory(handle):
    size = handle.seek(0, os.SEEK_END)
    _require(22 <= size <= _LIMIT_ARCHIVE, '更新包大小不符。')
    handle.seek(max(0, size - 65557))
    tail = handle.read()
    index = tail.rfind(b'PK\x05\x06')
    _require(index >= 0 and index + 22 <= len(tail), '更新包目录记录不完整。')
    disk, first, on_disk, count, length, offset, comment = struct.unpack_from('<4H2IH', tail, index + 4)
    _require(disk == first == 0 and 0 < on_disk == count <= _LIMIT_MEMBERS and length <= 8 * 1024 * 1024
             and index + 22 + comment == len(tail) and offset + length == size - len(tail) + index,
             '更新包目录或文件数量超出发行限制。')
    return count


class _Stage:
    """清理时只移除本次亲自创建且标识未变的文件/空目录，不递归删除。"""

    def __init__(self, path):
        self.path = path
        self.created = []
        self.mkdir(path)

    def remember(self, path, directory):
        self.created.append((path, directory, _identity(path, directory=directory)))

    def mkdir(self, path):
        path.mkdir(mode=0o700)
        self.remember(path, True)

    def discard(self):
        for path, directory, expected in reversed(self.created):
            with suppress(OSError, UpdateInstallError):
                if _identity(_absolute(path), directory=directory) == expected:
                    path.rmdir() if directory else path.unlink()


def _extract(source, stage, expected_sha256):
    info = _entry(source)
    _require(info and stat.S_ISREG(info.st_mode) and 22 <= info.st_size <= _LIMIT_ARCHIVE, '找不到大小合理的更新包。')
    if expected_sha256 is not None:
        _require(isinstance(expected_sha256, str) and re.fullmatch('[0-9a-fA-F]{64}', expected_sha256),
                 '已签名的更新摘要格式不符。')
    with source.open('rb') as incoming, tempfile.TemporaryFile(dir=stage.path) as private:
        digest = hashlib.sha256()
        size = 0
        while chunk := incoming.read(_CHUNK):
            size += len(chunk)
            _require(size <= _LIMIT_ARCHIVE, '更新包超出大小限制。')
            private.write(chunk)
            digest.update(chunk)
        _require(size == info.st_size and (expected_sha256 is None or digest.hexdigest() == expected_sha256.lower()),
                 '更新包已改变或与签名清单不一致。')
        count = _central_directory(private)
        with zipfile.ZipFile(private) as bundle:
            members = bundle.infolist()
            _require(len(members) == count and sum(item.file_size for item in members) <= _LIMIT_TOTAL,
                     '更新包解压后超过发行限制。')
            entries, explicit, types = [], set(), {}
            for member in members:
                parts, directory = _zip_path(member)
                key = tuple(part.casefold() for part in parts)
                _require(key not in explicit, '更新包包含重复文件名。')
                explicit.add(key)
                for depth in range(1, len(parts) + 1):
                    prefix = key[:depth]
                    value = (parts[:depth], depth < len(parts) or directory)
                    _require(types.setdefault(prefix, value) == value, '更新包存在大小写别名或文件目录冲突。')
                if not directory:
                    entries.append((member, parts))
            _require(all(types.get(tuple(part.casefold() for part in path)) == (path, False)
                         for path in ((_EXE,), _QT, ('docs', _GUIDE))), '更新包缺少桌面发行组件。')
            for parts, directory in sorted(types.values(), key=lambda item: len(item[0])):
                if directory:
                    stage.mkdir(stage.path.joinpath(*parts))
            for member, parts in entries:
                target = stage.path.joinpath(*parts)
                with bundle.open(member) as compressed, target.open('xb') as output:
                    stage.remember(target, False)
                    written = 0
                    while chunk := compressed.read(_CHUNK):
                        written += len(chunk)
                        _require(written <= member.file_size, '更新包中实际文件长度不符。')
                        output.write(chunk)
                    _require(written == member.file_size, '更新包中的程序文件不完整。')
                    output.flush()
                    os.fsync(output.fileno())


def _target_id(install):
    return hashlib.sha256(os.fsencode(os.path.normcase(str(install)))).hexdigest()[:24]


def journal_path(install_dir, data_dir):
    """只返回当前固定安装路径的未决记录地址，不创建或改变任何文件。"""
    return Path(data_dir) / 'updates' / ('.mt5-switch-' + _target_id(Path(install_dir)) + '.json')


def _slots(install, token):
    prefix = '.mt5-update-' + token
    return install.parent / (prefix + '.new'), install.parent / (prefix + '.previous')


def _record(install, token, version, old, new):
    return {'format': 'mt5-switch-1', 'target': _target_id(install), 'token': token, 'version': version,
            'old': list(old), 'new': list(new)}


def _write_record(journal, record):
    temp = journal.with_name(journal.name + '.' + uuid4().hex + '.tmp')
    with temp.open('xb') as handle:
        owned = _identity(temp, directory=False)
        try:
            handle.write(json.dumps(record, separators=(',', ':')).encode('ascii'))
            handle.flush()
            os.fsync(handle.fileno())
        except OSError:
            raise UpdateInstallError('无法将更新恢复记录写入磁盘。') from None
    try:
        _move_new(temp, journal)
    finally:
        if _identity(temp, directory=False) == owned:
            temp.unlink()


def _read_record(journal, install):
    identity = _identity(journal, directory=False)
    if identity is None:
        return None
    with journal.open('rb') as stream:
        content = stream.read(2049)
    _require(len(content) <= 2048, '更新恢复记录异常，请手动检查；原文件未更改。')
    try:
        record = json.loads(content)
        valid = (type(record) is dict and set(record) == {'format', 'target', 'token', 'version', 'old', 'new'}
                 and record['format'] == 'mt5-switch-1' and record['target'] == _target_id(install)
                 and type(record['token']) is str and re.fullmatch('[0-9a-f]{32}', record['token'])
                 and type(record['version']) is str and _VERSION.fullmatch(record['version'])
                 and all(type(pair) is list and len(pair) == 2 and all(type(number) is int and number >= 0 for number in pair)
                         and pair[1] > 0 for pair in (record['old'], record['new'])) and record['old'] != record['new'])
    except (ValueError, UnicodeError, RecursionError):
        valid = False
    _require(valid, '更新恢复记录异常，请手动检查；原文件未更改。')
    return record, identity


def _retire(journal, record, identity, outcome):
    _require(_identity(journal, directory=False) == identity, '未决更新记录意外改变，未覆盖。')
    receipt = journal.with_name(journal.stem + '-' + record['token'] + '.' + outcome + '.json')
    _move_new(journal, receipt)


def recover_update(install_dir, data_dir) -> bool:
    """持锁重入。仅撤销未提交的程序切换，绝不会回滚已经运行过的数据库。"""
    try:
        install, data = _directories(install_dir, data_dir)
        journal = _absolute(journal_path(install, data))
        pending = _read_record(journal, install)
        if pending is None:
            return False
        record, identity = pending
        stage, backup = _slots(install, record['token'])
        old, new = tuple(record['old']), tuple(record['new'])
        live, previous, staged = (_identity(path, directory=True) for path in (install, backup, stage))
        if live == old and previous is None and staged in (new, None):
            pass
        elif previous == old and ((live is None and staged in (new, None)) or (live == new and staged is None)):
            if live == new:
                _move_new(install, stage)
            _move_new(backup, install)
        else:
            raise UpdateInstallError('更新目录与恢复记录不一致；不会移动陌生目录，请保留备份并手动检查。')
        _retire(journal, record, identity, 'rolled-back')
        return True
    except OSError as error:
        raise UpdateInstallError('更新未能复原，请关闭占用程序、检查目录权限，再用同一更新助手重试。') from error


def preflight_install(install_dir, data_dir, archive):
    """仍在监控时排除明显不能更新的目录、无空间或异常包；正式切换时再次验证。"""
    try:
        install, data = _directories(install_dir, data_dir)
        _validate_bundle(install)
        archive = _absolute(archive)
        size = archive.stat().st_size
        _require(0 < size <= _LIMIT_ARCHIVE, '更新包超出允许的大小。')
        with archive.open('rb') as source:
            _central_directory(source)
            with zipfile.ZipFile(source) as bundle:
                unpacked = sum(item.file_size for item in bundle.infolist())
        _require(0 < unpacked <= _LIMIT_TOTAL, '更新包的解压大小不受支持。')
        saved = sum(path.stat().st_size for path in (data / 'live.sqlite3', data / 'live.sqlite3-wal') if path.is_file())
        vault = data / 'credentials'
        credentials = sum(path.stat().st_size for path in vault.glob('*.dpapi')) if vault.is_dir() else 0
        backup_space = 2 * saved + credentials + 16 * 1024**2
        install_space = size + unpacked + 16 * 1024**2
        same_volume = install.parent.stat().st_dev == data.stat().st_dev
        _require(shutil.disk_usage(install.parent).free >= install_space + (backup_space if same_volume else 0)
                 and shutil.disk_usage(data).free >= backup_space, '空间不足，监控保持运行；请先清理可用空间。')
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        raise UpdateInstallError('无法预检更新包或目录，未停止监控。') from error


def install_update(install_dir, data_dir, archive, version, *, verify_candidate, after_switch=None, expected_sha256=None) -> None:
    """验证、切换、提交。回调都不可打开实盘库；after_switch 可启动等待数据锁的新进程。"""
    stage = None
    pending = False
    try:
        install, data = _directories(install_dir, data_dir)
        _require(type(version) is str and _VERSION.fullmatch(version) and callable(verify_candidate)
                 and (after_switch is None or callable(after_switch)), '更新版本或验证步骤无效。')
        archive = _absolute(archive)
        journal = _absolute(journal_path(install, data))
        _require(_entry(journal) is None, '存在上次未完成的更新，请先恢复。')
        old = _identity(install, directory=True)
        _validate_bundle(install)
        journal.parent.mkdir(exist_ok=True, mode=0o700)
        token = uuid4().hex
        candidate, backup = _slots(install, token)
        _require(_entry(backup) is None and _entry(candidate) is None, '本次更新的独立位置已被占用。')
        stage = _Stage(candidate)
        _extract(archive, stage, expected_sha256)
        _validate_bundle(candidate)
        new = _identity(candidate, directory=True)
        try:
            verify_candidate(candidate)
        except Exception as error:
            raise UpdateInstallError('新版隔离自检或数据副本迁移失败，仍保留当前版本。') from error
        _require(_identity(candidate, directory=True) == new and _identity(install, directory=True) == old,
                 '程序目录在验证期间发生变化，已停止。')
        _validate_bundle(install)
        record = _record(install, token, version, old, new)
        _write_record(journal, record)
        pending = True
        identity = _identity(journal, directory=False)
        try:
            _move_new(install, backup)
            _move_new(candidate, install)
            if after_switch is not None:
                after_switch(install)
            _retire(journal, record, identity, 'committed')
            pending = False
        except Exception as error:
            recover_update(install, data)
            pending = False
            raise UpdateInstallError('新版切换或启动失败；已恢复原程序，实盘数据未回退。') from error
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError) as error:
        raise UpdateInstallError('不能安全读取或安装更新包，请检查文件和权限。') from error
    finally:
        if stage is not None and not pending:
            stage.discard()


def snapshot_database(data_dir, destination) -> bool:
    """锁内创建含 WAL 已提交记录的一致 SQLite 快照。不存在实盘库时不创建文件。"""
    temp = None
    owned = None
    try:
        data, dest = _absolute(data_dir), _absolute(destination)
        _require(_identity(data, directory=True) and _identity(dest.parent, directory=True), '备份目录不存在。')
        source = _absolute(data / 'live.sqlite3')
        _require(_entry(dest) is None and all(_entry(Path(str(dest) + ext)) is None for ext in ('-wal', '-shm', '-journal')),
                 '备份位置已有文件，未覆盖。')
        if _identity(source, directory=False) is None:
            return False
        for ext in ('-wal', '-shm', '-journal'):
            _identity(Path(str(source) + ext), directory=False)
        descriptor, name = tempfile.mkstemp(prefix='.mt5-snapshot-', suffix='.tmp', dir=dest.parent)
        os.close(descriptor)
        temp = Path(name)
        owned = _identity(temp, directory=False)
        deadline = time.monotonic() + 30

        def progress(status, remaining, total):
            if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
                raise UpdateInstallError('数据库仍被占用，已停止更新。')

        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=2)) as live:
            with closing(sqlite3.connect(temp, timeout=2)) as copy:
                live.backup(copy, pages=256, progress=progress, sleep=0.1)
                copy.execute('PRAGMA journal_mode=DELETE')
                _require(copy.execute('PRAGMA quick_check').fetchall() == [('ok',)], '数据库备份校验未通过。')
        with temp.open('r+b') as stream:
            os.fsync(stream.fileno())
        _move_new(temp, dest)
        return True
    except (OSError, sqlite3.Error) as error:
        raise UpdateInstallError('不能创建一致的实盘库备份，未覆盖原文件。') from error
    finally:
        if temp is not None and owned is not None:
            with suppress(OSError, UpdateInstallError):
                if _identity(temp, directory=False) == owned:
                    temp.unlink()
