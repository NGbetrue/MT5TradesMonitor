"""Persistent per-destination admission windows; all writes use the caller's SQLite transaction."""

from collections.abc import Mapping
from dataclasses import dataclass
import json
import re


TEXT_SECONDS = 300
VOICE_SECONDS = 1800
MAX_MINUTES = 1440


@dataclass(frozen=True)
class CooldownPolicy:
    scope: str = 'shared'
    normal_minutes: int = 5
    spug_minutes: int = 30

    def __post_init__(self):
        if type(self.scope) is not str or self.scope not in ('shared', 'account'):
            raise ValueError('冷却范围须为所有账户共享或每个账户独立。')
        if any(type(value) is not int or not 1 <= value <= MAX_MINUTES for value in (self.normal_minutes, self.spug_minutes)):
            raise ValueError('冷却间隔须为 1 至 1440 之间的整分钟数。')

    def as_dict(self):
        return {'scope': self.scope, 'normal_minutes': self.normal_minutes, 'spug_minutes': self.spug_minutes}

    @classmethod
    def from_dict(cls, values):
        if not isinstance(values, Mapping) or set(values) != {'scope', 'normal_minutes', 'spug_minutes'}:
            raise ValueError('告警冷却策略字段不完整或不受支持。')
        return cls(**values)

    def minutes(self, kind):
        return self.spug_minutes if kind in ('spug', 'spug_xsend') else self.normal_minutes


def configured(db):
    row = db.execute("SELECT value FROM meta WHERE key='cooldown_policy'").fetchone()
    if row is None:
        return CooldownPolicy()
    try:
        return CooldownPolicy.from_dict(json.loads(row[0]))
    except (ValueError, TypeError, RecursionError):
        raise ValueError('告警冷却策略记录损坏，未发送；请核对数据文件或恢复备份。') from None


def manual(category):
    return category in ('test', 'config_test')


def seconds(kind):
    return VOICE_SECONDS if kind in ('spug', 'spug_xsend') else TEXT_SECONDS


def reason(kind, policy):
    family = 'Spug 直发' if kind == 'spug_xsend' else '文字通知'
    return f'{family} {policy.minutes(kind)} 分钟冷却：仅记录，不补发'


def _legacy_scope(kind, account_id, category):
    if kind == 'spug_xsend':
        return 'xsend', '', 'all'
    if kind == 'spug':
        return 'voice', '', 'all'
    return 'text', account_id or '', category


_NEWER = ''' ON CONFLICT(route_key,family,account_key) DO UPDATE SET
    attempt_at=excluded.attempt_at,owner=excluded.owner WHERE
    (excluded.attempt_at,excluded.owner)>(delivery_cooldowns.attempt_at,delivery_cooldowns.owner)'''


def keys_for(db, target_id):
    row = db.execute('SELECT digest FROM delivery_destination_keys WHERE target_id=?', (target_id,)).fetchone()
    keys = ['id:' + target_id]
    if row is not None:
        keys.append('sha256:' + row[0])
    return keys


def _validate_digest(digest):
    if not isinstance(digest, str) or re.fullmatch('[0-9a-f]{64}', digest) is None:
        raise ValueError('通知目的地标识无效；不接受网址、邮箱或明文凭据。')


def bind(db, target_id, digest):
    _validate_digest(digest)
    old = db.execute('SELECT digest FROM delivery_destination_keys WHERE target_id=?', (target_id,)).fetchone()
    if old is not None and old[0] == digest:
        return
    db.execute('''INSERT INTO delivery_destination_keys(target_id,digest) VALUES(?,?)
        ON CONFLICT(target_id) DO UPDATE SET digest=excluded.digest''', (target_id, digest))
    db.execute('''INSERT INTO delivery_cooldowns(route_key,family,account_key,attempt_at,owner)
        SELECT ?,family,account_key,attempt_at,owner FROM delivery_cooldowns WHERE route_key=?''' + _NEWER,
        ('sha256:' + digest, 'id:' + target_id))


def window(db, kind, target_id, account_id, category, policy):
    if manual(category):
        return None
    family = 'xsend' if kind == 'spug_xsend' else 'text'
    account_filter = '' if policy.scope == 'shared' else " AND account_key IN ('',?)"
    options = () if policy.scope == 'shared' else (account_id or '',)
    query = ('SELECT attempt_at+? AS until,owner FROM delivery_cooldowns WHERE route_key=? AND family=?'
             + account_filter + ' ORDER BY attempt_at DESC,owner DESC LIMIT 1')
    matches = (db.execute(query, (policy.minutes(kind) * 60, key, family, *options)).fetchone()
               for key in keys_for(db, target_id))
    return max((row for row in matches if row is not None), default=None, key=lambda row: (row['until'], row['owner']))


def reserve(db, job, now):
    if manual(job['category']):
        return
    family = 'xsend' if job['kind'] == 'spug_xsend' else 'text'
    db.executemany('INSERT INTO delivery_cooldowns(route_key,family,account_key,attempt_at,owner) VALUES(?,?,?,?,?)' + _NEWER,
        ((key, family, job['account_id'] or '', now, job['id']) for key in keys_for(db, job['target_id'])))


def admit_manual(db, job, digest, *, check_only):
    """One external request per identical recipient in this click, never a time window."""
    if not job['event_id']:
        db.execute("UPDATE deliveries SET state='cancelled',result='缺少测试批次，未发送；请重新点击测试' WHERE id=?", (job['id'],))
        return False
    if digest is None:
        return True
    _validate_digest(digest)
    key = job['event_id'], digest
    reserved = db.execute('SELECT owner FROM manual_test_dispatches WHERE event_id=? AND digest=?', key).fetchone()
    if reserved is not None and reserved[0] != job['id']:
        db.execute("UPDATE deliveries SET state='suppressed',result='同一次测试已请求相同目的地和通道，未重复发送' WHERE id=?", (job['id'],))
        return False
    if reserved is None and not check_only:
        db.execute('INSERT INTO manual_test_dispatches(event_id,digest,owner) VALUES(?,?,?)', (*key, job['id']))
    return True


def upgrade(db, now):
    db.execute('''CREATE TABLE delivery_cooldowns(route_key TEXT NOT NULL,family TEXT NOT NULL,
        account_key TEXT NOT NULL,category TEXT NOT NULL,until REAL NOT NULL,owner INTEGER NOT NULL,
        PRIMARY KEY(route_key,family,account_key,category)) WITHOUT ROWID''')
    db.execute('''CREATE TABLE delivery_destination_keys(target_id TEXT PRIMARY KEY NOT NULL,digest TEXT NOT NULL)
        WITHOUT ROWID''')
    rows = db.execute('''SELECT id,target_id,kind,account_id,category,event_time,due,state,attempts FROM deliveries
        WHERE target_id IS NOT NULL AND is_fallback=0 AND category NOT IN ('test','config_test')
        AND (attempts>0 OR state IN ('sent','unknown','sending','sending_revoked'))
        ORDER BY id''')
    for row in rows:
        kind = row['kind']
        if kind not in ('spug', 'smtp', 'webhook', 'feishu', 'qq'):
            continue
        missing_receipt_time = kind in ('qq', 'spug') and row['state'] in ('sent', 'unknown', 'failed')
        if row['state'] in ('sending', 'sending_revoked') or missing_receipt_time:
            stamp = now
        else:
            stamp = min(now, max(row['event_time'], row['due']))
        until = stamp + seconds(kind)
        db.execute('''INSERT INTO delivery_cooldowns(route_key,family,account_key,category,until,owner)
            VALUES(?,?,?,?,?,?) ON CONFLICT(route_key,family,account_key,category) DO UPDATE SET
            until=excluded.until,owner=excluded.owner WHERE excluded.until>delivery_cooldowns.until''',
            ('id:' + row['target_id'], *_legacy_scope(kind, row['account_id'], row['category']), until, row['id']))
        if kind in ('smtp', 'webhook', 'feishu') and row['state'] in ('pending','claimed') and row['attempts']:
            db.execute('UPDATE deliveries SET due=MAX(due,?) WHERE id=?', (until, row['id']))


def separate_manual_tests(db, open_states):
    """v11: preserve real or unidentifiable cooldowns; an upgrade is not consent to retest."""
    db.execute("""DELETE FROM delivery_cooldowns WHERE family='text' AND category IN ('test','config_test')
        OR (family IN ('voice','xsend') AND EXISTS (SELECT 1 FROM deliveries AS d WHERE d.id=delivery_cooldowns.owner
        AND d.category IN ('test','config_test') AND ((family='voice' AND d.kind='spug') OR (family='xsend' AND d.kind='spug_xsend'))))""")
    db.execute("""UPDATE deliveries SET state='cancelled',result='升级后未补发旧版手动测试；请重新点击测试'
        WHERE category IN ('test','config_test') AND state IN ('pending','claimed')""")
    db.execute('''CREATE TABLE IF NOT EXISTS manual_test_dispatches(event_id TEXT NOT NULL,digest TEXT NOT NULL,
        owner INTEGER NOT NULL,PRIMARY KEY(event_id,digest)) WITHOUT ROWID''')
    db.execute(f"""CREATE INDEX IF NOT EXISTS open_manual_batch ON deliveries(event_id)
        WHERE category IN ('test','config_test') AND state IN {open_states}""")
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS finish_manual_batch AFTER UPDATE OF state ON deliveries
        WHEN NEW.category IN ('test','config_test') AND NEW.state NOT IN {open_states}
        BEGIN DELETE FROM manual_test_dispatches WHERE event_id=NEW.event_id AND NOT EXISTS
            (SELECT 1 FROM deliveries WHERE event_id=NEW.event_id AND category IN ('test','config_test')
             AND state IN {open_states}); END""")


def upgrade_policy(db):
    if 'retry_anchor' not in {row[1] for row in db.execute('PRAGMA table_info(deliveries)')}:
        db.execute('ALTER TABLE deliveries ADD COLUMN retry_anchor REAL')
    if 'attempt_at' in {row[1] for row in db.execute('PRAGMA table_info(delivery_cooldowns)')}:
        return
    db.execute('ALTER TABLE delivery_cooldowns RENAME TO fixed_cooldowns_v11')
    db.execute('''CREATE TABLE delivery_cooldowns(route_key TEXT NOT NULL, family TEXT NOT NULL,
        account_key TEXT NOT NULL, attempt_at REAL NOT NULL, owner INTEGER NOT NULL,
        PRIMARY KEY(route_key,family,account_key)) WITHOUT ROWID''')
    db.execute('''INSERT INTO delivery_cooldowns(route_key,family,account_key,attempt_at,owner)
        SELECT c.route_key,c.family,CASE WHEN c.family='text' THEN c.account_key
          WHEN ((c.family='xsend' AND d.kind='spug_xsend') OR (c.family='voice' AND d.kind='spug'))
            AND d.category IN ('loss','margin','outage') AND d.account_id IS NOT NULL
            AND (c.route_key='id:'||d.target_id OR c.route_key LIKE 'sha256:%') THEN d.account_id ELSE '' END,
        c.until-CASE c.family WHEN 'text' THEN 300 ELSE 1800 END,c.owner
        FROM fixed_cooldowns_v11 AS c LEFT JOIN deliveries AS d ON d.id=c.owner
        WHERE c.category NOT IN ('test','config_test') AND (d.id IS NULL OR d.category NOT IN ('test','config_test'))''' + _NEWER)
    db.execute('DROP TABLE fixed_cooldowns_v11')
    db.execute("""UPDATE deliveries SET retry_anchor=due-300 WHERE attempts>0 AND state IN ('pending','claimed')
        AND kind IN ('smtp','webhook','feishu') AND category NOT IN ('test','config_test')""")
    db.execute('CREATE INDEX recent_target_attempts ON delivery_cooldowns(route_key,family,attempt_at DESC,owner DESC)')
