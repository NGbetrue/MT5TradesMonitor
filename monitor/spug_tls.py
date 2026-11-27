"""Spug 专用的 TLS 上下文及可存入通知记录的诊断。"""

import ssl
import sys


REASONS = {
    'tls': 'TLS 证书验证失败，请核对 VPS 时间和受信任的证书',
    'tls_time': '证书已过期或尚未生效，请核对 VPS 日期、时间和时区',
    'tls_host': '证书与 push.spug.cc 域名不匹配，请检查 DNS 或 HTTPS 代理',
    'tls_chain': '证书链不完整或不受系统信任，请检查系统根证书更新及 HTTPS 代理',
    'tls_revoked': '证书已吊销，请勿继续使用此连接',
    'tls_revocation': '无法核实证书的吊销状态，请检查证书验证服务是否可访问',
    'tls_handshake': 'TLS 握手失败，请检查出站网络、TLS 版本及 HTTPS 代理',
    'tls_backend': '安全连接组件不可用，请重新完整解压或安装软件',
}


class ContextUnavailable(ValueError):
    pass


def create_context():
    try:
        if sys.platform == 'win32':
            from truststore import SSLContext

            context = SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        else:
            context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = True
        return context
    except (ImportError, OSError, ValueError, RuntimeError, AttributeError):
        raise ContextUnavailable(REASONS['tls_backend']) from None


def verification_reason(error):
    """truststore Windows 返回链策略 HRESULT，其他平台通常返回 OpenSSL X509 错误码。"""
    native = False
    code = getattr(error, 'verify_code', None)
    if not isinstance(code, int):
        code = getattr(error, 'winerror', None)
        native = True
    if not isinstance(code, int):
        return 'tls' if isinstance(error, ssl.SSLCertVerificationError) else None
    code &= 0xFFFFFFFF
    if native and code < 0x80000000:
        return None
    if code in (0x800B0101, 0x800B0102, 0x80090328, 9, 10):
        return 'tls_time'
    if code in (0x800B010F, 0x80090322, 62, 64):
        return 'tls_host'
    if code in (0x800B010C, 0x80092010, 23):
        return 'tls_revoked'
    if code in (0x800B010E, 0x80092011, 0x80092012, 0x80092013, 3, 11, 12, 33):
        return 'tls_revocation'
    if code in (0x800B0109, 0x800B010A, 0x800B0111, 0x80090325, 2, 18, 19, 20, 21, 27, 28):
        return 'tls_chain'
    return 'tls' if isinstance(error, ssl.SSLCertVerificationError) else None
