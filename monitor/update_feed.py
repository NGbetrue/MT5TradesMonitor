"""从固定的公开 GitHub 仓库获取签名整包；不启动程序，不改动用户数据库。"""

import hashlib
import json
import os
import re
import socket
import ssl
import stat
import tempfile
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import tls


REPOSITORY = 'NGbetrue/MT5TradesMonitor'
MANIFEST_NAME = 'update-manifest.json'
SIGNATURE_NAME = 'update-manifest.sig'
MAX_ARCHIVE = 512 * 1024 * 1024
_MAX_MANIFEST = 8192
_MAX_API = 1024 * 1024
_CHUNK = 256 * 1024
_NUMBER = r'(?:0|[1-9][0-9]{0,5})'
_VERSION = re.compile(rf'{_NUMBER}\.{_NUMBER}\.{_NUMBER}')
_RELEASES = f'https://api.github.com/repos/{REPOSITORY}/releases'
_LATEST, _PILOT = _RELEASES + '/latest', _RELEASES + '?per_page=10'
_REPO_PROBE = _RELEASES + '?per_page=1'
_ASSETS = f'https://github.com/{REPOSITORY}/releases/download/'
_CDN = {'release-assets.githubusercontent.com', 'objects.githubusercontent.com', 'github-releases.githubusercontent.com'}


class UpdateError(ValueError):
    """不包含令牌、下载临时地址或本机数据，可直接展示。"""


class UpdateCancelled(UpdateError):
    pass


class _NotFound(UpdateError):
    pass


@dataclass(frozen=True)
class DownloadedUpdate:
    version: str
    archive: Path
    size: int
    sha256: str


def _version(value):
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise UpdateError('版本号不受支持；应为三段数字，例如 2.9.0。')
    return tuple(map(int, value.split('.')))


def archive_name(version):
    _version(version)
    return f'MT5TradesMonitor-{version}-win-x64.zip'


def _check_content(size, sha256):
    if type(size) is not int or not 0 < size <= MAX_ARCHIVE:
        raise UpdateError('签名清单中的更新包大小无效或超过 512 MiB。')
    if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
        raise UpdateError('签名清单中的 SHA-256 校验值无效。')


def manifest_bytes(version: str, size: int, sha256: str) -> bytes:
    """发布端签名这些原始字节，旁置签名为原始的 64 字节 Ed25519 签名。"""
    _check_content(size, sha256)
    document = dict(schema=1, application='MT5TradesMonitor', platform='win-x64', version=version,
                    filename=archive_name(version), size=size, sha256=sha256)
    return (json.dumps(document, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def _json(raw):
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError
        return fields

    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise UpdateError('发布信息不是可识别的 JSON。') from None


def _public_key():
    from .update_trust import public_key_bytes
    return public_key_bytes()


def _authenticate(raw, signature, version):
    try:
        key = Ed25519PublicKey.from_public_bytes(_public_key())
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise UpdateError('此程序未配置可用的更新公钥，不能安装更新。') from None
    try:
        key.verify(signature, raw)
    except (InvalidSignature, ValueError):
        raise UpdateError('更新清单的签名验证失败；不会安装。') from None
    document = _json(raw)
    if (not isinstance(document, dict)
            or document.keys() != {'schema', 'application', 'platform', 'version', 'filename', 'size', 'sha256'}
            or type(document['schema']) is not int or document['schema'] != 1
            or document['application'] != 'MT5TradesMonitor' or document['platform'] != 'win-x64'
            or document['version'] != version or document['filename'] != archive_name(version)):
        raise UpdateError('签名清单与此程序、发布版本或 Windows x64 平台不符。')
    _check_content(document['size'], document['sha256'])
    return document['size'], document['sha256']


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise UpdateCancelled('更新已取消，原程序未变更。')


def _endpoint(url):
    if (not isinstance(url, str) or len(url) > 16384 or not url.isascii() or '\\' in url
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
        return None
    if url in (_LATEST, _PILOT, _REPO_PROBE):
        return 'api'
    if url.startswith(_ASSETS):
        tag, separator, name = url.removeprefix(_ASSETS).partition('/')
        if separator and tag.startswith('v') and _VERSION.fullmatch(tag[1:]):
            if name in (MANIFEST_NAME, SIGNATURE_NAME, archive_name(tag[1:])):
                return 'asset'
    try:
        parts = urlsplit(url)
        if (parts.scheme == 'https' and parts.hostname in _CDN and parts.port in (None, 443)
                and parts.username is None and parts.password is None and not parts.fragment):
            return 'cdn'
    except ValueError:
        pass
    return None


def _redirect_allowed(source, target):
    return _endpoint(source) in ('asset', 'cdn') and _endpoint(target) == 'cdn'


class _GithubRedirect(HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _redirect_allowed(req.full_url, newurl):
            raise UpdateError('更新下载跳转到了不受信任的地址，已中止。')
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        try:
            hops = getattr(req, '_update_redirects', 0) + 1
            if hops > self.max_redirections:
                raise UpdateError('更新下载跳转次数过多。')
            new = self.redirect_request(req, fp, code, msg, headers, headers.get('Location', ''))
            new._update_redirects = hops
        finally:
            fp.close()
        return self.parent.open(new, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _github_opener():
    return build_opener(_GithubRedirect(), HTTPSHandler(context=tls.create_context()))


def _open(url):
    kind = _endpoint(url)
    if kind not in ('asset', 'api'):
        raise UpdateError('更新来源无效。')
    accept = 'application/vnd.github+json' if kind == 'api' else 'application/octet-stream'
    req = Request(url, headers={'Accept': accept, 'Accept-Encoding': 'identity', 'User-Agent': 'MT5TradesMonitor-Updater'})
    return _github_opener().open(req, timeout=10)


def _network_error(url, error):
    if _endpoint(url) == 'api':
        stage = '查询版本（GitHub API）'
    elif url.endswith('/' + MANIFEST_NAME):
        stage = '下载更新清单'
    elif url.endswith('/' + SIGNATURE_NAME):
        stage = '下载清单签名'
    else:
        stage = '下载安装包'
    while isinstance(error, URLError) and isinstance(error.reason, Exception) and error.reason is not error:
        error = error.reason
    reason = tls.verification_reason(error)
    if reason:
        detail = tls.REASONS[reason]
    elif isinstance(error, tls.ContextUnavailable):
        detail = tls.REASONS['tls_backend']
    elif isinstance(error, ssl.SSLError):
        detail = tls.REASONS['tls_handshake']
    elif isinstance(error, socket.gaierror):
        detail = '域名解析失败，请检查 DNS 和代理设置'
    elif isinstance(error, TimeoutError):
        detail = '连接超时，请检查出站网络和代理设置'
    else:
        detail = '网络连接失败，请检查出站网络和代理设置'
    return UpdateError(f'{stage}失败：{detail}。')


@contextmanager
def _response(url, cancel):
    _cancelled(cancel)
    try:
        reply = _open(url)
    except HTTPError as error:
        with error:
            if error.code == 404:
                raise _NotFound('GitHub 未找到对应发布或更新资产。') from None
            if error.code in (403, 429):
                raise UpdateError('GitHub 拒绝请求或暂时限流，请稍后再试。') from None
            raise UpdateError(f'GitHub 返回 HTTP {error.code}，更新未完成。') from None
    except (OSError, HTTPException, tls.ContextUnavailable) as error:
        raise _network_error(url, error) from None
    with reply:
        if reply.status != 200 or (reply.geturl() != url and not _redirect_allowed(url, reply.geturl())):
            raise UpdateError('更新服务返回了意外的响应，未使用该文件。')
        yield reply


def _chunks(reply, limit, cancel, *, url, exact=None):
    if reply.headers.get('Content-Encoding', 'identity').lower() != 'identity':
        raise UpdateError('更新服务返回了不支持的编码。')
    declared = reply.headers.get('Content-Length')
    if declared is not None:
        if not re.fullmatch(r'[0-9]{1,10}', declared) or int(declared) > limit:
            raise UpdateError('更新响应的长度无效或超过限制。')
        declared = int(declared)
        if exact is not None and declared != exact:
            raise UpdateError('更新文件的下载长度与预期不符。')
    deadline = time.monotonic() + (1800 if limit > _MAX_API else 45)
    received = 0
    while True:
        _cancelled(cancel)
        if time.monotonic() >= deadline:
            raise UpdateError('下载超时，原程序未变更。')
        try:
            chunk = reply.read1(min(_CHUNK, limit - received + 1))
        except (OSError, HTTPException) as error:
            raise _network_error(url, error) from None
        if not chunk:
            break
        received += len(chunk)
        if received > limit:
            raise UpdateError('更新文件超过允许的长度。')
        yield chunk
    if (exact is not None and received != exact) or (declared is not None and received != declared):
        raise UpdateError('更新文件下载不完整。')


def _small(url, limit, cancel):
    with _response(url, cancel) as reply:
        return b''.join(_chunks(reply, limit, cancel, url=url))


def _release_version(release, *, pilot):
    if (not isinstance(release, dict) or type(release.get('draft')) is not bool
            or type(release.get('prerelease')) is not bool or not isinstance(release.get('tag_name'), str)):
        raise UpdateError('GitHub 发布信息不完整。')
    tag = release['tag_name']
    if not release['draft'] and (pilot or not release['prerelease']) and tag.startswith('v') and _VERSION.fullmatch(tag[1:]):
        return tag[1:]
    return None


def _find(channel, cancel):
    if channel == 'stable':
        try:
            release = _json(_small(_LATEST, _MAX_API, cancel))
        except _NotFound:
            if not isinstance(_json(_small(_REPO_PROBE, _MAX_API, cancel)), list):
                raise UpdateError('未能确认 GitHub 发布列表。') from None
            return None
        version = _release_version(release, pilot=False)
        if version is None:
            raise UpdateError('GitHub 正式版不是支持的发布版本。')
        return version
    if channel == 'pilot':
        releases = _json(_small(_PILOT, _MAX_API, cancel))
        if not isinstance(releases, list) or len(releases) > 10:
            raise UpdateError('GitHub 试点发布列表无效。')
        versions = [_release_version(item, pilot=True) for item in releases]
        return max((version for version in versions if version is not None), key=_version, default=None)
    raise UpdateError('未知更新渠道。')


def _checked_path(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise UpdateError('本机更新缓存路径无效；不使用链接或特殊文件。')
    return info


def _small_file(path, limit):
    info = _checked_path(path)
    if info.st_size > limit:
        raise UpdateError('更新清单或签名长度无效。')
    with path.open('rb') as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise UpdateError('更新清单或签名长度无效。')
    return raw


def _cached(directory, version, cancel=None):
    _checked_path(directory, directory=True)
    size, expected = _authenticate(_small_file(directory / MANIFEST_NAME, _MAX_MANIFEST),
                                   _small_file(directory / SIGNATURE_NAME, 64), version)
    archive = directory / archive_name(version)
    if _checked_path(archive).st_size != size:
        raise UpdateError('已下载的更新包不完整。')
    digest, received = hashlib.sha256(), 0
    with archive.open('rb') as source:
        while True:
            _cancelled(cancel)
            chunk = source.read(min(_CHUNK, size - received + 1))
            if not chunk:
                break
            received += len(chunk)
            if received > size:
                raise UpdateError('本机更新包大小已改变。')
            digest.update(chunk)
    if received != size or digest.hexdigest() != expected:
        raise UpdateError('本机更新包校验失败，请重新检查更新。')
    return DownloadedUpdate(version, archive, size, expected)


def verify_cached(cache_dir: Path, current_version: str, version: str) -> DownloadedUpdate:
    """安装前仅从指定版本的本地缓存重新读取清单、签名和整包。"""
    if _version(version) <= _version(current_version):
        raise UpdateError('只允许安装比当前版本更新的发布。')
    try:
        root = Path(cache_dir).absolute()
        _checked_path(root, directory=True)
        return _cached(root / version, version)
    except OSError:
        raise UpdateError('本机缺少可用的更新缓存，请重新检查更新。') from None


def _download(cache_dir, current_version, cancel, channel, progress):
    current = _version(current_version)
    _cancelled(cancel)
    version = _find(channel, cancel)
    if version is None or _version(version) <= current:
        return None
    url = f'{_ASSETS}v{version}/'
    raw = _small(url + MANIFEST_NAME, _MAX_MANIFEST, cancel)
    signature = _small(url + SIGNATURE_NAME, 64, cancel)
    size, expected = _authenticate(raw, signature, version)
    root = Path(cache_dir).absolute()
    root.mkdir(parents=True, exist_ok=True)
    _checked_path(root, directory=True)
    directory = root / version
    exists = os.path.lexists(directory)
    if exists:
        _checked_path(directory, directory=True)
        try:
            cached = _cached(directory, version, cancel)
        except UpdateCancelled:
            raise
        except (OSError, UpdateError):
            cached = None
        if cached is not None:
            if (cached.size, cached.sha256) != (size, expected):
                raise UpdateError('同一发布版本出现不同的签名包，请等待更高版本。')
            return cached
    name = archive_name(version)
    stage = Path(tempfile.mkdtemp(dir=root, prefix='.downloading-'))
    try:
        digest, received = hashlib.sha256(), 0
        if progress is not None:
            progress(0, size)
        archive_url = url + name
        with _response(archive_url, cancel) as reply, (stage / name).open('xb') as dest:
            for chunk in _chunks(reply, size, cancel, url=archive_url, exact=size):
                dest.write(chunk)
                digest.update(chunk)
                received += len(chunk)
                if progress is not None:
                    progress(received, size)
        if digest.hexdigest() != expected:
            raise UpdateError('更新包 SHA-256 校验失败；不会安装。')
        (stage / MANIFEST_NAME).write_bytes(raw)
        (stage / SIGNATURE_NAME).write_bytes(signature)
        _cancelled(cancel)
        if exists:
            _checked_path(directory, directory=True)
            for member in (name, MANIFEST_NAME, SIGNATURE_NAME):
                os.replace(stage / member, directory / member)
        else:
            stage.rename(directory)
        return DownloadedUpdate(version, directory / name, size, expected)
    finally:
        for member in (name, MANIFEST_NAME, SIGNATURE_NAME):
            with suppress(OSError):
                (stage / member).unlink(missing_ok=True)
        with suppress(OSError):
            stage.rmdir()


def check_and_download(cache_dir: Path, current_version: str, cancel, *, channel='stable', progress=None):
    """检查发布并后台下载。无更新返回 None；失败不会替换现有程序或有效的缓存包。"""
    try:
        return _download(cache_dir, current_version, cancel, channel, progress)
    except OSError:
        raise UpdateError('无法写入更新缓存，请检查目录权限、磁盘空间后重试。') from None
