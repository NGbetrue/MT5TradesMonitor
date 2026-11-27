"""发布电脑专用：使用 Windows 当前用户保管发布签名私钥；不会联网。"""

import argparse
import ctypes
from ctypes import wintypes
import getpass
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import uuid
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from monitor.notify import _dpapi
from scripts import release_sign


PUBLISHER = 'MT5TradesMonitor-Publisher'
STORE = 'signing-v1'
PRIVATE, PIN, WRAPPED = 'release.pem', 'update-release.pub', 'passphrase.dpapi'
ENTROPY = b'MT5TradesMonitor/publisher/release-signing/v1'


def _path(value):
    path = Path(value)
    if '..' in path.parts:
        raise ValueError('不能使用包含父目录跳转的路径。')
    path = path.absolute()
    if not re.fullmatch(r'[a-zA-Z]:', path.drive) or any(
            part != part.rstrip(' .') or ':' in part or Path(part).is_reserved() for part in path.parts[1:]):
        raise ValueError('只支持本机磁盘上的普通文件和目录。')
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                (part == path and stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise ValueError('密钥、备份和公钥的路径不能使用链接或重解析点。')
    return path


def _dll(name, types, result):
    library, symbol = name.split('.')
    function = getattr(ctypes.WinDLL(library, use_last_error=True), symbol)
    function.argtypes, function.restype = types, result
    return function


def _user_sid():
    executable = Path(os.environ['SystemRoot']) / 'System32' / 'whoami.exe'
    reply = subprocess.check_output([str(executable), '/user', '/fo', 'csv', '/nh'],
                                    creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL)
    found = re.findall(rb'"(S-1-(?:[0-9]+-)*[0-9]+)"', reply)
    if len(found) != 1:
        raise ValueError('无法确认 Windows 当前用户的安全标识。')
    return found[0].decode('ascii')


def _secure_dir(path, sid, *, create):
    pointer = ctypes.c_void_p
    dword = wintypes.DWORD
    pptr = ctypes.POINTER(pointer)
    local_free = _dll('kernel32.LocalFree', [pointer], pointer)
    if create and not path.exists():
        class SecurityAttributes(ctypes.Structure):
            _fields_ = [('length', dword), ('descriptor', pointer), ('inherit', wintypes.BOOL)]

        convert = _dll('advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW',
                       [wintypes.LPCWSTR, dword, pptr, pointer], wintypes.BOOL)
        make = _dll('kernel32.CreateDirectoryW', [wintypes.LPCWSTR, ctypes.POINTER(SecurityAttributes)], wintypes.BOOL)
        descriptor = pointer()
        sddl = f'O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)'
        if not convert(sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            security = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
            if not make(str(path), ctypes.byref(security)) and ctypes.get_last_error() != 183:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            local_free(descriptor)
    if not _path(path).is_dir():
        raise ValueError('未找到已初始化的专用签名目录。')
    get_security = _dll('advapi32.GetNamedSecurityInfoW', [wintypes.LPCWSTR, dword, dword, pptr, pptr, pptr, pptr, pptr], dword)
    render = _dll('advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW',
                  [pointer, dword, dword, pptr, pointer], wintypes.BOOL)
    sid_string = _dll('advapi32.ConvertSidToStringSidW', [pointer, pptr], wintypes.BOOL)
    descriptor, text, owner, owner_text = pointer(), pointer(), pointer(), pointer()
    error = get_security(str(path), 1, 5, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        if not render(descriptor, 1, 4, ctypes.byref(text), None) or not sid_string(owner, ctypes.byref(owner_text)):
            raise ctypes.WinError(ctypes.get_last_error())
        actual = ctypes.wstring_at(text)
        if (ctypes.wstring_at(owner_text) != sid or not re.fullmatch(
                r'D:P(?:AI)?' + re.escape(f'(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)'), actual)):
            raise ValueError('签名目录不属于当前用户或访问控制不符，已停止；不会修改权限或更换密钥。')
    finally:
        for block in (owner_text, text, descriptor):
            if block:
                local_free(block)


def _location(*, create):
    if os.name != 'nt' or not os.environ.get('LOCALAPPDATA'):
        raise ValueError('此发布工具只支持 Windows 当前用户。')
    base = _path(os.environ['LOCALAPPDATA'])
    if not base.is_dir() or base.is_relative_to(ROOT):
        raise ValueError('发布者目录不可放在仓库里。')
    sid = _user_sid()
    publisher = _path(base / PUBLISHER)
    _secure_dir(publisher, sid, create=create)
    return _path(publisher / STORE), sid


def _read(path, limit=8192):
    with _path(path).open('rb') as source:
        data = source.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError('密钥材料缺失或大小无效。')
    return data


def _new_file(path, data):
    with _path(path).open('xb') as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def _unlock(folder, sid):
    _secure_dir(folder, sid, create=False)
    wrapped = _read(folder / WRAPPED)
    password = _dpapi(wrapped, ENTROPY, protect=False)
    if len(password) != 64:
        raise ValueError('发布者口令无效；没有修改密钥。')
    key = serialization.load_pem_private_key(_read(folder / PRIVATE), password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('不是 Ed25519 发布密钥。')
    pin = key.public_key().public_bytes_raw().hex().encode('ascii')
    if _read(folder / PIN, 68).strip() != pin:
        raise ValueError('保管的公私钥不匹配；不会重新生成。')
    return key, password, pin


def initialize(public):
    public = _path(public)
    folder, sid = _location(create=True)
    if public.name != PIN or public.is_relative_to(folder.parent) or not public.parent.is_dir():
        raise ValueError('公钥目标必须为独立的 update-release.pub 文件。')
    if not folder.exists():
        if public.exists():
            raise ValueError('已有发布公钥但无匹配的本地密钥；请恢复备份，不能轮换或覆盖。')
        stage = _path(folder.parent / ('.initializing-' + uuid.uuid4().hex))
        _secure_dir(stage, sid, create=True)
        try:
            password = secrets.token_hex(32).encode('ascii')
            _new_file(stage / WRAPPED, _dpapi(password, ENTROPY, protect=True))
            release_sign.keygen(stage / PRIVATE, stage / PIN, password)
            _unlock(stage, sid)
            stage.rename(folder)
        finally:
            if stage.is_dir():
                for owned in (PRIVATE, PIN, WRAPPED):
                    _path(stage / owned).unlink(missing_ok=True)
                stage.rmdir()
    _, _, pin = _unlock(folder, sid)
    if public.exists():
        if _read(public, 68).strip() != pin:
            raise ValueError('项目已有公钥不匹配；不会覆盖或换钥。')
    else:
        _new_file(public, pin + b'\n')


def sign(archive, version):
    folder, sid = _location(create=False)
    _, password, _ = _unlock(folder, sid)
    release_sign.sign(_path(archive), version, folder / PRIVATE, password)


def backup(destination, password):
    destination = _path(destination)
    folder, sid = _location(create=False)
    if destination.is_relative_to(ROOT) or destination.is_relative_to(folder.parent) or len(password) < 12:
        raise ValueError('请选择仓库及本地密钥库外的备份位置，并使用长口令（至少 12 字节）。')
    key, _, _ = _unlock(folder, sid)
    _new_file(destination, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.BestAvailableEncryption(password)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest='command')
    commands.add_parser('init').add_argument('--public', required=True, type=Path)
    signing = commands.add_parser('sign')
    signing.add_argument('--archive', required=True, type=Path)
    signing.add_argument('--version', required=True)
    commands.add_parser('backup').add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'init':
            initialize(args.public)
        elif args.command == 'sign':
            sign(args.archive, args.version)
        else:
            if not sys.stdin.isatty():
                raise ValueError('请在交互终端中为备份输入口令。')
            password = getpass.getpass('离线备份口令：').encode('utf-8')
            if password != getpass.getpass('再次输入口令：').encode('utf-8'):
                raise ValueError('两次口令不一致。')
            backup(args.output, password)
    except (OSError, ValueError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f'未完成：{error}\n')
    print('已完成；签名私钥与口令未输出。')


if __name__ == '__main__':
    main()
