"""本机凭据保险箱与出站通知。此模块不读取 MT5，不接受交易账号密码。"""

import contextlib
import ctypes
from ctypes import wintypes
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import smtplib
import socket
import sqlite3
import ssl
import tempfile
import threading
import time
from urllib.parse import urlsplit

from . import qq, spug, webhook


class DeliveryError(ValueError):
    """面向用户的错误，只含本地固定提示或经过限制的数字状态码。"""


_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", re.ASCII)
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_MAIL_LOCAL = re.compile(_ATOM + r"(?:\." + _ATOM + r")*", re.ASCII)
_IO_TIMEOUT = 8.0
_MAX_BLOB = 64 * 1024
_STORAGE_RETRY = 2.0


def _string(value, label, *, optional=False, strip=True, limit=512):
    if (not isinstance(value, str) or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise DeliveryError(f"{label}格式不正确。")
    if not optional and not value.strip():
        raise DeliveryError(f"请填写{label}。")
    return value.strip() if strip else value


def _hostname(value):
    return len(value) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in value.split("."))


def _mailbox(value, label):
    address = _string(value, label, limit=254)
    local, sep, domain = address.rpartition("@")
    if not (sep and len(local) <= 64 and _MAIL_LOCAL.fullmatch(local) and _hostname(domain)):
        raise DeliveryError(f"{label}只支持单个邮箱地址，不要填写姓名、空格或多个收件人。")
    return address


def validate(kind, config):
    """新建、普通保存及实际发送的严格校验。不进行联网探测。"""
    if kind == 'spug':
        raise DeliveryError('旧 Spug /send/ 模板已停用。请点「新增 Spug 直发」并单独授权。')
    config = normalize_config(kind, config)
    if kind == 'webhook' and spug.reserved_for_voice(config['url']):
        raise DeliveryError('Spug 官方推送地址不能用作通用 Webhook。请点「新增 Spug 直发」并单独授权。')
    return config


def normalize_config(kind, config):
    """校验配置结构，供加密存储、迁移或编辑回填。能读取不代表允许发送。"""
    if not isinstance(config, dict):
        raise DeliveryError("通知配置格式不正确，请重新配置。")
    if kind in ('spug', 'spug_xsend'):
        try:
            return spug.validate_xsend(config) if kind == 'spug_xsend' else spug.validate_spug(config)
        except spug.SpugError as error:
            raise DeliveryError(str(error)) from None
    if kind == "qq":
        try:
            return qq.validate_qq(config)
        except qq.QQError as error:
            raise DeliveryError(str(error)) from None
    if kind in ("feishu", "webhook"):
        try:
            if kind == 'feishu':
                return webhook.validate_feishu(config)
            return webhook.validate_webhook(config)
        except webhook.WebhookError as error:
            raise DeliveryError(str(error)) from None
    if kind != "smtp":
        raise DeliveryError("不支持此通知渠道。")
    host = _string(config.get("host", ""), "SMTP 服务器", limit=253)
    if not _hostname(host):
        raise DeliveryError("SMTP 服务器应填写主机名，不要带协议、路径或端口。")
    port = config.get("port")
    if not isinstance(port, (str, int)) or not re.fullmatch(r"[0-9]{1,5}", str(port)):
        raise DeliveryError("SMTP 端口须为 1 到 65535 的整数。")
    port = int(port)
    if not 1 <= port <= 65535:
        raise DeliveryError("SMTP 端口须为 1 到 65535 的整数。")
    security = config.get("security")
    if security not in ("ssl", "starttls"):
        raise DeliveryError("仅支持隐式 TLS 或 STARTTLS 加密，不支持明文 SMTP。")
    return {
        "host": host, "port": port, "security": security,
        "user": _string(config.get("user", ""), "SMTP 用户名"),
        "password": _string(config.get("password", ""), "SMTP 授权码", strip=False),
        "sender": _mailbox(config.get("sender", ""), "发件邮箱"),
        "recipient": _mailbox(config.get("recipient", ""), "收件邮箱"),
    }


def destination_changed(kind, before, after):
    """比较同一渠道的两份规范化配置。未明确为凭据的改动不得继承收件授权。"""
    allowed = {'smtp': 'password', 'qq': 'app_secret', 'feishu': 'secret'}.get(kind)
    if kind == 'webhook' and before.get('protocol') == after.get('protocol') == 'feishu':
        allowed = 'secret'
    return any(before.get(field) != after.get(field) for field in (before.keys() | after.keys()) if field != allowed)


def _destination_key(kind, config, *, manual_test=False):
    """账本仅接收地址摘要；同一次 Spug 手测还要区分获选通道组合。"""
    if kind == 'spug_xsend':
        identity = 'https://push.spug.cc/xsend/' + config['token']
        if manual_test:
            identity += '\0channels\0' + '|'.join(config['channels'])
    elif kind in ('webhook', 'feishu'):
        url = config['url']
        address = urlsplit(url)
        if address.port == 443:
            url = 'https://' + address.netloc.removesuffix(':443') + url[len('https://' + address.netloc):]
        identity = url
    elif kind == 'smtp':
        local, domain = config['recipient'].rsplit('@', 1)
        identity = 'smtp\0' + local + '@' + domain.lower()
    elif kind == 'qq':
        identity = 'qq\0' + config['app_id'] + '\0' + config['group_openid']
    else:
        raise DeliveryError('未识别到有效的通知目标，未发送。')
    return hashlib.sha256(identity.encode('utf-8')).hexdigest()


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data):
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    return _DataBlob(len(data), buf)


def _dpapi(data, entropy, *, protect):
    if os.name != "nt":
        raise DeliveryError("实盘通知凭据只能由 Windows 当前登录用户加密保存和读取。")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DataBlob)
    if protect:
        crypt = crypt32.CryptProtectData
        description = wintypes.LPCWSTR
    else:
        crypt = crypt32.CryptUnprotectData
        description = ctypes.POINTER(wintypes.LPWSTR)
    crypt.argtypes = [blob_ptr, description, blob_ptr, ctypes.c_void_p, ctypes.c_void_p,
                      wintypes.DWORD, blob_ptr]
    crypt.restype = wintypes.BOOL
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    incoming, salt, outgoing = _blob(data), _blob(entropy), _DataBlob()
    try:
        if not crypt(ctypes.byref(incoming), None, ctypes.byref(salt), None, None,
                     0x1, ctypes.byref(outgoing)):
            raise DeliveryError("Windows DPAPI 无法处理凭据；请使用保存时的 Windows 用户，或重新配置目标。")
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        ctypes.memset(incoming.data, 0, incoming.size)
        if outgoing.data:
            ctypes.memset(outgoing.data, 0, outgoing.size)
            local_free(outgoing.data)


class Vault:
    """不同目标使用独立 DPAPI 密文；不支持回退到明文。"""

    def __init__(self, folder):
        self.folder = Path(folder)

    def _location(self, target_id):
        if not isinstance(target_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target_id):
            raise DeliveryError("通知目标标识无效，请重新添加。")
        entropy = b"MT5TradesMonitor/vault/v1/" + target_id.encode("ascii")
        return self.folder / (hashlib.sha256(entropy).hexdigest() + ".dpapi"), entropy

    def save(self, target_id, kind, config):
        self._write(target_id, kind, validate(kind, config), replace=True)

    def create(self, target_id, kind, config):
        """专供新目标/迁移；即使并发，也绝不覆盖已有目标的凭据。"""
        self._write(target_id, kind, validate(kind, config), replace=False)

    def restore_blocked_webhook(self, target_id, config):
        """仅供迁移保留已禁用的旧地址，不改变渠道，也不覆盖任何现有凭据。"""
        config = normalize_config('webhook', config)
        if not spug.reserved_for_voice(config['url']):
            raise DeliveryError('此配置不是已停用的旧版 Spug Webhook。')
        self._write(target_id, 'webhook', config, replace=False)

    def restore_legacy_spug(self, target_id, config):
        """仅用于迁移：旧版语音目标保持停用，不改渠道、不替换已有密文。"""
        self._write(target_id, 'spug', normalize_config('spug', config), replace=False)

    def _write(self, target_id, kind, config, *, replace):
        path, entropy = self._location(target_id)
        payload = {"version": 1, "kind": kind, "config": config}
        plain = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        temporary = None
        try:
            encrypted = _dpapi(plain, entropy, protect=True)
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.folder, prefix=".vault-", suffix=".tmp",
                                             delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(encrypted)
                handle.flush()
                os.fsync(handle.fileno())
            if replace:
                os.replace(temporary, path)
                temporary = None
            elif os.name == "nt":
                os.rename(temporary, path)
                temporary = None
            else:
                os.link(temporary, path)
        except FileExistsError:
            raise DeliveryError("该目标的凭据文件已存在，未覆盖原有凭据。") from None
        except OSError:
            raise DeliveryError("无法加密或保存通知凭据，请检查当前用户的目录权限和磁盘空间。") from None
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def load(self, target_id):
        path, entropy = self._location(target_id)
        try:
            with path.open("rb") as handle:
                encrypted = handle.read(_MAX_BLOB + 1)
            if not 0 < len(encrypted) <= _MAX_BLOB:
                raise DeliveryError("通知凭据文件已损坏，请重新配置此目标。")
            payload = json.loads(_dpapi(encrypted, entropy, protect=False))
            if not isinstance(payload, dict) or payload.get("version") != 1:
                raise DeliveryError("通知凭据版本不支持，请重新配置此目标。")
            return normalize_config(payload.get("kind"), payload.get("config"))
        except DeliveryError:
            raise
        except FileNotFoundError:
            raise DeliveryError("未找到此目标的加密凭据，请重新配置。") from None
        except (OSError, ValueError, TypeError, RecursionError):
            raise DeliveryError("无法读取加密凭据，请使用原 Windows 用户或重新配置。") from None

    def remove(self, target_id):
        path, _ = self._location(target_id)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            raise DeliveryError("无法删除此目标的加密凭据，请检查目录权限。") from None


def _tls_context():
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _send_smtp(config, text):
    message = EmailMessage()
    message["Subject"] = "MT5TradesMonitor 监控通知"
    message["From"] = config["sender"]
    message["To"] = config["recipient"]
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain="mt5tradesmonitor.local")
    message.set_content(text, charset="utf-8", cte="base64")
    context = _tls_context()
    if config["security"] == "ssl":
        client = smtplib.SMTP_SSL(config["host"], config["port"], timeout=_IO_TIMEOUT, context=context)
    else:
        client = smtplib.SMTP(config["host"], config["port"], timeout=_IO_TIMEOUT)
    try:
        if config["security"] == "starttls":
            client.ehlo()
            try:
                client.starttls(context=context)
            except smtplib.SMTPNotSupportedError:
                raise DeliveryError("服务器不支持 STARTTLS，已停止，未在明文连接中发送授权码。") from None
            client.ehlo()
        client.login(config["user"], config["password"])
        try:
            rejected = client.send_message(message, from_addr=config["sender"], to_addrs=[config["recipient"]])
        except smtplib.SMTPServerDisconnected:
            raise DeliveryError("投递结果未知：邮件提交时连接中断，请核对收件箱。") from None
        except smtplib.SMTPException:
            raise
        except OSError:
            raise DeliveryError("投递结果未知：邮件提交时未取得服务器确认，请核对收件箱。") from None
        if rejected:
            raise DeliveryError("SMTP 服务器拒绝收件人，请检查此目标的收件邮箱。")
    finally:
        with contextlib.suppress(OSError, smtplib.SMTPException):
            client.quit()
        with contextlib.suppress(OSError):
            client.close()


def send(kind, config, text, *, _token=None, title=None, gate=None):
    """发送到一个授权目标，不输出服务器正文、URL、邮箱或授权码。"""
    config = validate(kind, config)
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        raise DeliveryError("通知正文为空或过长，未发送。")
    try:
        if kind == 'spug_xsend':
            return spug.send_xsend(config, title, text, gate=gate)
        elif kind == "qq":
            qq.send_group(config, _token or qq.access_token(config), text)
        elif kind in ("feishu", "webhook"):
            if kind == "feishu":
                config = {**config, "protocol": "feishu"}
            webhook.send_validated(config, text, context=_tls_context(), timeout=_IO_TIMEOUT)
        else:
            _send_smtp(config, text)
    except DeliveryError:
        raise
    except (qq.QQError, spug.SpugError, webhook.WebhookError) as error:
        raise DeliveryError(str(error)) from None
    except ssl.SSLCertVerificationError:
        raise DeliveryError("TLS 证书校验失败，请核对服务器名、VPS 时间和本机受信任证书。") from None
    except ssl.SSLError:
        raise DeliveryError("TLS 加密连接失败，请检查服务器、端口和加密模式。") from None
    except smtplib.SMTPAuthenticationError:
        raise DeliveryError("SMTP 认证失败，请检查邮箱 SMTP 是否开启、用户名和授权码。") from None
    except smtplib.SMTPRecipientsRefused:
        raise DeliveryError("SMTP 服务器拒绝收件人，请检查此目标的收件邮箱。") from None
    except smtplib.SMTPSenderRefused:
        raise DeliveryError("SMTP 服务器拒绝发件人，请检查发件邮箱是否有代发权限。") from None
    except smtplib.SMTPNotSupportedError:
        raise DeliveryError("SMTP 服务器不支持所需认证，请检查邮箱设置。") from None
    except smtplib.SMTPResponseException as exc:
        code = exc.smtp_code
        label = f"（SMTP {code}）" if type(code) is int and 100 <= code <= 599 else ""
        raise DeliveryError(f"邮件服务器未接受请求{label}，请检查配额及服务商限制。") from None
    except (TimeoutError, socket.timeout):
        raise DeliveryError("通知服务器连接或响应超时，未确认送达。") from None
    except socket.gaierror:
        raise DeliveryError("无法解析通知服务器，请检查 DNS 与服务器名。") from None
    except (OSError, http.client.HTTPException, smtplib.SMTPException):
        raise DeliveryError("通知连接失败或提前中断，请检查出站网络、服务器和端口。") from None
    except Exception:
        raise DeliveryError("无法完成通知，请检查配置并使用测试通知。") from None


class Dispatcher:
    """工作线程拥有自己的 SQLite 连接，关闭不会阻塞界面。"""

    def __init__(self, db_path, vault):
        self._db_path = db_path
        self._vault = vault
        self._stop = threading.Event()
        self._thread = None
        self.last_error = ""

    def start(self):
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name="notification-delivery", daemon=True)
            self._thread.start()

    def close(self):
        self._stop.set()

    def wait_closed(self, timeout=0.0):
        thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout=max(0.0, float(timeout)))
        return not thread.is_alive()

    def _deliver(self, store, job):
        job_id = job["id"]
        try:
            versioned = 'credential_id' in job or hasattr(type(store), 'target_details')
            if versioned:
                try:
                    current = store.target_details(job['target_id'])
                except ValueError:
                    return
                if (current['id'] != job['target_id'] or current['kind'] != job['kind']
                        or current['credential_id'] != job.get('credential_id', current['credential_id'])):
                    return
                key = current['credential_id']
            else:
                key = job['target_id']
            kind = job['kind']
            if kind == 'spug':
                raise DeliveryError('旧 Spug /send/ 模板已停用，本次未发送。')
            config = validate(kind, self._vault.load(key))
            destination = _destination_key(kind, config, manual_test=job.get('manual_test') is True)
            token = None
            if kind == "qq" and not self._stop.is_set():
                if versioned and not store.preflight_qq(job_id, key, destination_key=destination):
                    return
                token = qq.access_token(config)
            if self._stop.is_set():
                raise DeliveryError("程序在发出前停止，本次未发送。")
            permitted = store.authorized(job_id, key, destination_key=destination) if versioned else store.authorized(job_id)
            if not permitted:
                return
            if kind == 'spug_xsend':
                def remaining_permission():
                    if self._stop.is_set():
                        return 'stopped'
                    return '' if store.xsend_still_authorized(job_id, key) else 'revoked'
                return job_id, send(kind, config, job['text'], title=job.get('title'), gate=remaining_permission)
            if token is not None:
                send("qq", config, job["text"], _token=token)
            else:
                send(job["kind"], config, job["text"])
        except (DeliveryError, qq.QQError) as exc:
            return job_id, str(exc)
        return job_id, None

    def _bind_existing_windows(self, store):
        for row in store.unresolved_cooldown_targets():
            if self._stop.is_set():
                return
            try:
                config = validate(row['kind'], self._vault.load(row['credential_id']))
                destination = _destination_key(row['kind'], config)
            except (DeliveryError, OSError):
                continue
            store.bind_cooldown_destination(row['id'], row['credential_id'], destination)

    def _run(self):
        from .store import Store

        store = job = receipt = None
        ready = False
        try:
            while receipt is not None or not self._stop.is_set():
                try:
                    if store is None:
                        store = Store(self._db_path)
                    if not ready:
                        self._bind_existing_windows(store)
                        ready = True
                        if self._stop.is_set():
                            break
                    if receipt is None:
                        if job is None:
                            job = store.claim()
                        if job is None:
                            self.last_error = ""
                            self._stop.wait(0.5)
                            continue
                        receipt = self._deliver(store, job)
                        job = None
                    if receipt is not None:
                        store.finish(*receipt)
                        receipt = None
                    self.last_error = ""
                except (sqlite3.Error, OSError, ValueError):
                    if receipt is not None:
                        self.last_error = "已有投递结果，但暂不能写入记录；只重试保存，不重复外发。请检查数据目录和磁盘空间。"
                        time.sleep(_STORAGE_RETRY)
                    else:
                        self.last_error = "通知队列暂不可用，请检查数据目录权限和磁盘空间。"
                        self._stop.wait(_STORAGE_RETRY)
        finally:
            if store is not None:
                store.close()
