"""飞书、企业微信和自定义 Webhook，仅向已配置的 HTTPS 地址 POST JSON。"""

import base64
import contextlib
from dataclasses import dataclass
import hmac
import http.client
import ipaddress
import json
import math
import re
import time
from urllib.parse import unquote_to_bytes, urlsplit


class WebhookError(ValueError):
    """给用户的本地诊断；不包含配置、服务器正文或原始异常。"""


DEFAULT_TEMPLATE = '{"text":"{{text}}"}'
_MARKER = '{{text}}'
_FEISHU = 'open.feishu.cn'
_WECOM = 'qyapi.weixin.qq.com'
_FEISHU_PREFIX = '/open-apis/bot/v2/hook/'
_WECOM_PATH = '/cgi-bin/webhook/send'
_TOKEN = r'[A-Za-z0-9_-]{1,128}'
_AUTHORITY = re.compile(r'(\[[0-9A-Fa-f:.]+\]|[a-zA-Z0-9.-]+)(?::([1-9][0-9]{0,4}))?')
_DNS_LABEL = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')
_RESOURCE = re.compile(r"[A-Za-z0-9!$&'()*+,;=.:/?@_%~\[\]-]*")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~A-Za-z0-9-]{1,128}")
_BLOCKED_HEADERS = frozenset(('host', 'connection', 'keep-alive', 'te', 'trailer', 'transfer-encoding',
                              'upgrade', 'expect', 'via', 'forwarded', 'x-forwarded', 'x-real-ip',
                              'x-original-url', 'x-rewrite-url', 'x-http-method', 'x-http-method-override',
                              'x-method-override', 'content-length', 'content-type', 'content-encoding',
                              'accept-encoding'))
_MAX_RESPONSE = 32 * 1024
_URL_ERROR = '请输入完整、无歧义的 HTTPS Webhook；不要含用户名密码、片段、空白或控制字符。非 ASCII 请使用标准网址编码。'


@dataclass(frozen=True, repr=False)
class _Endpoint:
    url: str
    host: str
    port: int
    target: str
    protocol: str


def _endpoint(url):
    if (not isinstance(url, str) or not 1 <= len(url) <= 4096 or not url.isascii()
            or not url.isprintable() or any(char in url for char in (' ', '\\', '#'))):
        raise WebhookError(_URL_ERROR)
    try:
        parts = urlsplit(url)
    except ValueError:
        raise WebhookError(_URL_ERROR) from None
    match = _AUTHORITY.fullmatch(parts.netloc)
    if parts.scheme != 'https' or not match:
        raise WebhookError(_URL_ERROR)
    authority, explicit_port = match.groups()
    port = int(explicit_port) if explicit_port else 443
    resource = (parts.path or '/') + (('?' + parts.query) if '?' in url else '')
    if (port > 65535 or not _RESOURCE.fullmatch(resource) or re.search(r'%(?![A-Fa-f0-9]{2})', resource)
            or re.search(r'%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)', resource, re.I)):
        raise WebhookError(_URL_ERROR)
    path_bytes = unquote_to_bytes(parts.path)
    if path_bytes.startswith(b'//') or any(segment in (b'.', b'..') for segment in path_bytes.split(b'/')):
        raise WebhookError(_URL_ERROR)
    if authority.startswith('['):
        try:
            host = str(ipaddress.IPv6Address(authority[1:-1]))
        except ValueError:
            raise WebhookError(_URL_ERROR) from None
        normal_authority = '[' + host + ']'
    else:
        host = authority.lower()
        labels = host.split('.')
        if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels):
            raise WebhookError(_URL_ERROR)
        if all(re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]+)', label) for label in labels):
            try:
                ipaddress.IPv4Address(host)
            except ValueError:
                raise WebhookError(_URL_ERROR) from None
        normal_authority = host
    protocol = 'custom'
    hook_family = _FEISHU_PREFIX.encode('ascii')
    if host == _FEISHU and (path_bytes == hook_family[:-1] or path_bytes.startswith(hook_family)):
        if port != 443 or not re.fullmatch(_FEISHU_PREFIX + _TOKEN, resource):
            raise WebhookError('飞书 Webhook 格式不正确，请重新复制群机器人提供的完整地址。')
        protocol = 'feishu'
    elif host == _WECOM and path_bytes.rstrip(b'/') == _WECOM_PATH.encode('ascii'):
        if port != 443 or not re.fullmatch(re.escape(_WECOM_PATH) + r'\?key=' + _TOKEN, resource):
            raise WebhookError('企业微信 Webhook 格式不正确，请复制群机器人提供的完整地址及 key 参数。')
        protocol = 'wecom'
    if explicit_port:
        normal_authority += ':' + str(port)
    return _Endpoint('https://' + normal_authority + resource, host, port, resource, protocol)


def detect_protocol(url):
    """本地识别完整地址；非法地址抛 ValueError，不查询 DNS、不联网。"""
    return _endpoint(url).protocol


def _secret(value):
    if not isinstance(value, str) or len(value) > 512 or (value and not value.isprintable()):
        raise WebhookError('飞书签名密钥格式不正确。')
    return value.strip()


def validate_feishu(config):
    url = config.get('url', '')
    if not isinstance(url, str) or not re.fullmatch(r'https://(?i:open\.feishu\.cn)' + _FEISHU_PREFIX + _TOKEN, url):
        raise WebhookError('请从飞书群自定义机器人复制完整的 HTTPS Webhook（open.feishu.cn）。')
    return {'url': _endpoint(url).url, 'secret': _secret(config.get('secret', ''))}


def _json_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('duplicate JSON key')
        result[name] = value
    return result


def _invalid_number(_):
    raise ValueError('non-finite JSON number')


def _template_tree(template):
    if not isinstance(template, str) or len(template) > 8192:
        raise WebhookError('自定义报文须为不超过 8 KiB 的 JSON 文本。')
    try:
        if len(template.encode('utf-8')) > 8192:
            raise ValueError
        root = json.loads(template, object_pairs_hook=_json_object, parse_constant=_invalid_number)
        pending = [(root, 0)]
        count = 0
        while pending:
            value, depth = pending.pop()
            if depth > 32:
                raise ValueError
            if isinstance(value, dict):
                for key, child in value.items():
                    key.encode('utf-8')
                    if _MARKER in key:
                        raise WebhookError('请把 {{text}} 放在 JSON 字符串值中，不要用作字段名。')
                    pending.append((child, depth + 1))
            elif isinstance(value, list):
                pending.extend((child, depth + 1) for child in value)
            elif isinstance(value, str):
                value.encode('utf-8')
                count += value.count(_MARKER)
            elif isinstance(value, float) and not math.isfinite(value):
                raise ValueError
        if not 1 <= count <= 16:
            raise WebhookError('自定义 JSON 必须在字符串值中放入 {{text}}，最多可使用 16 次。')
        return root
    except WebhookError:
        raise
    except (ValueError, RecursionError):
        raise WebhookError('自定义报文不是有效的 UTF-8 JSON，或超过长度/嵌套限制；请检查报文格式。') from None


def _headers(values):
    if not isinstance(values, dict) or len(values) > 16:
        raise WebhookError('自定义请求头须为不超过 16 项的名称和值。')
    used = set()
    total = 0
    for name, value in values.items():
        if (not isinstance(name, str) or not _HEADER_NAME.fullmatch(name) or not isinstance(value, str)
                or not value or not value.isascii() or not value.isprintable() or value != value.strip()):
            raise WebhookError('自定义请求头无效；只接受可打印 ASCII，不允许换行、空值或首尾空白。')
        key = name.lower().replace('_', '-')
        if key in used or key in _BLOCKED_HEADERS or key.startswith(('proxy-', 'forwarded-', 'x-forwarded-')):
            raise WebhookError('不允许重复请求头，或覆盖主机、转发信息、HTTP 方法、连接及报文格式请求头。')
        used.add(key)
        total += len(name) + len(value)
    if total > 4096:
        raise WebhookError('自定义请求头的总长度不能超过 4 KiB。')
    return dict(values)


def validate_webhook(config):
    if not isinstance(config, dict) or set(config) - {'url', 'protocol', 'secret', 'template', 'headers'}:
        raise WebhookError('Webhook 配置含不支持的选项。仅支持 HTTPS POST JSON。')
    endpoint = _endpoint(config.get('url', ''))
    protocol = config.get('protocol', 'auto')
    if protocol not in ('auto', 'wecom', 'feishu', 'custom'):
        raise WebhookError('请选择自动识别、飞书、企业微信或自定义 Webhook。')
    if protocol not in ('auto', endpoint.protocol):
        raise WebhookError('协议与地址不符；飞书及企业微信群机器人须使用对应的官方地址与协议。')
    secret = _secret(config.get('secret', ''))
    if secret and endpoint.protocol != 'feishu':
        raise WebhookError('只有飞书协议可以配置飞书签名密钥；不会向其他地址发送密钥或签名。')
    template, headers = config.get('template', ''), _headers(config.get('headers', {}))
    if endpoint.protocol == 'custom':
        template = DEFAULT_TEMPLATE if template == '' else template
        _template_tree(template)
    elif template != '' or headers:
        raise WebhookError('自定义报文和请求头只适用于自定义 Webhook；内置群机器人使用官方格式。')
    return {'url': endpoint.url, 'protocol': endpoint.protocol, 'secret': secret, 'template': template, 'headers': headers}


def _substitute(value, text):
    if isinstance(value, str):
        return value.replace(_MARKER, text)
    if isinstance(value, list):
        return [_substitute(child, text) for child in value]
    if isinstance(value, dict):
        return {name: _substitute(child, text) for name, child in value.items()}
    return value


def _payload(config, text):
    if config['protocol'] == 'custom':
        return _substitute(_template_tree(config['template']), text)
    if config['protocol'] == 'wecom':
        return {'msgtype': 'text', 'text': {'content': text}}
    message = {'msg_type': 'text', 'content': {'text': text}}
    if config['secret']:
        stamp = str(int(time.time()))
        key = (stamp + '\n' + config['secret']).encode('utf-8')
        signature = base64.b64encode(hmac.digest(key, b'', 'sha256')).decode('ascii')
        message.update(timestamp=stamp, sign=signature)
    return message


def _accepted(response, protocol):
    label = {'feishu': '飞书', 'wecom': '企业微信', 'custom': 'Webhook'}[protocol]
    status = response.status
    if type(status) is not int or not 100 <= status <= 599:
        raise WebhookError(f'投递结果未知：未取得有效的{label} HTTP 状态，请向收件方核对。')
    if 300 <= status < 400:
        raise WebhookError(f'投递结果未知：{label}接口返回重定向，已拒绝跳转；请核对地址及接收情况。')
    if status == 429:
        raise WebhookError(f'{label}请求过于频繁（HTTP 429），请稍后检查发送记录。')
    if 400 <= status < 500 and status != 408:
        raise WebhookError(f'{label}接口拒绝请求（HTTP {status}），请检查地址、凭据、权限及服务商限制。')
    if not 200 <= status < 300 or (protocol != 'custom' and status != 200):
        raise WebhookError(f'投递结果未知：{label}接口返回 HTTP {status}，无法确认是否已处理；请向收件方核对。')
    if protocol == 'custom':
        return
    try:
        raw = response.read(_MAX_RESPONSE + 1)
        if len(raw) > _MAX_RESPONSE:
            raise ValueError
        result = json.loads(raw.decode('utf-8'), object_pairs_hook=_json_object, parse_constant=_invalid_number)
        code = result.get('code' if protocol == 'feishu' else 'errcode') if isinstance(result, dict) else None
        if type(code) is not int or abs(code) > 9999999:
            raise ValueError
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise WebhookError(f'投递结果未知：未取得有效的{label}机器人结果码，请在授权群中核对。') from None
    if code:
        hint = '关键词、IP 白名单、签名及 VPS 时间' if protocol == 'feishu' else '机器人是否可用、地址及频率限制'
        raise WebhookError(f'{label}机器人拒绝（错误码 {code}），请检查{hint}。')


def send_validated(config, text, *, context, timeout):
    """config 来自 validate_webhook 或旧版飞书规范化配置；每次只向一个地址请求一次。"""
    endpoint = _endpoint(config['url'])
    body = json.dumps(_payload(config, text), ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    connection = http.client.HTTPSConnection(endpoint.host, port=endpoint.port, context=context, timeout=timeout)
    try:
        connection.connect()
        try:
            connection.request('POST', endpoint.target, body=body,
                               headers={'Content-Type': 'application/json; charset=utf-8', **config.get('headers', {})})
            response = connection.getresponse()
        except (OSError, http.client.HTTPException, ValueError):
            raise WebhookError('投递结果未知：Webhook 请求期间连接中断或未收到响应；请向收件方核对。') from None
        _accepted(response, config['protocol'])
    finally:
        with contextlib.suppress(OSError, http.client.HTTPException):
            connection.close()
