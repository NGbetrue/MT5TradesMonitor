"""明文 JSON 通知设置迁移；兼容只读导入旧版加密 .mt5cfg。不迁移账户或授权。"""

import contextlib
from dataclasses import asdict, dataclass
import errno
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from cryptography.exceptions import InternalError, InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .cooldown import CooldownPolicy
from .notify import DeliveryError, normalize_config
from .schedule import MonitorSchedule
from .spug import reserved_for_voice
from .store import normalize_margin_threshold, normalize_name, normalize_threshold


class TransferError(ValueError):
    pass


_FORMAT = 'MT5TradesMonitor.settings'
_VERSION = 3
_MAGIC = b"MT5TradesMonitor.cfg\x1a"
_PREFIX = _MAGIC + b"\x01"
_SALT_BYTES, _NONCE_BYTES, _TAG_BYTES = 16, 12, 16
_HEADER_BYTES = len(_PREFIX) + _SALT_BYTES + _NONCE_BYTES
_MAX_FILE = 8 * 1024 * 1024
_MAX_TARGETS = 512
_MAX_DEPTH = 16
_MAX_STRUCTURE = 64 * 1024
_MAX_FIELD_BYTES = 64 * 1024
_JSON_PUNCT = re.compile(rb'["{}\[\],:]')
_FILE_GUIDANCE = '请选择本软件导出的 JSON 配置，或用原口令导入旧版 .mt5cfg。'
_IMPORT_MEMORY = '当前可用内存不足，无法完成导入。请关闭其他程序后重试，或把配置分成几个小文件。'
_FIELDS = {"webhook": {"url", "secret", "protocol", "template", "headers"}, "feishu": {"url", "secret"},
           "qq": {"app_id", "app_secret", "group_openid"}, "spug": {"url"}, "spug_xsend": {"token", "channels"},
           "smtp": {"host", "port", "security", "user", "password", "sender", "recipient"}}


@dataclass(frozen=True)
class ImportResult:
    added: int
    skipped: int
    renamed: int


def validate_password(password):
    if not isinstance(password, str) or not 10 <= len(password) <= 256 or not password.strip():
        raise TransferError("旧版 .mt5cfg 需要导出时设置的原口令（10 至 256 个字符，不能全是空格）。")
    try:
        return password.encode("utf-8")
    except UnicodeEncodeError:
        raise TransferError("迁移口令含有无效字符。") from None


def _key(password, salt):
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=2).derive(validate_password(password))


def _decrypt(data, password):
    if not data.startswith(_MAGIC):
        raise TransferError('不是已识别的旧版加密配置。' + _FILE_GUIDANCE)
    if not data.startswith(_PREFIX):
        raise TransferError("此迁移文件版本不受支持。请确认两台机器的软件版本。")
    if not _HEADER_BYTES + _TAG_BYTES < len(data) <= _MAX_FILE:
        raise TransferError("迁移文件不完整或超过 8 MiB。")
    header = data[:_HEADER_BYTES]
    salt, nonce = header[len(_PREFIX):-_NONCE_BYTES], header[-_NONCE_BYTES:]
    try:
        return AESGCM(_key(password, salt)).decrypt(nonce, data[_HEADER_BYTES:], header)
    except InvalidTag:
        raise TransferError("口令不正确，或文件已损坏 / 被更改。未导入任何设置。") from None
    except (MemoryError, InternalError, ValueError):
        raise TransferError('无法解密旧配置：可用内存不足或加密组件不可用。请关闭其他程序重试，或在原机器导出 JSON 配置。') from None
    except UnsupportedAlgorithm:
        raise TransferError('当前加密组件不支持此旧配置。请使用完整版程序，或在原机器导出 JSON 配置。') from None


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("重复字段")
    return fields


def _settings(document):
    if not isinstance(document, dict) or document.keys() != {"targets", "defaults"}:
        raise TransferError("迁移文件的配置结构不正确。")
    defaults, targets = document["defaults"], document["targets"]
    if (not isinstance(defaults, dict) or defaults.keys() != {"threshold", "margin_threshold"}
            or not isinstance(defaults["threshold"], str)
            or not isinstance(defaults["margin_threshold"], (str, type(None)))):
        raise TransferError("迁移文件缺少有效的通用阈值。")
    if not isinstance(targets, list) or len(targets) > _MAX_TARGETS:
        raise TransferError(f"迁移文件内的目标列表无效；每份最多 {_MAX_TARGETS} 个目标。")
    safe = []
    try:
        defaults = {"threshold": normalize_threshold(defaults["threshold"]),
                    "margin_threshold": normalize_margin_threshold(defaults["margin_threshold"])}
        for row in targets:
            if (not isinstance(row, dict) or row.keys() != {"name", "kind", "config"} or row["kind"] not in _FIELDS
                    or not isinstance(row["config"], dict) or row["config"].keys() - _FIELDS[row["kind"]]):
                raise ValueError
            if row['kind'] == 'webhook':
                template = row['config'].get('template')
                if isinstance(template, str) and template:
                    if len(template) > 8192:
                        raise ValueError
                    _preflight_json(template.encode('utf-8'), template=True)
            config = normalize_config(row["kind"], row["config"])
            json.dumps(config, ensure_ascii=False, allow_nan=False).encode("utf-8")
            safe.append({"name": normalize_name(row["name"]), "kind": row["kind"], "config": config})
    except TransferError:
        raise
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        raise TransferError("迁移文件含有无效的通知目标或阈值，未导入。") from None
    return safe, defaults


def _reject_constant(_value):
    raise ValueError('JSON 中的数值无效。')


def _after_string(data, start):
    end = min(len(data), start + _MAX_FIELD_BYTES + 1)
    quote = data.find(b'"', start, end)
    while quote >= 0:
        backslash = quote
        while backslash > start and data[backslash - 1] == 92:
            backslash -= 1
        if (quote - backslash) % 2 == 0:
            return quote + 1
        quote = data.find(b'"', quote + 1, end)
    if end < len(data):
        raise TransferError('配置中的单个文本过长或引号不完整。请重新导出配置。')
    raise TransferError('配置中的引号不完整。' + _FILE_GUIDANCE)


def _preflight_json(data, *, template=False):
    """Bound allocations before json.loads builds containers; the JSON decoder still validates syntax."""
    stack = []
    position = units = 0
    max_depth = 33 if template else _MAX_DEPTH
    while token := _JSON_PUNCT.search(data, position):
        symbol, position = token[0], token.end()
        units += 1
        if units > _MAX_STRUCTURE:
            raise TransferError('配置字段或元素过多。请分成几个较小的配置文件后再导入。')
        if symbol == b'"':
            position = _after_string(data, position)
        elif symbol in (b'{', b'['):
            if len(stack) >= max_depth:
                raise TransferError('配置嵌套层级过深。请使用本软件导出的通知配置。')
            stack.append([b'}' if symbol == b'{' else b']', 0])
        elif symbol in (b'}', b']'):
            if not stack or stack.pop()[0] != symbol:
                raise TransferError('配置中的括号不匹配。' + _FILE_GUIDANCE)
        elif symbol == b',' and stack and not template:
            container = stack[-1]
            container[1] += 1
            if container[0] == b']' and container[1] >= _MAX_TARGETS:
                raise TransferError(f'通知目标列表过长。每份配置最多 {_MAX_TARGETS} 个目标，请分开导入。')
            if container[0] == b'}' and container[1] >= 32:
                raise TransferError('配置中的字段过多。请使用本软件导出的通知配置。')
    if stack:
        raise TransferError('配置文件不完整。' + _FILE_GUIDANCE)


def _read_settings(data, *, legacy):
    _preflight_json(data)
    try:
        document = json.loads(data.decode('utf-8-sig'), object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise TransferError('配置不是有效的 UTF-8 JSON 文件，或含有重复字段。' + _FILE_GUIDANCE) from None
    if legacy:
        targets, defaults = _settings(document)
        return targets, defaults, None, None
    if not isinstance(document, dict) or document.get('format') != _FORMAT:
        raise TransferError('配置标识或字段不正确。' + _FILE_GUIDANCE)
    version = document.get('version')
    if type(version) is not int or version not in (1, 2, _VERSION):
        raise TransferError('此 JSON 配置版本不受支持，请核对两台机器的软件版本。')
    fields = {'format', 'version', 'defaults', 'targets'}
    if version >= 2:
        fields.add('schedule')
    if version >= 3:
        fields.add('cooldown_policy')
    if document.keys() != fields:
        raise TransferError('配置字段不正确。' + _FILE_GUIDANCE)
    schedule = None
    if version >= 2:
        value = document['schedule']
        if not isinstance(value, dict) or value.keys() != {'mode', 'start', 'end'}:
            raise TransferError('配置中的监控时段不完整，未导入。')
        try:
            schedule = MonitorSchedule(**value)
        except (TypeError, ValueError):
            raise TransferError('配置中的监控时段无效，未导入。请在原机检查开始和结束时间。') from None
    policy = None
    if version >= 3:
        try:
            policy = CooldownPolicy.from_dict(document['cooldown_policy'])
        except (TypeError, ValueError):
            raise TransferError('配置中的自动告警间隔无效，未导入。请在原机检查计时范围和分钟数。') from None
    targets, defaults = _settings({'defaults': document['defaults'], 'targets': document['targets']})
    return targets, defaults, schedule, policy


def _checked_target(store, row):
    try:
        current = store.target_details(row['id'])
    except ValueError:
        current = None
    if (current is None or any(current[key] != row[key] for key in ('id', 'kind', 'name'))
            or ('credential_id' in row and current['credential_id'] != row['credential_id'])):
        raise TransferError('迁移期间有通知目标已变更或被移除。请核对当前目标，再重试。')
    return current


def export_settings(store, vault, filename):
    """Write readable UTF-8 JSON, including credentials, only to the user-selected .json file."""
    path = Path(filename)
    if path.suffix.lower() != '.json':
        raise TransferError('导出只支持 .json 明文配置文件；.mt5cfg 仅供导入旧版配置。')
    rows = store.targets()
    if len(rows) > _MAX_TARGETS:
        raise TransferError(f"每份配置最多支持 {_MAX_TARGETS} 个通知目标。")
    current = [_checked_target(store, row) for row in rows]
    defaults = store.defaults()
    schedule = store.schedule()
    policy = store.cooldown_policy()
    try:
        targets, defaults = _settings({"defaults": defaults, "targets": [
            {"name": row["name"], "kind": row["kind"], "config": vault.load(row["credential_id"])} for row in current]})
    except DeliveryError:
        raise TransferError("有通知凭据无法读取，未导出。请用原 Windows 用户核对或重新配置该目标。") from None
    document = {'format': _FORMAT, 'version': _VERSION, 'defaults': defaults, 'schedule': asdict(schedule),
                'cooldown_policy': policy.as_dict(), 'targets': targets}
    plain = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    if len(plain) > _MAX_FILE:
        raise TransferError('通知配置超过迁移文件的 8 MiB 上限。')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mt5settings-", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            output.write(plain)
            output.flush()
            os.fsync(output.fileno())
        for row in current:
            _checked_target(store, row)
        if (rows != store.targets() or defaults != store.defaults() or schedule != store.schedule()
                or policy != store.cooldown_policy()):
            raise TransferError('导出期间通知目标、通用阈值、监控时段或告警间隔已变更，请重试。')
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
    return len(targets)


def _name_key(kind, name):
    return ("webhook" if kind == "feishu" else kind, name.casefold())


def _equivalent(left_kind, left, right_kind, right):
    if left_kind == right_kind:
        return left == right
    if {left_kind, right_kind} == {"feishu", "webhook"}:
        legacy, modern = (left, right) if left_kind == "feishu" else (right, left)
        return (modern["protocol"] == "feishu" and modern["url"] == legacy["url"]
                and modern["secret"] == legacy["secret"])
    return False


def _place(row, existing, vault):
    kind, original = row["kind"], row["name"]
    number, candidate = 1, original
    while occupants := existing.get(_name_key(kind, candidate)):
        for occupant in occupants:
            if "config" not in occupant:
                try:
                    occupant["config"] = vault.load(occupant["credential_id"])
                except DeliveryError:
                    occupant["config"] = None
            config = occupant["config"]
            if config is not None and _equivalent(occupant["kind"], config, kind, row["config"]):
                return None
        number += 1
        suffix = f"（导入 {number}）"
        candidate = original[:64-len(suffix)] + suffix
    return candidate


def import_settings(store, vault, filename, password=None):
    try:
        return _import_settings(store, vault, filename, password)
    except MemoryError:
        raise TransferError(_IMPORT_MEMORY) from None
    except OSError as error:
        if error.errno == errno.ENOMEM or getattr(error, 'winerror', None) in (8, 14, 1450, 1455):
            raise TransferError(_IMPORT_MEMORY) from None
        raise


def _import_settings(store, vault, filename, password):
    path = Path(filename)
    extension = path.suffix.lower()
    if extension not in ('.json', '.mt5cfg'):
        raise TransferError(_FILE_GUIDANCE)
    legacy = extension == '.mt5cfg'
    if legacy:
        validate_password(password)
    elif password is not None:
        raise TransferError('JSON 配置是明文，不使用迁移口令。')
    with path.open("rb") as source:
        data = source.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE:
        raise TransferError("迁移文件超过 8 MiB，未读取或修改任何设置。")
    targets, defaults, schedule, policy = _read_settings(_decrypt(data, password) if legacy else data, legacy=legacy)
    del data
    existing, reserved = {}, set()
    current = [_checked_target(store, row) for row in store.targets()]
    for row in current:
        existing.setdefault(_name_key(row["kind"], row["name"]), []).append(row)
        reserved.add(row['id'])
    planned = []
    renamed = 0
    for row in targets:
        name = _place(row, existing, vault)
        if name is not None:
            renamed += name != row["name"]
            key = uuid4().hex
            if key in reserved or store.target_key_used(key):
                raise TransferError("新目标标识冲突，未写入设置。请重试。")
            reserved.add(key)
            new = {**row, "name": name, "id": key}
            existing.setdefault(_name_key(new["kind"], name), []).append(new)
            planned.append(new)
    registry = [{key: row[key] for key in ('id', 'name', 'kind')} for row in planned]
    result = ImportResult(len(planned), len(targets) - len(planned), renamed)
    staged = 0
    try:
        for number, row in enumerate(planned, start=1):
            if row['kind'] == 'webhook' and reserved_for_voice(row['config']['url']):
                vault.restore_blocked_webhook(row['id'], row['config'])
            elif row['kind'] == 'spug':
                vault.restore_legacy_spug(row['id'], row['config'])
            else:
                vault.create(row['id'], row['kind'], row['config'])
            staged = number
        for row in current:
            _checked_target(store, row)
        store.import_notification_settings(registry, defaults, schedule=schedule, cooldown_policy=policy)
    except BaseException:
        for index in range(staged):
            with contextlib.suppress(DeliveryError, OSError):
                vault.remove(planned[index]['id'])
        raise
    return result
