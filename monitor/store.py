"""Account identity, exact money rules and a transactional, per-recipient outbox."""

from __future__ import annotations

import json
import math
import ntpath
import os
import re
import sqlite3
import time
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from . import cooldown, spug
from .machine import machine_name
from .presentation import format_percent
from .schedule import MonitorSchedule
from .spug import TITLES as SPUG_TITLES


CHANNEL = {"webhook": "Webhook", "feishu": "飞书", "smtp": "邮件", "qq": "QQ 官方机器人",
           "spug": "Spug 旧模板（已停用）", "spug_xsend": "Spug 直发"}
LEGACY_SPUG = '旧 Spug 模板已停用。请编辑为 Spug 直发，并重新授权给对应账户。'
MAX_ATTEMPTS = 3
TEST_RETRY_SECONDS = 300
HISTORY_LIMIT = 200
_OPEN_DELIVERIES = "('pending','claimed','sending','sending_revoked')"
_UNCHANGED = object()


def normalize_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("请输入名称。")
    value = value.strip()
    if not 1 <= len(value) <= 64 or any(unicodedata.category(char)[0] == "C" for char in value):
        raise ValueError("名称须为 1 至 64 个字符，不能含换行或控制字符。")
    return value


def normalize_login(value) -> str:
    value = str(value)
    if re.fullmatch(r"[1-9][0-9]{0,19}", value) is None:
        raise ValueError("账号须为 1 至 20 位数字，不含空格或前导零。")
    return value


def normalize_threshold(value) -> str:
    message = "预警金额须为正数，以美元计，最多 16 位整数、2 位小数。"
    text = str(value).strip()
    if len(text) > 64 or re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]+)?", text) is None:
        raise ValueError(message)
    amount = Decimal(text)
    if amount <= 0 or amount != amount.quantize(Decimal("0.01")):
        raise ValueError(message)
    return format(amount, ".2f")


def normalize_margin_threshold(value) -> str | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, Decimal) and value.is_finite() and abs(value.as_tuple().exponent) <= 64:
        text = format(value, 'f')
    else:
        text = str(value).strip()
    if (len(text) > 64 or re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", text) is None
            or Decimal(text) <= 0):
        raise ValueError("保证金比预警阈值须为大于 0 的百分数，例如 300 或 150.25；留空可关闭此项。")
    return _fixed(Decimal(text))


def _terminal_decimal(value, *, min_exponent=-340, max_length=512) -> Decimal:
    try:
        text = str(value)
        if len(text) > max_length:
            raise ValueError
        profit = Decimal(text)
        if not profit.is_finite() or profit.adjusted() > 308 or profit.as_tuple().exponent < min_exponent:
            raise ValueError
        if profit == 0:
            return Decimal(0)
        return profit
    except (InvalidOperation, ValueError):
        raise ValueError("终端返回的数值无效。") from None


def _fixed(value: Decimal) -> str:
    integer, _, fraction = format(value, "f").partition(".")
    return integer + "." + fraction.rstrip("0").ljust(2, "0")


def as_usd_profit(currency: str, profit) -> str:
    """Return signed account-level P&L in USD, preserving sub-cent precision."""
    code = str(currency).strip().upper()
    if code not in ("USD", "USC"):
        raise ValueError("仅支持 USD（美元）或 USC（美分）；已暂停金额报警。")
    amount = _terminal_decimal(profit)
    if code == 'USC':
        sign, digits, exponent = amount.as_tuple()
        amount = Decimal((sign, digits, exponent - 2))
    return _fixed(amount)


def _loss_from_pnl(pnl_usd: str) -> str:
    return pnl_usd[1:] if pnl_usd.startswith('-') else '0.00'


def as_usd_loss(currency: str, profit) -> str:
    return _loss_from_pnl(as_usd_profit(currency, profit))


def _stamp(now) -> float:
    value = time.time() if now is None else float(now)
    if not math.isfinite(value):
        raise ValueError("无效时间。")
    return value


def _clean_text(value, size=240) -> str:
    return " ".join(str(value).split())[:size]


def _redact_login(text: str, login: str) -> str:
    return text.replace(login, "••••" + (login[-4:] if len(login) > 4 else ""))


def _terminal_key(path):
    return ntpath.normcase(ntpath.normpath(os.path.realpath(path)))


def _local_terminal(path):
    message = '已识别的终端须为本机绝对路径中的 terminal64.exe。'
    try:
        path = os.fspath(path)
    except TypeError:
        raise ValueError(message) from None
    if not isinstance(path, str) or '\0' in path or ntpath.basename(path).casefold() != 'terminal64.exe':
        raise ValueError(message)
    candidate = PureWindowsPath(path)
    if (not candidate.is_absolute() or not re.fullmatch('[A-Za-z]:', candidate.drive)
            or any(part == '..' or ':' in part or part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
                   for part in candidate.parts[1:])):
        raise ValueError(message)
    return path, _terminal_key(path)


def _loss_values(actual, threshold, observed):
    return f"浮亏：{actual} 美元\n阈值：{threshold} 美元\n时间：{observed}"


def _qq_diagnostic(error):
    text = _clean_text(error)
    unknown = text.startswith("投递结果未知") or any(word in text for word in ("待审", "异步请求"))
    code = re.search(r"(?:平台码 [0-9]{3,9}|HTTP [0-9]{3})(?![0-9])", text)
    tag = f"（{code.group()}）" if code else ""
    prefix = "投递结果未知：" if unknown else "QQ 失败："
    for words, reason in (
        (("平台码 40034101", "平台码 40054003", "不在此群"), "机器人不在该群，请核对群 OpenID"),
        (("平台码 40054002", "禁言"), "机器人在群内被禁言"),
        (("平台码 40034105",), "主动群消息权限不足，或接收方已关闭主动推送"),
        (("TLS", "证书"), "TLS 证书验证失败，请核对系统时间和证书"),
        (("重定向",), "官方接口异常重定向，已拒绝跳转"),
        (("审核", "异步请求", "审查"), "平台异步处理或待审核，尚未确认群内可见"),
        (("AppSecret", "AppID", "访问令牌"), "官方机器人凭据或标识无效，请核对应用配置"),
        (("机器人已下线",), "机器人已下线"),
        (("未通过平台检查", "不允许发送该链接"), "内容未通过平台检查"),
        (("频率", "限频", "配额", "HTTP 429"), "触发频率或配额限制"),
        (("主动", "权限", "许可", "白名单"), "主动消息权限、群授权或访问范围受限"),
        (("凭据", "密钥", "认证", "令牌", "配置", "身份", "AppSecret"), "凭据、认证或配置不可用"),
        (("解析", "网络", "连接", "DNS", "HTTPS"), "官方接口连接异常"),
    ):
        if any(word in text for word in words):
            return prefix + reason + tag
    return ("投递结果未知：未获 QQ 的有效确认" if unknown else "QQ 失败：接口拒绝或未能发送") + tag


def _xsend_outcome(receipt, state):
    missing = 'unknown', 'Spug 直发结果未知：未获有效分组回执；未自动重试'
    if not isinstance(receipt, spug.XSendReceipt):
        if state == 'claimed' and isinstance(receipt, str):
            reason = '监控正在停止' if '停止' in receipt else '请核对凭据和渠道配置'
            return 'failed', f'Spug 直发未发送：{reason}；未自动重试'
        return missing
    if state == 'claimed' or not isinstance(receipt.groups, tuple) or not 1 <= len(receipt.groups) <= 2:
        return missing
    statuses, details = {}, []
    for group in receipt.groups:
        if (not isinstance(group, spug.XSendGroup) or group.group not in ('text', 'voice') or group.group in statuses
                or group.status not in ('accepted', 'failed', 'unknown', 'skipped')):
            return missing
        label = '文字组' if group.group == 'text' else '语音组'
        status = group.status
        has_id = isinstance(group.request_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', group.request_id) is not None
        if status == 'accepted' and has_id:
            outcome = '平台已受理'
        else:
            status = 'unknown' if status == 'accepted' else status
            outcome = {'failed': '失败', 'unknown': '结果未知', 'skipped': '未发送'}[status]
            reason = spug.GROUP_REASONS.get(group.reason) if isinstance(group.reason, str) else None
            if reason:
                outcome += '（' + reason + '）'
        if has_id and status != 'skipped':
            outcome += f'（request_id：{group.request_id}）'
        statuses[group.group] = status
        details.append(label + '：' + outcome)
    states = set(statuses.values())
    if states == {'accepted'}:
        result = 'sent'
    elif 'accepted' in states:
        result = 'partial'
        details.insert(0, '部分受理')
    elif 'unknown' in states:
        result = 'unknown'
    else:
        result = 'cancelled' if states == {'skipped'} else 'failed'
    if 'accepted' in states:
        details.append('受理不代表送达、响铃或接听')
    if result != 'sent':
        details.append('未自动重试')
    return result, '；'.join(details)


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL, terminal_key TEXT NOT NULL UNIQUE,
    login TEXT NOT NULL, server TEXT NOT NULL, threshold TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    currency TEXT NOT NULL DEFAULT '', profit TEXT, loss TEXT, last_ok REAL,
    health TEXT NOT NULL DEFAULT 'waiting', detail TEXT NOT NULL DEFAULT '等待首次有效采集',
    breached INTEGER NOT NULL DEFAULT 0, loss_routed INTEGER NOT NULL DEFAULT 0,
    outage INTEGER NOT NULL DEFAULT 0, UNIQUE(login, server)
);
CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS distinct_active_target ON targets(kind,name) WHERE active=1;
CREATE TABLE IF NOT EXISTS routes (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES targets(id), PRIMARY KEY(account_id,target_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_time REAL NOT NULL,
    account_id TEXT, account TEXT NOT NULL, category TEXT NOT NULL, reason TEXT NOT NULL,
    actual TEXT, threshold TEXT, target_id TEXT, kind TEXT, channel TEXT NOT NULL,
    text TEXT NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS available_deliveries ON deliveries(state,due,id);
CREATE INDEX IF NOT EXISTS recent_deliveries ON deliveries(event_time DESC,id DESC);
"""


class Store:
    """One connection per thread. No credentials or destination addresses enter this API."""

    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA synchronous=FULL")
            with self._write():
                self._open_schema()
            self._db.execute("PRAGMA journal_mode=WAL")
        except BaseException:
            self.close()
            raise

    def close(self):
        self._db.close()

    def _open_schema(self):
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables:
            if 'meta' not in tables or not self._db.execute("SELECT 1 FROM meta WHERE key='mode' AND value='live'").fetchone():
                raise ValueError("不是已识别的实盘数据文件，未导入、未启动通知。")
            if not {'accounts', 'targets', 'routes', 'deliveries'} <= tables:
                raise ValueError("实盘数据表不完整，请使用完整备份。")
        else:
            for statement in SCHEMA.split(';'):
                if statement.strip():
                    self._db.execute(statement)
            self._db.execute("INSERT INTO meta VALUES('mode','live')")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version in (5, 6, 7, 8, 9, 10, 11, 12):
            if 'target_keys' not in tables or not any(row['name'] == 'credential_id' for row in self._db.execute('PRAGMA table_info(targets)')):
                raise ValueError('通知目标数据表不完整，请使用完整备份。')
            if version >= 6:
                if not any(row['name'] == 'pnl_usd' for row in self._db.execute('PRAGMA table_info(accounts)')):
                    raise ValueError('账户盈亏数据表不完整，请使用完整备份。')
            if version >= 7:
                required = {'keep_delivery_history', 'forget_old_history', 'drop_finished_outbox'}
                triggers = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
                if 'delivery_history' not in tables or not required <= triggers:
                    raise ValueError('提醒记录数据表不完整，请使用完整备份。')
            if version >= 8:
                if not {'delivery_cooldowns', 'delivery_destination_keys'} <= tables:
                    raise ValueError('通知冷却数据表不完整，请使用完整备份。')
            if version >= 9:
                if not any(row['name'] == 'title' for row in self._db.execute('PRAGMA table_info(deliveries)')):
                    raise ValueError('通知队列数据表不完整，请使用完整备份。')
            if version >= 10:
                self._schedule_state()
            if version >= 11:
                if 'manual_test_dispatches' not in tables or 'finish_manual_batch' not in triggers:
                    raise ValueError('手动测试记录数据表不完整，请使用完整备份。')
            if version == 12:
                if ('retry_anchor' not in {row[1] for row in self._db.execute('PRAGMA table_info(deliveries)')} or
                        'attempt_at' not in {row[1] for row in self._db.execute('PRAGMA table_info(delivery_cooldowns)')}):
                    raise ValueError('告警冷却记录表不完整，请使用完整备份。')
                self.cooldown_policy()
                return
        elif version not in (0, 2, 3, 4):
            raise ValueError("此数据文件的版本不受支持；请勿降级或覆盖原文件。")
        if version == 0:
            self._upgrade_v0()
        if version in (0, 2):
            for field in ("margin_threshold TEXT", "margin_level TEXT", "margin_last_ok REAL", "last_seen REAL",
                          "margin_state TEXT NOT NULL DEFAULT 'waiting'", "margin_breached INTEGER NOT NULL DEFAULT 0",
                          "margin_routed INTEGER NOT NULL DEFAULT 0"):
                self._db.execute("ALTER TABLE accounts ADD COLUMN " + field)
            self._db.execute("UPDATE accounts SET last_seen=last_ok")
        if version in (0, 2, 3):
            self._db.execute("ALTER TABLE accounts ADD COLUMN attached INTEGER NOT NULL DEFAULT 1 CHECK(attached IN (0,1))")
            self._db.execute('''CREATE TABLE local_exclusions (login TEXT NOT NULL, server TEXT NOT NULL,
                terminal_key TEXT, PRIMARY KEY(login,server))''')
            self._db.execute('CREATE INDEX excluded_local_paths ON local_exclusions(terminal_key)')
        if version < 5:
            self._db.execute('CREATE TABLE target_keys (key TEXT PRIMARY KEY NOT NULL) WITHOUT ROWID')
            self._db.execute('INSERT INTO target_keys(key) SELECT id FROM targets')
            self._db.execute('ALTER TABLE targets ADD COLUMN credential_id TEXT REFERENCES target_keys(key)')
        if version < 6:
            self._db.execute('ALTER TABLE accounts ADD COLUMN pnl_usd TEXT')
            self._backfill_pnl()
        if version < 8:
            cooldown.upgrade(self._db, time.time())
        if version < 7:
            self._upgrade_history()
        if version < 9:
            self._db.execute('ALTER TABLE deliveries ADD COLUMN title TEXT')
            self._db.execute("DELETE FROM routes WHERE target_id IN (SELECT id FROM targets WHERE kind='spug')")
            self._db.execute("""UPDATE deliveries SET state='cancelled',result='已取消：旧 Spug 模板已停用，未改发'
                WHERE kind='spug' AND state IN ('pending','claimed')""")
            self._db.execute("""UPDATE deliveries SET state='unknown',result='投递结果未知：升级前旧 Spug 模板已在发送，不再重发'
                WHERE kind='spug' AND state IN ('sending','sending_revoked')""")
        if version < 11:
            cooldown.separate_manual_tests(self._db, _OPEN_DELIVERIES)
        cooldown.upgrade_policy(self._db)
        self._db.execute('PRAGMA user_version=12')

    def _upgrade_history(self):
        self._db.execute('UPDATE accounts SET fallback_id=NULL,fallback_rev=fallback_rev+1 WHERE fallback_id IS NOT NULL')
        self._db.execute('UPDATE deliveries SET fallback_id=NULL WHERE fallback_id IS NOT NULL')
        self._db.execute("""UPDATE deliveries SET state='cancelled',result='已取消：新版不再使用 QQ 备用邮件'
            WHERE is_fallback=1 AND state IN ('pending','claimed')""")
        self._db.execute("""UPDATE deliveries SET state='unknown',result='投递结果未知：升级前备用邮件已在发送，不再重发'
            WHERE is_fallback=1 AND state IN ('sending','sending_revoked')""")
        self._db.execute('''CREATE TABLE delivery_history (
            id INTEGER PRIMARY KEY REFERENCES deliveries(id) ON DELETE CASCADE, event_time REAL NOT NULL)''')
        self._db.execute('CREATE INDEX history_order ON delivery_history(event_time DESC,id DESC)')
        self._db.execute('''INSERT INTO delivery_history(id,event_time) SELECT id,event_time FROM deliveries
            ORDER BY event_time DESC,id DESC LIMIT ?''', (HISTORY_LIMIT,))
        self._db.execute(f'''DELETE FROM deliveries WHERE state NOT IN {_OPEN_DELIVERIES}
            AND id NOT IN (SELECT id FROM delivery_history)''')
        self._db.execute(f'''CREATE TRIGGER forget_old_history AFTER DELETE ON delivery_history BEGIN
            DELETE FROM deliveries WHERE id=OLD.id AND state NOT IN {_OPEN_DELIVERIES}; END''')
        self._db.execute(f'''CREATE TRIGGER keep_delivery_history AFTER INSERT ON deliveries BEGIN
            INSERT INTO delivery_history(id,event_time) VALUES(NEW.id,NEW.event_time);
            DELETE FROM delivery_history WHERE id=(SELECT id FROM delivery_history
                ORDER BY event_time DESC,id DESC LIMIT 1 OFFSET {HISTORY_LIMIT}); END''')
        self._db.execute(f'''CREATE TRIGGER drop_finished_outbox AFTER UPDATE OF state ON deliveries
            WHEN NEW.state NOT IN {_OPEN_DELIVERIES} AND NOT EXISTS (SELECT 1 FROM delivery_history WHERE id=NEW.id)
            BEGIN DELETE FROM deliveries WHERE id=NEW.id; END''')

    def _backfill_pnl(self):
        """Old unsupported-currency samples replaced raw profit but retained the last known USD loss."""
        rows = self._db.execute('SELECT id,currency,profit,loss FROM accounts WHERE last_ok IS NOT NULL').fetchall()
        for row in rows:
            try:
                if str(row['currency']).strip().upper() in ('USD', 'USC'):
                    pnl_usd = as_usd_profit(row['currency'], row['profit'])
                else:
                    amount = _terminal_decimal(row['loss'], min_exponent=-342, max_length=654)
                    if amount <= 0:
                        continue
                    pnl_usd = _fixed(amount.copy_negate())
            except ValueError:
                continue
            self._db.execute('UPDATE accounts SET pnl_usd=? WHERE id=?', (pnl_usd, row['id']))

    def _upgrade_v0(self):
        self._db.execute("ALTER TABLE accounts ADD COLUMN fallback_id TEXT REFERENCES targets(id)")
        self._db.execute("ALTER TABLE accounts ADD COLUMN fallback_rev INTEGER NOT NULL DEFAULT 0")
        for field in ("event_id TEXT", "fallback_id TEXT", "fallback_rev INTEGER NOT NULL DEFAULT 0", "is_fallback INTEGER NOT NULL DEFAULT 0"):
            self._db.execute("ALTER TABLE deliveries ADD COLUMN " + field)
        self._db.execute("CREATE UNIQUE INDEX one_fallback_per_event ON deliveries(event_id,target_id) WHERE is_fallback=1")
        legacy = self._db.execute("""SELECT id,actual,threshold,text,event_time FROM deliveries WHERE category='loss'
            AND state IN ('pending','claimed','sending','sending_revoked')""").fetchall()
        for row in legacy:
            matched = re.search(r"(?m)^采集时间（监控机）：(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})$", row['text'])
            observed = matched.group(1) if matched else datetime.fromtimestamp(row['event_time']).strftime('%Y-%m-%d %H:%M:%S')
            self._db.execute("UPDATE deliveries SET text=? WHERE id=?", (_loss_values(row['actual'], row['threshold'], observed), row['id']))

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def mark_waiting(self):
        """Single-instance startup only, before any dispatcher or collector starts."""
        with self._write():
            self._sync_inside(time.time())
            self._db.execute("UPDATE accounts SET health='waiting',detail='等待本次启动后的有效采集' WHERE health='ok'")
            self._db.execute("UPDATE accounts SET margin_state='stale' WHERE margin_state IN ('ok','no_margin','invalid')")
            self._db.execute("UPDATE deliveries SET state='pending',result='等待发送（程序已重启）' WHERE state='claimed'")
            interrupted = self._db.execute("SELECT * FROM deliveries WHERE kind='qq' AND state IN ('sending','sending_revoked')").fetchall()
            for job in interrupted:
                self._finish_qq(job, '投递结果未知：发送期间程序退出', max(1, job['attempts']))
            self._db.execute("""UPDATE deliveries SET state='unknown',result='投递结果未知：Spug 直发期间程序退出，分组结果未确认，不再重发'
                WHERE kind='spug_xsend' AND state IN ('sending','sending_revoked')""")
            self._db.execute("""UPDATE deliveries SET state='unknown',
                result='投递结果未知：发送期间程序退出，为避免重复未自动重发'
                WHERE state IN ('sending','sending_revoked')""")

    def _account(self, account_id):
        return self._db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()

    def _schedule_state(self):
        row = self._db.execute("SELECT value FROM meta WHERE key='monitor_schedule'").fetchone()
        if row is None:
            return MonitorSchedule(), 'all_day', 0, None
        try:
            data = json.loads(row[0])
            if type(data) is not list or len(data) != 6:
                raise ValueError
            mode, start, end, session, epoch, since = data
            settings = MonitorSchedule(mode, start, end)
            if type(epoch) is not int or epoch < 1 or type(since) not in (int, float) or not math.isfinite(since):
                raise ValueError
            if mode == 'all_day' and session != 'all_day':
                raise ValueError
            if mode == 'daily' and session is not None:
                if (not isinstance(session, str) or len(session) != 22 or session[10:] != f'@{start}-{end}'
                        or datetime.fromisoformat(session[:10]).date().isoformat() != session[:10]):
                    raise ValueError
        except (TypeError, ValueError, RecursionError, OverflowError):
            raise ValueError('监控时段记录损坏，未按全天代替；请核对数据文件或恢复备份。') from None
        return settings, session, epoch, since

    def schedule(self) -> MonitorSchedule:
        return self._schedule_state()[0]

    def _sync_inside(self, timestamp, replacement=None):
        current, previous, epoch, since = self._schedule_state()
        if replacement is not None and not isinstance(replacement, MonitorSchedule):
            raise ValueError('需要有效的监控时段设置。')
        settings = current if replacement is None else replacement
        session = settings.session_at(timestamp)
        if settings != current or session != previous:
            epoch += 1
            if settings != current:
                since = timestamp
            encoded = json.dumps([settings.mode, settings.start, settings.end, session, epoch, since], separators=(',', ':'))
            self._db.execute("""INSERT INTO meta(key,value) VALUES('monitor_schedule',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (encoded,))
            self._db.execute("UPDATE accounts SET health='waiting',detail=? WHERE health IN ('ok','waiting')",
                             ('等待本监控时段的新读数。' if session else '当前不在监控时段，保留上次有效读数。',))
            self._db.execute("UPDATE accounts SET margin_state='stale' WHERE margin_state IN ('ok','no_margin','invalid')")
            overlap = session is not None and previous is not None and current.session_at(timestamp) == previous
            self._end_schedule_jobs(current, previous, settings, session, overlap)
        return settings, session, epoch, since

    def _end_schedule_jobs(self, old, old_session, new, new_session, overlap):
        sql = """UPDATE deliveries SET
            result=CASE state WHEN 'sending' THEN '发送中：监控时段已结束或变更；已出站请求不可撤回'
                              ELSE '已取消：监控时段已结束或变更，不补发' END,
            state=CASE state WHEN 'sending' THEN 'sending_revoked' ELSE 'cancelled' END
            WHERE state IN ('pending','claimed','sending') AND category NOT IN ('test','config_test')"""
        if not overlap:
            self._db.execute(sql)
            return

        def keep(event_time, retry_at):
            return (old.session_at(event_time) == old_session and new.session_at(event_time) == new_session and
                    (retry_at is None or new.session_at(retry_at) == new_session))

        self._db.create_function('_keep_window_job', 2, keep)
        try:
            self._db.execute(sql + " AND NOT _keep_window_job(event_time, CASE WHEN state='pending' AND attempts>0 THEN due END)")
        finally:
            self._db.create_function('_keep_window_job', 2, None)

    def schedule_snapshot(self, now=None) -> tuple[str | None, int]:
        settings, previous, epoch, _ = self._schedule_state()
        if settings.session_at(_stamp(now)) == previous:
            return previous, epoch
        with self._schedule_write():
            _, session, epoch, _ = self._sync_inside(_stamp(now))
            return session, epoch

    def sync_schedule(self, now=None) -> str | None:
        return self.schedule_snapshot(now)[0]

    @contextmanager
    def _schedule_write(self):
        timeout = self._db.execute('PRAGMA busy_timeout').fetchone()[0]
        self._db.execute(f'PRAGMA busy_timeout={min(timeout, 200)}')
        try:
            with self._write():
                yield
        finally:
            self._db.execute(f'PRAGMA busy_timeout={timeout}')

    def set_schedule(self, schedule: MonitorSchedule):
        if not isinstance(schedule, MonitorSchedule):
            raise ValueError('需要有效的监控时段设置。')
        with self._schedule_write():
            self._sync_inside(time.time(), schedule)

    def cooldown_policy(self) -> cooldown.CooldownPolicy:
        return cooldown.configured(self._db)

    def set_cooldown_policy(self, policy: cooldown.CooldownPolicy):
        with self._schedule_write():
            self._set_cooldown_policy(policy)

    def _set_cooldown_policy(self, policy):
        if type(policy) is not cooldown.CooldownPolicy:
            raise ValueError('需要有效的告警冷却策略。')
        current = self.cooldown_policy()
        if current == policy:
            return
        self._db.execute("""INSERT INTO meta(key,value) VALUES('cooldown_policy',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (json.dumps(policy.as_dict(), separators=(',', ':')),))
        if current.normal_minutes == policy.normal_minutes:
            return
        now = time.time()
        window = self._sync_inside(now)
        jobs = self._db.execute("""SELECT id,category,event_time,retry_anchor,state,result,due FROM deliveries
            WHERE retry_anchor IS NOT NULL AND state IN ('pending','claimed')""").fetchall()
        for job in jobs:
            due = max(now, job['retry_anchor'] + policy.normal_minutes * 60)
            if not self._in_job_window(job, window) or not self._in_job_window(job, window, at=due):
                self._cancel('id=?', (job['id'],), '不再重试：下次重试将超出本监控时段')
            elif due != job['due']:
                state = 'pending' if due > now else job['state']
                diagnosis = job['result'].split('；', 1)[0]
                self._db.execute('UPDATE deliveries SET state=?,due=?,result=? WHERE id=?',
                    (state, due, f'{diagnosis}；按新间隔 {math.ceil(due-now)} 秒后重试', job['id']))

    @staticmethod
    def _observed_in_window(window, observed):
        settings, session, _, since = window
        return session is not None and (since is None or observed >= since) and settings.session_at(observed) == session

    def defaults(self) -> dict:
        values = dict(self._db.execute("SELECT key,value FROM meta WHERE key IN ('default_threshold','default_margin_threshold')"))
        return {'threshold': normalize_threshold(values.get('default_threshold', '50.00')),
                'margin_threshold': normalize_margin_threshold(values.get('default_margin_threshold'))}

    def _write_defaults(self, threshold, margin_threshold):
        values = (('default_threshold', normalize_threshold(threshold)),
                  ('default_margin_threshold', normalize_margin_threshold(margin_threshold) or ''))
        self._db.executemany('''INSERT INTO meta(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value''', values)

    def set_defaults(self, threshold, margin_threshold):
        """Set defaults for future locally discovered identities, not per-account overrides."""
        with self._write():
            self._write_defaults(threshold, margin_threshold)

    def accounts(self) -> list[dict]:
        rows = self._db.execute("""SELECT id,name,path,login,server,threshold,enabled,currency,
            profit,pnl_usd,loss,health,detail,last_ok,last_seen,breached,margin_threshold,margin_level,
            margin_state,margin_last_ok,margin_breached,attached FROM accounts ORDER BY
            CASE WHEN health IN ('mismatch','offline') THEN 0 WHEN breached OR margin_breached THEN 1
                 WHEN health='unsupported' THEN 2 ELSE 3 END, name,id""").fetchall()
        routes: dict[str, list[str]] = {}
        for row in self._db.execute("SELECT account_id,target_id FROM routes ORDER BY target_id"):
            routes.setdefault(row[0], []).append(row[1])
        return [dict(dict(row), attached=bool(row['attached']), enabled=bool(row["enabled"]), breached=bool(row["breached"]),
                     margin_breached=bool(row['margin_breached']), target_ids=routes.get(row["id"], [])) for row in rows]

    def _available_name(self, name, login, except_id=''):
        alias = _redact_login(name, login).casefold()
        return not any(name.casefold() == row['name'].casefold() or alias == _redact_login(row['name'], row['login']).casefold()
                       for row in self._db.execute('SELECT name,login FROM accounts WHERE id<>?', (except_id,)))

    def _insert(self, name, path, terminal_key, login, server, threshold, margin_threshold=None):
        account_id = uuid4().hex
        self._db.execute('''INSERT INTO accounts(id,name,path,terminal_key,login,server,threshold,margin_threshold)
            VALUES(?,?,?,?,?,?,?,?)''', (account_id, name, path, terminal_key, login, server, threshold, margin_threshold))
        return account_id

    def add_account(self, name, path, login, server, threshold, *, margin_threshold=None) -> str:
        name = normalize_name(name)
        login = normalize_login(login)
        threshold = normalize_threshold(threshold)
        margin_threshold = normalize_margin_threshold(margin_threshold)
        if not isinstance(server, str) or not server.strip() or len(server) > 256 or not server.isprintable():
            raise ValueError("没有读到有效的 MT5 服务器名称，请重新测试。")
        path = os.fspath(path)
        if not isinstance(path, str) or not path.strip() or "\0" in path:
            raise ValueError("没有识别到有效的本机终端路径。")
        if ntpath.basename(path).casefold() != "terminal64.exe" or not (ntpath.isabs(path) or os.path.isabs(path)):
            raise ValueError("未识别到本机 terminal64.exe 的完整路径。")
        terminal_key = _terminal_key(path)
        with self._write():
            if self._db.execute("SELECT 1 FROM accounts WHERE terminal_key=?", (terminal_key,)).fetchone():
                raise ValueError("这个本机终端已经绑定，请刷新识别结果。")
            if self._db.execute("SELECT 1 FROM accounts WHERE login=? AND server=?", (login, server)).fetchone():
                raise ValueError("此服务器上的这个账号已经添加。")
            if not self._available_name(name, login):
                raise ValueError("账户备注重复或脱敏后相同。请输入不同的备注。")
            return self._insert(name, path, terminal_key, login, server, threshold, margin_threshold)

    def adopt_local(self, path, login, server, live_paths, *, observed_at=None) -> str | None:
        """只接收经本机进程和 MT5 接口核实的身份；不同身份永远不继承任何设置。"""
        path, terminal_key = _local_terminal(path)
        login = normalize_login(login)
        if not isinstance(server, str) or not 0 < len(server) <= 256 or server != server.strip() or not server.isprintable():
            raise ValueError('本机 MT5 尚未返回有效的服务器名称。')
        live_keys = {_terminal_key(item) for item in live_paths}
        with self._write():
            timestamp = time.time()
            window = self._sync_inside(timestamp)
            if not self._observed_in_window(window, timestamp if observed_at is None else _stamp(observed_at)):
                return None
            previous = self._db.execute('SELECT * FROM accounts WHERE terminal_key=? AND attached=1', (terminal_key,)).fetchone()
            if previous and (previous['login'], previous['server']) != (login, server):
                self._failure(previous, 'mismatch', '本机终端已切换账号或服务器；原账户已暂停，保留最后有效读数。', timestamp)
                self._db.execute("UPDATE accounts SET attached=0,terminal_key='detached:' || id WHERE id=?", (previous['id'],))
            if self._db.execute('SELECT 1 FROM local_exclusions WHERE (login=? AND server=?) OR terminal_key=?',
                                (login, server, terminal_key)).fetchone():
                return None
            account = self._db.execute('SELECT * FROM accounts WHERE login=? AND server=?', (login, server)).fetchone()
            if account:
                if account['attached'] and account['terminal_key'] == terminal_key:
                    return account['id']
                if account['attached'] and account['terminal_key'] in live_keys:
                    return None
                self._db.execute("""UPDATE accounts SET path=?,terminal_key=?,attached=1,health='waiting',
                    margin_state='stale',detail='已重新识别本机账户，等待有效读数。' WHERE id=?""",
                    (path, terminal_key, account['id']))
                return account['id']
            base = '本机账户 · ' + ('尾号 ' + login[-4:] if len(login) > 4 else '账号已隐藏')
            name, suffix = base, 2
            while login in name or not self._available_name(name, login):
                name = f'{base}（{suffix}）'
                suffix += 1
            defaults = self.defaults()
            return self._insert(name, path, terminal_key, login, server, **defaults)

    def rename_account(self, account_id, name):
        name = normalize_name(name)
        with self._write():
            account = self._account(account_id)
            if not account:
                raise ValueError('找不到此账户。')
            if not self._available_name(name, account['login'], account_id):
                raise ValueError('账户备注重复或脱敏后相同。请输入不同的备注。')
            self._db.execute('UPDATE accounts SET name=? WHERE id=?', (name, account_id))

    def stop_local(self, account_id):
        with self._write():
            account = self._account(account_id)
            if account is not None:
                self._db.execute('INSERT INTO local_exclusions(login,server,terminal_key) VALUES(?,?,?)',
                                 (account['login'], account['server'], account['terminal_key'] if account['attached'] else None))
                self._cancel('account_id=?', (account_id,), '已取消：已停止监控该账户并撤销通知授权')
                self._db.execute('DELETE FROM accounts WHERE id=?', (account_id,))

    def ignored_paths(self) -> set[str]:
        return {row[0] for row in self._db.execute('SELECT terminal_key FROM local_exclusions WHERE terminal_key IS NOT NULL')}

    def ignored_count(self) -> int:
        return self._db.execute('SELECT COUNT(*) FROM local_exclusions').fetchone()[0]

    def allow_local_again(self):
        with self._write():
            self._db.execute('DELETE FROM local_exclusions')

    def targets(self) -> list[dict]:
        return [dict(row) for row in self._db.execute("SELECT id,name,kind FROM targets WHERE active=1 ORDER BY name,id")]

    @staticmethod
    def _validate_target_key(key):
        if not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', key):
            raise ValueError('无效的通知目标标识。')

    def target_key_used(self, key) -> bool:
        self._validate_target_key(key)
        return self._db.execute('SELECT 1 FROM target_keys WHERE key=?', (key,)).fetchone() is not None

    def _reserve_target_key(self, key):
        if self.target_key_used(key):
            raise ValueError('此标识已用于通知目标或凭据，不能覆盖或重复使用。')
        self._db.execute('INSERT INTO target_keys(key) VALUES(?)', (key,))

    def target_details(self, target_id) -> dict:
        self._validate_target_key(target_id)
        row = self._db.execute('''SELECT id,name,kind,COALESCE(credential_id,id) AS credential_id
            FROM targets WHERE id=? AND active=1''', (target_id,)).fetchone()
        if row is None:
            raise ValueError('找不到此通知目标，可能已被移除或替换。')
        return dict(row)

    @staticmethod
    def _target_name_key(kind, name):
        return ('webhook' if kind == 'feishu' else kind, name.strip().casefold())

    def _active_target_names(self, except_id=''):
        return {self._target_name_key(row['kind'], row['name'])
                for row in self._db.execute('SELECT kind,name FROM targets WHERE active=1 AND id<>?', (except_id,))}

    def _insert_target(self, name, kind, target_id, active_names):
        name = normalize_name(name)
        if not isinstance(kind, str) or kind not in CHANNEL:
            raise ValueError("仅支持 Webhook（含旧版飞书）、QQ 官方机器人、SMTP 邮件和 Spug 直发。")
        name_key = self._target_name_key(kind, name)
        if name_key in active_names:
            raise ValueError('同渠道名称已存在，未覆盖任何目标。')
        self._reserve_target_key(target_id)
        self._db.execute("INSERT INTO targets(id,name,kind) VALUES(?,?,?)", (target_id, name, kind))
        active_names.add(name_key)

    def add_target(self, name, kind, target_id) -> str:
        with self._write():
            self._insert_target(name, kind, target_id, self._active_target_names())
        return target_id

    def commit_target_edit(self, expected, name, *, new_credential_id=None, replacement_id=None, new_kind=None) -> str:
        """Commit against an exact active snapshot. Replacement never inherits account authorization."""
        name = normalize_name(name)
        if not isinstance(expected, Mapping) or set(expected) != {'id', 'name', 'kind', 'credential_id'}:
            raise ValueError('通知目标的编辑信息不完整，请重新打开编辑窗口。')
        if new_credential_id is not None and replacement_id is not None:
            raise ValueError('请在原目标上更新凭据，或另建收件身份；不能同时进行。')
        with self._write():
            current = self.target_details(expected['id'])
            if current != expected:
                raise ValueError('通知目标已变更，请重新打开编辑窗口核对。')
            target_id, kind = current['id'], current['kind']
            if new_kind is not None and new_kind != kind:
                if not (kind == 'spug' and new_kind == 'spug_xsend' and replacement_id is not None):
                    raise ValueError('只有旧 Spug 模板可另建为直发目标；必须使用全新标识，不能继承旧授权。')
                kind = new_kind
            names = self._active_target_names(except_id=target_id)
            if self._target_name_key(kind, name) in names:
                raise ValueError('同渠道名称已存在，未修改任何目标。')
            if replacement_id is not None:
                self._retire_target(target_id, '已取消：收件身份已更换，原授权已撤销')
                self._insert_target(name, kind, replacement_id, names)
                return replacement_id
            if new_credential_id is not None:
                self._reserve_target_key(new_credential_id)
                self._db.execute('UPDATE targets SET credential_id=? WHERE id=?', (new_credential_id, target_id))
                self._db.execute("""UPDATE deliveries SET state='pending',result='凭据已更新，等待发送'
                    WHERE target_id=? AND state='claimed'""", (target_id,))
            self._db.execute('UPDATE targets SET name=? WHERE id=?', (name, target_id))
            return target_id

    def import_notification_settings(self, target_rows, defaults, *, schedule=None, cooldown_policy=None):
        """Append registry rows and set future defaults atomically. Never import account routes or secrets."""
        if (not isinstance(target_rows, Sequence) or isinstance(target_rows, (str, bytes, bytearray))
                or not isinstance(defaults, Mapping) or set(defaults) != {'threshold', 'margin_threshold'}):
            raise ValueError('通知设置或默认阈值字段不正确，未导入。')
        with self._write():
            names = self._active_target_names()
            for row in target_rows:
                if not isinstance(row, Mapping) or set(row) != {'id', 'name', 'kind'}:
                    raise ValueError('通知目标字段不正确，未导入。')
                self._insert_target(row['name'], row['kind'], row['id'], names)
            self._write_defaults(defaults['threshold'], defaults['margin_threshold'])
            if schedule is not None:
                self._sync_inside(time.time(), schedule)
            if cooldown_policy is not None:
                self._set_cooldown_policy(cooldown_policy)

    def _destinations(self, account_id):
        return self._db.execute("""SELECT t.id,t.kind,t.name FROM targets AS t JOIN routes AS r
            ON t.id=r.target_id WHERE t.active=1 AND t.kind!='spug' AND r.account_id=? ORDER BY t.kind,t.id""", (account_id,)).fetchall()

    def _record(self, account, category, reason, actual, threshold, timestamp, text, *, target=None,
                state="local", result, event_id=None):
        target_id = target["id"] if target is not None else None
        kind = target["kind"] if target is not None else None
        title = SPUG_TITLES[category] if kind == 'spug_xsend' else None
        if target is not None and state == 'pending' and not cooldown.manual(category):
            policy = self.cooldown_policy()
            previous = cooldown.window(self._db, kind, target_id, account['id'] if account else None, category, policy)
            if previous is not None and timestamp < previous['until']:
                state, result = 'suppressed', cooldown.reason(kind, policy)
        channel = CHANNEL[kind] + " · " + target["name"] if target is not None else "本机记录"
        self._db.execute("""INSERT INTO deliveries(event_time,account_id,account,category,reason,actual,
            threshold,target_id,kind,channel,text,state,result,due,event_id,title)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (timestamp, account["id"] if account else None, account["name"] if account else "渠道配置",
                          category, reason, actual, threshold, target_id, kind, channel, text, state, result, timestamp,
                          event_id, title))

    def _emit(self, account, category, reason, actual, threshold, timestamp, text, destinations) -> int:
        if account is not None:
            text = (f"MT5 账号：{account['login']}\nMT5 服务器：{account['server']}\n"
                    f"监控 VPS：{machine_name()}\n{text}")
        args = account, category, reason, actual, threshold, timestamp, text
        if category not in ("test", "config_test") and not account["enabled"]:
            self._record(*args, result="提醒关闭，仅本机记录")
            return 0
        if not destinations:
            self._record(*args, result="未发送：账户未绑定 QQ 群" if reason == "测试主动告警" else "未发送：账户未分配通知目标")
            return 0
        event_id = uuid4().hex
        for target in destinations:
            self._record(*args, target=target, state="pending", result="等待发送", event_id=event_id)
        return len(destinations)

    def _evaluate(self, account, timestamp, *, margin=False):
        if margin:
            actual, threshold = account['margin_level'], account['margin_threshold']
            if threshold is None or account['margin_state'] != 'ok':
                return
            breached = Decimal(actual) <= Decimal(threshold)
            latch, routed, category = 'margin_breached', 'margin_routed', 'margin'
            first_reason, late_reason = '保证金比达到或低于阈值', '保证金比持续低位 · 首次发送'
            sampled_at = account['margin_last_ok']
        else:
            actual, threshold = account['loss'], account['threshold']
            if account['health'] != 'ok':
                return
            breached = Decimal(actual) >= Decimal(threshold)
            latch, routed, category = 'breached', 'loss_routed', 'loss'
            first_reason, late_reason = '浮亏达到预警金额', '持续超线 · 首次发送'
            sampled_at = account['last_ok']
        if not breached:
            if account[latch]:
                self._db.execute(f"UPDATE accounts SET {latch}=0,{routed}=0 WHERE id=?", (account['id'],))
            return
        if account[latch] and account[routed]:
            return
        destinations = self._destinations(account["id"])
        can_route = bool(account["enabled"] and destinations)
        if account[latch] and not can_route:
            return
        observed = datetime.fromtimestamp(sampled_at).strftime('%Y-%m-%d %H:%M:%S')
        text = (f'保证金比：{format_percent(actual)}\n阈值：{format_percent(threshold)}\n时间：{observed}' if margin else
                _loss_values(actual, threshold, observed))
        self._emit(account, category, late_reason if account[latch] else first_reason, actual, threshold, timestamp, text, destinations)
        self._db.execute(f"UPDATE accounts SET {latch}=1,{routed}=? WHERE id=?", (int(can_route), account['id']))

    def _margin_sample(self, account_id, margin, margin_level, timestamp):
        try:
            used = _terminal_decimal(margin)
            if used < 0:
                raise ValueError
            if used == 0:
                self._db.execute("""UPDATE accounts SET margin_level=NULL,margin_last_ok=?,margin_state='no_margin',
                    margin_breached=0,margin_routed=0 WHERE id=?""", (timestamp, account_id))
                return
            level = _fixed(_terminal_decimal(margin_level))
        except ValueError:
            self._db.execute("UPDATE accounts SET margin_state='invalid' WHERE id=?", (account_id,))
            return
        self._db.execute("UPDATE accounts SET margin_level=?,margin_last_ok=?,margin_state='ok' WHERE id=?",
                         (level, timestamp, account_id))

    def sample(self, account_id, login, server, currency, profit, now=None, *, margin_level=None, margin=None) -> bool:
        timestamp = _stamp(now)
        with self._write():
            if not self._observed_in_window(self._sync_inside(time.time()), timestamp):
                return False
            account = self._account(account_id)
            if account is None or not account['attached']:
                return False
            if str(login) != account["login"] or server != account["server"]:
                self._failure(account, "mismatch", "实际账号或服务器与绑定不一致，已停止采集。", timestamp)
                return False
            self._db.execute('UPDATE accounts SET last_seen=? WHERE id=?', (timestamp, account_id))
            try:
                raw = _terminal_decimal(profit)
            except ValueError:
                self._failure(account, "offline", "未读到有效的账户浮动盈亏，已保留上次有效值。", timestamp)
                self._margin_sample(account_id, margin, margin_level, timestamp)
                self._evaluate(self._account(account_id), timestamp, margin=True)
                return False
            code = _clean_text(currency, 32).upper() if currency else "未知"
            self._margin_sample(account_id, margin, margin_level, timestamp)
            try:
                pnl_usd = as_usd_profit(code, raw)
            except ValueError:
                detail = f"不支持账户币种 {code}，已暂停金额报警（仅支持 USD、USC）。"
                if account["health"] != "unsupported" or account["currency"] != code:
                    self._record(account, "currency", "币种不支持", None, None, timestamp, "", result=detail)
                self._db.execute("""UPDATE accounts SET currency=?,profit=?,health='unsupported',
                    detail=?,outage=0 WHERE id=?""", (code, format(raw, "f"), detail, account_id))
                self._evaluate(self._account(account_id), timestamp, margin=True)
                return False
            self._db.execute("""UPDATE accounts SET currency=?,profit=?,pnl_usd=?,loss=?,health='ok',detail='',
                last_ok=?,outage=0 WHERE id=?""", (code, format(raw, 'f'), pnl_usd, _loss_from_pnl(pnl_usd), timestamp, account_id))
            account = self._account(account_id)
            self._evaluate(account, timestamp)
            self._evaluate(account, timestamp, margin=True)
        return True

    def _failure(self, account, health, detail, timestamp):
        if account["health"] == "mismatch" and health != "mismatch":
            return
        detail = _redact_login(_clean_text(detail), account["login"])
        if not account["outage"]:
            reason = "数据中断 · 绑定不符" if health == "mismatch" else "数据中断 · 终端不可用"
            observed = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
            text = f"状态：{reason}\n检测时间：{observed}"
            self._emit(account, "outage", reason, None, None, timestamp, text, self._destinations(account["id"]))
        self._db.execute("UPDATE accounts SET health=?,detail=?,outage=1,margin_state='stale' WHERE id=?",
                         (health, detail, account["id"]))

    def failure(self, account_id, health, detail, now=None):
        if health not in ("offline", "mismatch"):
            raise ValueError("无效的采集故障类型。")
        with self._write():
            timestamp = _stamp(now)
            if not self._observed_in_window(self._sync_inside(time.time()), timestamp):
                return
            account = self._account(account_id)
            if account is not None and account['attached']:
                self._failure(account, health, detail, timestamp)

    def _cancel(self, condition, values, reason):
        self._db.execute("UPDATE deliveries SET state='cancelled',result=? WHERE state IN ('pending','claimed') AND "
                         + condition, (reason, *values))
        self._db.execute("UPDATE deliveries SET state='sending_revoked',result='发送中：授权已变更，不能撤回；不会重试' "
                         "WHERE state='sending' AND " + condition, values)

    def update_account(self, account_id, *, threshold=None, enabled=None, target_ids=None, margin_threshold=_UNCHANGED):
        if threshold is not None:
            threshold = normalize_threshold(threshold)
        if margin_threshold is not _UNCHANGED:
            margin_threshold = normalize_margin_threshold(margin_threshold)
        if enabled is not None and enabled not in (False, True):
            raise ValueError("提醒开关的值无效。")
        if isinstance(target_ids, str):
            raise ValueError("请选择有效的通知目标。")
        targets = set(target_ids) if target_ids is not None else None
        with self._write():
            timestamp = time.time()
            window = self._sync_inside(timestamp)
            account = self._account(account_id)
            if account is None:
                raise ValueError("找不到此账户。")
            previous = {row[0] for row in self._db.execute("SELECT target_id FROM routes WHERE account_id=?", (account_id,))}
            if targets is not None:
                if not targets <= {row[0] for row in self._db.execute("SELECT id FROM targets WHERE active=1 AND kind!='spug'")}:
                    raise ValueError('通知目标已移除或停用，请重新选择。')
                for removed in previous - targets:
                    self._db.execute("DELETE FROM routes WHERE account_id=? AND target_id=?", (account_id, removed))
                    self._cancel("account_id=? AND target_id=?", (account_id, removed), "已取消：账户不再授权此目标")
                self._db.executemany("INSERT INTO routes(account_id,target_id) VALUES(?,?)",
                                     ((account_id, target) for target in targets - previous))
            if enabled is not None:
                self._db.execute("UPDATE accounts SET enabled=? WHERE id=?", (int(enabled), account_id))
                if not enabled:
                    self._cancel("account_id=? AND category!='test'", (account_id,), "已取消：账户提醒已关闭")
            if threshold is not None:
                self._db.execute("UPDATE accounts SET threshold=? WHERE id=?", (threshold, account_id))
            if margin_threshold is not _UNCHANGED:
                self._db.execute("UPDATE accounts SET margin_threshold=? WHERE id=?", (margin_threshold, account_id))
                if margin_threshold is None:
                    self._cancel("account_id=? AND category='margin'", (account_id,), "已取消：保证金比预警已关闭")
                    self._db.execute("UPDATE accounts SET margin_breached=0,margin_routed=0 WHERE id=?", (account_id,))
            account = self._account(account_id)
            if window[1] is not None:
                self._evaluate(account, timestamp)
                self._evaluate(account, timestamp, margin=True)

    def remove_account(self, account_id):
        with self._write():
            self._cancel("account_id=?", (account_id,), "已取消：账户已移除")
            self._db.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def remove_target(self, target_id):
        with self._write():
            self._retire_target(target_id, '已取消：通知目标已移除')

    def _retire_target(self, target_id, reason):
        self._cancel('target_id=?', (target_id,), reason)
        self._db.execute('DELETE FROM routes WHERE target_id=?', (target_id,))
        self._db.execute('UPDATE targets SET active=0 WHERE id=?', (target_id,))

    def _test_scope(self, account_id, target_id):
        if (account_id is None) == (target_id is None):
            raise ValueError("请选择一个账户或一个渠道目标进行测试。")
        if account_id is not None:
            account = self._account(account_id)
            if account is None:
                raise ValueError('账户已移除或变更，请重新选择后测试。')
            return account, self._destinations(account_id)
        target = self._db.execute('SELECT id,name,kind FROM targets WHERE active=1 AND id=?', (target_id,)).fetchone()
        if target is None:
            raise ValueError('通知目标已移除或变更，请重新选择后测试。')
        if target['kind'] == 'spug':
            raise ValueError(LEGACY_SPUG)
        return None, [target]

    @staticmethod
    def _spug_ids(destinations):
        return {target['id'] for target in destinations if target['kind'] == 'spug_xsend'}

    def test_spug_targets(self, account_id=None, target_id=None) -> set[str]:
        _, destinations = self._test_scope(account_id, target_id)
        return self._spug_ids(destinations)

    def queue_test(self, account_id=None, target_id=None, *, expected_spug=None) -> int:
        with self._write():
            account, destinations = self._test_scope(account_id, target_id)
            if expected_spug is not None and self._spug_ids(destinations) != expected_spug:
                raise ValueError('Spug 直发目标已变更，未发送任何测试。请重新确认后测试。')
            if account is not None:
                return self._emit(account, "test", "手动测试通知", None, None, time.time(),
                                  "测试通知：请核对此账户的收件目标。", destinations)
            return self._emit(None, 'config_test', '通知设置 · 主动测试', None, None, time.time(),
                              '测试通知：这是主动发送的渠道测试，不含账户数据。', destinations)

    def queue_qq_test(self, account_id) -> int:
        with self._write():
            account = self._account(account_id)
            if account is None:
                raise ValueError("找不到此账户。")
            groups = [target for target in self._destinations(account_id) if target['kind'] == 'qq']
            return self._emit(account, 'test', '测试主动告警', None, None, time.time(),
                              '测试主动告警：请核对此账户授权的 QQ 群。', groups)

    def history(self, limit=HISTORY_LIMIT) -> list[dict]:
        rows = self._db.execute("""SELECT h.event_time AS time,account,reason,actual,threshold,channel,result,text AS message,title,
            CASE category WHEN 'margin' THEN '%' WHEN 'loss' THEN 'USD' END AS unit
            FROM delivery_history AS h CROSS JOIN deliveries AS d WHERE d.id=h.id
            ORDER BY h.event_time DESC,h.id DESC LIMIT ?""", (min(max(int(limit), 0), HISTORY_LIMIT),))
        return [dict(row) for row in rows]

    def _entitled(self, job):
        if job['is_fallback'] != 0 or job['kind'] == 'spug':
            return False
        if job['kind'] == 'spug_xsend' and (job['category'] not in SPUG_TITLES or job['title'] != SPUG_TITLES[job['category']]
                or not job['text']
                or job['state'] in ('pending', 'claimed') and job['attempts'] != 0):
            return False
        if not self._db.execute("SELECT 1 FROM targets WHERE id=? AND active=1 AND kind=?", (job["target_id"], job["kind"])).fetchone():
            return False
        if job["account_id"] is None:
            legacy_test = job['category'] == 'test' and job['kind'] in ('feishu', 'smtp')
            return ((job['category'] == 'config_test' or legacy_test)
                    and job['actual'] is None and job['threshold'] is None)
        if job['category'] == 'config_test':
            return False
        if job['category'] == 'margin' and not self._db.execute("SELECT 1 FROM accounts WHERE id=? AND margin_threshold IS NOT NULL",
                                                               (job['account_id'],)).fetchone():
            return False
        return self._db.execute("""SELECT 1 FROM accounts a JOIN routes r ON a.id=r.account_id
            WHERE a.id=? AND r.target_id=? AND (a.enabled=1 OR ?='test')""",
                                (job["account_id"], job["target_id"], job["category"])).fetchone() is not None

    def claim(self, now=None) -> dict | None:
        with self._write():
            timestamp = _stamp(now)
            window = self._sync_inside(timestamp)
            while True:
                job = self._db.execute("SELECT * FROM deliveries WHERE state='pending' AND due<=? ORDER BY due,id LIMIT 1",
                                       (timestamp,)).fetchone()
                if job is None:
                    return None
                if not self._in_job_window(job, window):
                    self._cancel('id=?', (job['id'],), '已取消：不在本监控时段，不补发')
                    continue
                if not self._entitled(job):
                    self._cancel("id=?", (job["id"],), "已取消：没有当前授权")
                    continue
                if self._cooling(job, timestamp, window):
                    continue
                result = {key: job[key] for key in ('id', 'target_id', 'kind', 'text')}
                if job['account_id'] is not None and result['text'].startswith('账户备注：'):
                    result['text'] = result['text'].partition('\n')[2]
                preparing = (job['result'].split('；', 1)[0] + '；准备重试') if job['retry_anchor'] is not None else '准备发送'
                self._db.execute("UPDATE deliveries SET state='claimed',result=?,text=? WHERE id=?",
                                 (preparing, result['text'], job['id']))
                if cooldown.manual(job['category']):
                    result['manual_test'] = True
                if job['kind'] == 'spug_xsend':
                    result['title'] = job['title']
                result['credential_id'] = self.target_details(job['target_id'])['credential_id']
                return result

    def unresolved_cooldown_targets(self, now=None) -> list[dict]:
        return [dict(row) for row in self._db.execute('''SELECT t.id,t.name,t.kind,COALESCE(t.credential_id,t.id) AS credential_id
            FROM targets AS t WHERE t.active=1 AND t.kind!='spug' AND EXISTS (SELECT 1 FROM delivery_cooldowns AS c
            WHERE c.route_key='id:'||t.id AND c.attempt_at>?) AND NOT EXISTS (SELECT 1 FROM delivery_destination_keys AS d
            WHERE d.target_id=t.id) ORDER BY t.id''', (_stamp(now) - cooldown.MAX_MINUTES * 60,))]

    def bind_cooldown_destination(self, target_id, expected_credential_id, digest) -> bool:
        with self._write():
            if not self._db.execute('SELECT 1 FROM targets WHERE active=1 AND id=? AND COALESCE(credential_id,id)=?',
                                    (target_id, expected_credential_id)).fetchone():
                return False
            cooldown.bind(self._db, target_id, digest)
            return True

    def _cooling(self, job, now, window):
        if cooldown.manual(job['category']):
            return False
        policy = self.cooldown_policy()
        previous = cooldown.window(self._db, job['kind'], job['target_id'], job['account_id'], job['category'], policy)
        until = None if job['retry_anchor'] is None else job['retry_anchor'] + policy.minutes(job['kind']) * 60
        if previous is not None:
            if job['attempts'] and previous['owner'] == job['id']:
                until = previous['until'] if until is None else max(until, previous['until'])
            elif job['event_time'] < previous['until'] or now < previous['until']:
                self._db.execute("UPDATE deliveries SET state='suppressed',result=? WHERE id=?",
                                 (cooldown.reason(job['kind'], policy), job['id']))
                return True
        if until is None or now >= until:
            return False
        if self._in_job_window(job, window, at=until):
            self._db.execute("UPDATE deliveries SET state='pending',due=?,result='文字通知冷却中，等待本条失败投递重试' WHERE id=?",
                             (until, job['id']))
        else:
            self._cancel('id=?', (job['id'],), '不再重试：下次重试将超出本监控时段')
        return True

    def preflight_qq(self, job_id, expected_credential_id=None, *, now=None, destination_key=None) -> bool:
        return self._admit(job_id, expected_credential_id, now, destination_key, check_only=True)

    def _in_job_window(self, job, window, *, at=None):
        settings, session, _, _ = window
        return (job['category'] in ('test', 'config_test') or
                session is not None and settings.session_at(job['event_time'] if at is None else at) == session)

    def xsend_still_authorized(self, job_id, expected_credential_id, *, now=None) -> bool:
        with self._write():
            window = self._sync_inside(_stamp(now))
            job = self._db.execute("SELECT * FROM deliveries WHERE id=? AND kind='spug_xsend' AND state='sending'", (job_id,)).fetchone()
            return bool(job is not None and self._in_job_window(job, window) and self._entitled(job)
                        and self.target_details(job['target_id'])['credential_id'] == expected_credential_id)

    def authorized(self, job_id, expected_credential_id=None, *, now=None, destination_key=None) -> bool:
        """Reserve each address window and transition to sending atomically, immediately before external I/O."""
        return self._admit(job_id, expected_credential_id, now, destination_key, check_only=False)

    def _admit(self, job_id, expected_credential_id, now, destination_key, *, check_only):
        with self._write():
            timestamp = _stamp(now)
            window = self._sync_inside(timestamp)
            job = self._db.execute("SELECT * FROM deliveries WHERE id=? AND state='claimed'", (job_id,)).fetchone()
            if job is None or (check_only and job['kind'] != 'qq'):
                return False
            if not self._in_job_window(job, window):
                self._cancel('id=?', (job_id,), '已取消：不在本监控时段，不补发')
                return False
            if not self._entitled(job):
                self._cancel("id=?", (job_id,), "已取消：没有当前授权")
                return False
            if (expected_credential_id is not None and
                    self.target_details(job['target_id'])['credential_id'] != expected_credential_id):
                return False
            manual = cooldown.manual(job['category'])
            if manual:
                if not cooldown.admit_manual(self._db, job, destination_key, check_only=check_only):
                    return False
            else:
                if destination_key is not None:
                    cooldown.bind(self._db, job['target_id'], destination_key)
                if self._cooling(job, timestamp, window):
                    return False
            if check_only:
                return True
            if not manual:
                cooldown.reserve(self._db, job, timestamp)
            anchor = timestamp if not manual and job['kind'] in ('smtp','webhook','feishu') else None
            self._db.execute("UPDATE deliveries SET state='sending',result='发送中',attempts=attempts+1,retry_anchor=? WHERE id=?",
                             (anchor, job_id))
            return True

    def _finish_qq(self, job, error, attempts):
        if error is None:
            state, result = 'sent', 'QQ 接口已受理（不代表群内展示或手机送达）'
        else:
            diagnostic = _qq_diagnostic(error)
            state = 'unknown' if diagnostic.startswith('投递结果未知') else 'failed'
            result = diagnostic + '；未重复请求 QQ'
        self._db.execute("UPDATE deliveries SET state=?,result=?,attempts=? WHERE id=?", (state, result, attempts, job['id']))

    def finish(self, job_id, error=None, now=None):
        """Error must be a sanitized, user-facing diagnostic, not a remote reply or raw exception."""
        with self._write():
            timestamp = _stamp(now)
            window = self._sync_inside(timestamp)
            job = self._db.execute("SELECT * FROM deliveries WHERE id=? AND state IN ('claimed','sending','sending_revoked')",
                                   (job_id,)).fetchone()
            if job is None:
                return
            attempts = job["attempts"] + int(job["state"] == "claimed")
            if job['kind'] == 'qq':
                self._finish_qq(job, error, attempts)
                return
            if job['kind'] == 'spug':
                self._db.execute("UPDATE deliveries SET state='unknown',result=? WHERE id=?", (LEGACY_SPUG, job_id))
                return
            if job['kind'] == 'spug_xsend':
                state, result = _xsend_outcome(error, job['state'])
                self._db.execute('UPDATE deliveries SET state=?,result=?,attempts=? WHERE id=?',
                                 (state, result, attempts, job_id))
                return
            due, anchor = timestamp, None
            if error is None:
                state, result = "sent", f"渠道已接受（第 {attempts} 次尝试）"
            else:
                diagnostic = _clean_text(error) or "渠道未确认成功"
                if diagnostic.startswith("投递结果未知"):
                    state, result = "unknown", diagnostic + "；为避免重复未自动重发"
                elif not self._in_job_window(job, window):
                    state, result = 'cancelled', '未再发送：监控时段已结束或变更；' + diagnostic
                elif job["state"] == "sending_revoked" or not self._entitled(job):
                    state, result = "cancelled", "未再发送：授权已变更；" + diagnostic
                elif attempts < MAX_ATTEMPTS:
                    if cooldown.manual(job['category']):
                        due = timestamp + TEST_RETRY_SECONDS
                    else:
                        anchor = job['retry_anchor'] if job['state'] == 'sending' and job['retry_anchor'] is not None else timestamp
                        due = max(timestamp, anchor + self.cooldown_policy().minutes(job['kind']) * 60)
                    if not self._in_job_window(job, window, at=due):
                        state, result = 'cancelled', '不再重试：下次重试将超出本监控时段；' + diagnostic
                    else:
                        delay = math.ceil(due - timestamp)
                        state, result = "pending", f"第 {attempts} 次失败：{diagnostic}；{delay} 秒后重试"
                else:
                    state, result = "failed", f"失败（已尝试 {attempts} 次）：{diagnostic}"
            self._db.execute("UPDATE deliveries SET state=?,result=?,attempts=?,due=?,retry_anchor=? WHERE id=?",
                             (state, result, attempts, due, anchor if state == 'pending' else None, job_id))
