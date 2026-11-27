"""只读检查当前 Windows 用户、当前交互会话里正在运行的 MT5，不启动进程。"""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from functools import lru_cache
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import struct


class DiscoveryError(OSError):
    """可展示给用户的本机发现错误，不含系统路径、账号或命令行。"""


_NAME = 'terminal64.exe'
_RETRY = '无法核验本机 MT5 进程。请确认 MT5 和监控程序在同一 Windows 用户、同一会话和相同权限下运行。'
_PUBLISHERS = {'metaquotes ltd', 'metaquotes software corp'}
_PTR = ctypes.c_void_p
_UINT = wintypes.DWORD


class _ProcessEntry(ctypes.Structure):
    _fields_ = [('session', _UINT), ('pid', _UINT), ('name', wintypes.LPWSTR), ('sid', _PTR)]


def _function(library, name, argtypes, restype=wintypes.BOOL):
    function = getattr(library, name)
    function.argtypes, function.restype = argtypes, restype
    return function


def _ok(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _image_name(path):
    if not isinstance(path, str) or not path or '\0' in path:
        return False
    candidate = PureWindowsPath(path)
    return (candidate.is_absolute() and bool(re.fullmatch('[A-Za-z]:', candidate.drive))
            and candidate.name.casefold() == _NAME and all(part not in ('.', '..') and ':' not in part
                and not part.endswith((' ', '.')) and not PureWindowsPath(part).is_reserved() for part in candidate.parts[1:]))


class _Windows:
    def __init__(self):
        if os.name != 'nt':
            raise DiscoveryError('本机 MT5 自动发现仅支持 Windows。')
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        security = ctypes.WinDLL('advapi32', use_last_error=True)
        sessions = ctypes.WinDLL('wtsapi32', use_last_error=True)
        version = ctypes.WinDLL('version', use_last_error=True)
        pid_out, handle_out = ctypes.POINTER(_UINT), ctypes.POINTER(wintypes.HANDLE)
        self.current_process = _function(kernel, 'GetCurrentProcess', [], wintypes.HANDLE)
        self.open_process = _function(kernel, 'OpenProcess', [_UINT, wintypes.BOOL, _UINT], wintypes.HANDLE)
        self.close = _function(kernel, 'CloseHandle', [wintypes.HANDLE])
        self.wait = _function(kernel, 'WaitForSingleObject', [wintypes.HANDLE, _UINT], _UINT)
        filetime = ctypes.POINTER(wintypes.FILETIME)
        self.times = _function(kernel, 'GetProcessTimes', [wintypes.HANDLE, filetime, filetime, filetime, filetime])
        self.image = _function(kernel, 'QueryFullProcessImageNameW', [wintypes.HANDLE, _UINT, wintypes.LPWSTR, pid_out])
        self.drive_type = _function(kernel, 'GetDriveTypeW', [wintypes.LPCWSTR], wintypes.UINT)
        self.open_token = _function(security, 'OpenProcessToken', [wintypes.HANDLE, _UINT, handle_out])
        self.token_info = _function(security, 'GetTokenInformation', [wintypes.HANDLE, ctypes.c_int, _PTR, _UINT, pid_out])
        self.sid_length = _function(security, 'GetLengthSid', [_PTR], _UINT)
        self.valid_sid = _function(security, 'IsValidSid', [_PTR])
        self.wts_entries = _function(sessions, 'WTSEnumerateProcessesW', [wintypes.HANDLE, _UINT, _UINT,
                                     ctypes.POINTER(ctypes.POINTER(_ProcessEntry)), pid_out])
        self.wts_free = _function(sessions, 'WTSFreeMemory', [_PTR], None)
        self.version_size = _function(version, 'GetFileVersionInfoSizeW', [wintypes.LPCWSTR, pid_out], _UINT)
        self.version_data = _function(version, 'GetFileVersionInfoW', [wintypes.LPCWSTR, _UINT, _UINT, _PTR])
        self.version_query = _function(version, 'VerQueryValueW', [_PTR, wintypes.LPCWSTR,
                                      ctypes.POINTER(_PTR), ctypes.POINTER(wintypes.UINT)])

    def _sid_bytes(self, sid):
        if not sid or not self.valid_sid(sid):
            raise DiscoveryError(_RETRY)
        size = self.sid_length(sid)
        if not 8 <= size <= 68:
            raise DiscoveryError(_RETRY)
        return ctypes.string_at(sid, size)

    def scope(self, process):
        token = wintypes.HANDLE()
        _ok(self.open_token(process, 0x0008, ctypes.byref(token)))
        try:
            session, required = _UINT(), _UINT()
            _ok(self.token_info(token, 12, ctypes.byref(session), ctypes.sizeof(session), ctypes.byref(required)))
            self.token_info(token, 1, None, 0, ctypes.byref(required))
            if not ctypes.sizeof(_PTR) <= required.value <= 1024:
                raise DiscoveryError(_RETRY)
            buffer = ctypes.create_string_buffer(required.value)
            _ok(self.token_info(token, 1, buffer, len(buffer), ctypes.byref(required)))
            return session.value, self._sid_bytes(_PTR.from_buffer(buffer).value)
        finally:
            self.close(token)

    def viewer(self):
        scope = self.scope(self.current_process())
        if scope[0] == 0:
            raise DiscoveryError('请在登录后的 Windows 桌面运行；服务会话不能自动发现交易终端。')
        return scope

    @contextmanager
    def entries(self):
        rows, count = ctypes.POINTER(_ProcessEntry)(), _UINT()
        _ok(self.wts_entries(None, 0, 1, ctypes.byref(rows), ctypes.byref(count)))
        try:
            yield (rows[index] for index in range(count.value))
        finally:
            self.wts_free(rows)

    def candidates(self, viewer):
        with self.entries() as entries:
            return [row.pid for row in entries if row.session == viewer[0] and row.name and row.name.casefold() == _NAME
                    and self._sid_bytes(row.sid) == viewer[1]]

    def _regular_local_image(self, path):
        candidate = Path(path)
        if not _image_name(path) or self.drive_type(candidate.anchor) != 3:
            return False
        for component in (*reversed(candidate.parents), candidate):
            info = component.lstat()
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
        return stat.S_ISREG(info.st_mode)

    def mt5_version(self, path):
        size = self.version_size(path, None)
        if not 1 <= size <= 1024 * 1024:
            return False
        buffer = ctypes.create_string_buffer(size)
        if not self.version_data(path, 0, size, buffer):
            return False

        def query(key, *, text=False):
            ptr, length = _PTR(), wintypes.UINT()
            if not self.version_query(buffer, key, ctypes.byref(ptr), ctypes.byref(length)) or not ptr.value:
                return '' if text else b''
            if text:
                return ctypes.wstring_at(ptr, min(length.value, 256)).rstrip('\0').strip().casefold()
            return ctypes.string_at(ptr, min(length.value, 1024))

        fixed = query('\\')
        if (len(fixed) < 24 or struct.unpack_from('<I', fixed)[0] != 0xFEEF04BD
                or struct.unpack_from('<I', fixed, 16)[0] >> 16 != 5):
            return False
        translations = query(r'\VarFileInfo\Translation')
        if len(translations) % 4:
            return False
        for lang, codepage in struct.iter_unpack('<HH', translations):
            prefix = f'\\StringFileInfo\\{lang:04x}{codepage:04x}\\'
            if (query(prefix + 'CompanyName', text=True).rstrip('.') in _PUBLISHERS
                    and query(prefix + 'OriginalFilename', text=True) in (_NAME, 'terminal.exe')):
                return True
        return False

    def inspect(self, pid, viewer, *, expected=None):
        handle = self.open_process(0x00101000, False, pid)
        if not handle:
            if ctypes.get_last_error() in (87, 1168):
                return None
            raise DiscoveryError(_RETRY)
        try:
            if self.wait(handle, 0) != 258 or self.scope(handle) != viewer:
                return None
            created, ended, kernel, user = (wintypes.FILETIME() for _ in range(4))
            _ok(self.times(handle, *(ctypes.byref(value) for value in (created, ended, kernel, user))))
            started = (created.dwHighDateTime << 32) | created.dwLowDateTime
            if not started or (expected and started != expected[1]):
                return None
            buffer = ctypes.create_unicode_buffer(32768)
            length = _UINT(len(buffer))
            _ok(self.image(handle, 0, buffer, ctypes.byref(length)))
            path = buffer.value
            if expected and ntpath.normcase(path) != ntpath.normcase(expected[0]):
                return None
            if not self._regular_local_image(path) or not self.mt5_version(path) or self.wait(handle, 0) != 258:
                return None
            return {'path': path, 'pid': pid, 'started': started}
        finally:
            self.close(handle)


@lru_cache(maxsize=1)
def _native():
    return _Windows()


def running_terminals() -> list[dict]:
    """枚举当前会话的候选，不按路径去重；业务身份最终由官方 MT5 接口回读核对。"""
    try:
        native = _native()
        viewer = native.viewer()
        result = []
        for pid in native.candidates(viewer):
            try:
                record = native.inspect(pid, viewer)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if record is not None:
                result.append(record)
        return sorted(result, key=lambda record: (ntpath.normcase(record['path']), record['pid']))
    except DiscoveryError:
        raise
    except (OSError, ValueError, AttributeError):
        raise DiscoveryError(_RETRY) from None


def is_running(path, pid, started) -> bool:
    """不扫描其他进程；用同一内核进程句柄核对用户、会话、创建时间和映像路径。"""
    if type(pid) is not int or not 0 < pid < 2**32 or type(started) is not int or not 0 < started < 2**64:
        return False
    try:
        path = os.fspath(path)
        if not _image_name(path):
            return False
        native = _native()
        return native.inspect(pid, native.viewer(), expected=(path, started)) is not None
    except (OSError, ValueError, TypeError, AttributeError):
        return False
