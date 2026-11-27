"""Spug 个人通道：显式选择目的地，文字与语音分别提交，每组最多发一次。"""

import contextlib
from dataclasses import dataclass
import http.client
import json
import posixpath
import re
import ssl
from urllib.parse import unquote_to_bytes, urlsplit

from . import spug_tls


class SpugError(ValueError):
    """可展示的本地诊断，不包含凭据、请求正文或服务端原文。"""


CHANNELS = ('wx_mp', 'voice', 'mail', 'app')
TITLES = {'loss': '浮亏告警', 'margin': '保证金告警', 'outage': '数据中断', 'test': '通知测试', 'config_test': '通知测试'}
GROUP_REASONS = {
    **spug_tls.REASONS, 'connect': '未能连接平台，请检查网络和 DNS', 'credentials': '凭据或渠道未获授权',
    'ip': '请检查 VPS 出口 IP 白名单', 'balance': '请检查 Spug 余额或套餐额度', 'binding': '请检查此通道的绑定和启用状态',
    'rate': '平台限频', 'rejected': '平台拒绝本次请求，请检查 IP 白名单、通道权限和余额', 'redirect': '已拒绝重定向',
    'reply': '平台未返回可确认回执', 'interrupted': '请求后连接中断',
    'revoked': '授权已撤销或凭据已变', 'stopped': '监控正在停止', 'verify': '无法复核本轮授权',
}
_HOST = 'push.spug.cc'
_ATOM = r'[A-Za-z0-9_-]{1,128}'
_CREDENTIAL = r'[A-Za-z0-9._~-]{1,2048}'
_LEGACY = re.compile(r'https://(?i:push\.spug\.cc)/send/(' + _ATOM + ')')
_XSEND = re.compile(r'https://(?i:push\.spug\.cc)/xsend/(' + _CREDENTIAL + ')')
_MAX_RESPONSE = 16 * 1024
_TIMEOUT = 8.0


@dataclass(frozen=True)
class XSendGroup:
    group: str
    status: str
    reason: str = ''
    request_id: str = ''


@dataclass(frozen=True)
class XSendReceipt:
    groups: tuple[XSendGroup, ...]


def validate_spug(config):
    """仅供读取或归档旧模板，不可用它发送。"""
    if isinstance(config, dict) and set(config) == {'url'} and isinstance(config['url'], str):
        match = _LEGACY.fullmatch(config['url'])
        if match:
            return {'url': 'https://' + _HOST + '/send/' + match.group(1)}
    raise SpugError('旧 Spug 通知模板地址无效；仅可保留原有的官方 /send/ 地址。')


def validate_xsend(config):
    if not isinstance(config, dict) or set(config) != {'token', 'channels'}:
        raise SpugError('Spug 个人通道只支持 Token/App Key 和显式勾选的通道。')
    token = config['token']
    if isinstance(token, str) and (match := _XSEND.fullmatch(token)):
        token = match.group(1)
    if not isinstance(token, str) or not re.fullmatch(_CREDENTIAL, token) or token in ('.', '..'):
        raise SpugError('请填写 Spug Token/App Key 或完整官方 /xsend/ 地址；不能使用旧模板、查询参数或其他地址。')
    channels = config['channels']
    if (not isinstance(channels, list) or not 1 <= len(channels) <= len(CHANNELS)
            or not all(isinstance(item, str) and item in CHANNELS for item in channels)
            or len(channels) != len(set(channels))):
        raise SpugError('请至少明确选择一个 Spug 通道；仅支持微信公众号、语音、邮件和 App，不支持重复、短信或默认通道。')
    return {'token': token, 'channels': [item for item in CHANNELS if item in channels]}


def reserved_for_voice(url):
    """官方旧模板与个人通道均不能借通用 Webhook 发送。亦用于尚在输入中的地址提示。"""
    try:
        endpoint = urlsplit(url)
        if endpoint.hostname != _HOST:
            return False
        path = endpoint.path.encode('ascii')
    except (AttributeError, UnicodeError, ValueError, TypeError):
        return False
    while b'%' in path:
        decoded = unquote_to_bytes(path)
        if decoded == path:
            break
        path = decoded
    path = posixpath.normpath(path.replace(b'\\', b'/')).lower().lstrip(b'/')
    return path.split(b'/', 1)[0] in (b'send', b'xsend')


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _parse_reply(response, token):
    raw = response.read(_MAX_RESPONSE + 1)
    if len(raw) > _MAX_RESPONSE:
        raise ValueError
    result = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys)
    if not isinstance(result, dict):
        raise ValueError
    request_id = result.get('request_id')
    if (not isinstance(request_id, str) or not re.fullmatch(_ATOM, request_id) or token.lower() == request_id.lower()
            or (len(token) >= 6 and token.lower() in request_id.lower())):
        request_id = ''
    code = result.get('code')
    code = code if type(code) is int and abs(code) <= 99999999 else None
    return code, request_id, _reason(code, result.get('msg'))


def _reason(code, message=None):
    if isinstance(message, str):
        for words, reason in ((('白名单', 'IP限制', 'IP 限制'), 'ip'), (('余额', '额度', '资源包', '欠费'), 'balance'),
                              (('未绑定', '绑定', '未开通', '未开启', '未启用'), 'binding'), (('限频', '限流', '频繁', '频率'), 'rate'),
                              (('无权限', '权限不足', '未授权', '无权', '无效凭证'), 'credentials')):
            if any(word in message for word in words):
                return reason
    if code in (401, 403):
        return 'credentials'
    if code == 429:
        return 'rate'
    return 'rejected'


def _read_group(response, token, group):
    status = response.status
    if type(status) is not int or not 100 <= status <= 599:
        return XSendGroup(group, 'unknown', 'reply')
    try:
        code, request_id, reason = _parse_reply(response, token)
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        code, request_id, reason = None, '', 'rejected'
    if 300 <= status < 400:
        return XSendGroup(group, 'unknown', 'redirect', request_id)
    if 400 <= status < 500 and status not in (408, 409):
        return XSendGroup(group, 'failed', reason if reason != 'rejected' else _reason(status), request_id)
    if status != 200 or code is None:
        return XSendGroup(group, 'unknown', 'reply', request_id)
    if code != 200:
        return XSendGroup(group, 'failed', reason, request_id)
    if not request_id:
        return XSendGroup(group, 'unknown', 'reply')
    return XSendGroup(group, 'accepted', request_id=request_id)


class _ConnectFailure(SpugError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__('Spug：' + GROUP_REASONS[reason] + '。')


@contextlib.contextmanager
def _verified_connection():
    connection = None
    try:
        try:
            context = spug_tls.create_context()
        except spug_tls.ContextUnavailable:
            raise _ConnectFailure('tls_backend') from None
        try:
            connection = http.client.HTTPSConnection(_HOST, timeout=_TIMEOUT, context=context)
            connection.connect()
        except (OSError, http.client.HTTPException) as error:
            reason = spug_tls.verification_reason(error)
            raise _ConnectFailure(reason or ('tls_handshake' if isinstance(error, ssl.SSLError) else 'connect')) from None
        except (ValueError, RuntimeError, AttributeError):
            raise _ConnectFailure('tls_handshake') from None
        yield connection
    finally:
        if connection is not None:
            with contextlib.suppress(OSError, http.client.HTTPException):
                connection.close()


def check_tls() -> str:
    """手动自检：只完成固定域名的 TLS 握手，不读取凭据或发送 HTTP。"""
    with _verified_connection():
        return '已验证 push.spug.cc 的 TLS 证书和域名；未读取凭据、未发送通知。'


def _post(token, group, payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    try:
        with _verified_connection() as connection:
            try:
                connection.request('POST', '/xsend/' + token, body=body, headers={'Content-Type': 'application/json; charset=utf-8'})
                return _read_group(connection.getresponse(), token, group)
            except (OSError, http.client.HTTPException):
                return XSendGroup(group, 'unknown', 'interrupted')
    except _ConnectFailure as error:
        return XSendGroup(group, 'failed', error.reason)


def send_xsend(config, title, text, *, gate=None):
    config = validate_xsend(config)
    if not isinstance(title, str) or title not in TITLES.values():
        raise SpugError('Spug 仅允许预设的简短告警标题，未发送。')
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        raise SpugError('Spug 文字通知正文为空或过长，未发送。')
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        raise SpugError('Spug 文字通知正文格式不正确，未发送。') from None
    channels = config['channels']
    packets = []
    text_channels = '|'.join(item for item in channels if item != 'voice')
    if text_channels:
        packets.append(('text', {'title': title, 'content': text, 'channel': text_channels}))
    if 'voice' in channels:
        packets.append(('voice', {'title': title, 'channel': 'voice'}))
    results = []
    for group, payload in packets:
        if results and gate is not None:
            try:
                reason = gate()
            except Exception:
                reason = 'verify'
            if reason != '':
                results.append(XSendGroup(group, 'skipped', reason if reason in ('revoked', 'stopped') else 'verify'))
                continue
        results.append(_post(config['token'], group, payload))
    return XSendReceipt(tuple(results))
