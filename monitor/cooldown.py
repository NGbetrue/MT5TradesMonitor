"""Persistent per-destination admission windows; all writes use the caller's SQLite transaction."""

import re


TEXT_SECONDS = 300
VOICE_SECONDS = 1800


def manual(category):
    return category in ('test', 'config_test')


def seconds(kind):
    return VOICE_SECONDS if kind in ('spug', 'spug_xsend') else TEXT_SECONDS


def reason(kind):
    if kind == 'spug_xsend':
        return 'Spug 直发 30 分钟冷却：仅记录，不补发'
    return ('语音呼叫 30 分钟冷却' if kind == 'spug' else '文字通知 5 分钟冷却') + '：仅记录，不补发'


def scope(kind, account_id, category):
    if kind == 'spug_xsend':
        return 'xsend', '', 'all'
    if kind == 'spug':
        return 'voice', '', 'all'
    return 'text', account_id or '', category


def _put(db, keys, period, until, owner):
    db.executemany('''INSERT INTO delivery_cooldowns(route_key,family,account_key,category,until,owner)
        VALUES(?,?,?,?,?,?) ON CONFLICT(route_key,family,account_key,category) DO UPDATE SET
        until=excluded.until,owner=excluded.owner WHERE excluded.until>delivery_cooldowns.until''',
        ((key, *period, until, owner) for key in keys))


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
    db.execute('''INSERT INTO delivery_cooldowns(route_key,family,account_key,category,until,owner)
        SELECT ?,family,account_key,category,until,owner FROM delivery_cooldowns WHERE route_key=?
        ON CONFLICT(route_key,family,account_key,category) DO UPDATE SET until=excluded.until,owner=excluded.owner
        WHERE excluded.until>delivery_cooldowns.until''', ('sha256:' + digest, 'id:' + target_id))


def window(db, kind, target_id, account_id, category):
    if manual(category):
        return None
    keys = keys_for(db, target_id)
    return db.execute('''SELECT until,owner FROM delivery_cooldowns WHERE route_key IN (?,?)
        AND family=? AND account_key=? AND category=? ORDER BY until DESC,owner DESC LIMIT 1''',
        (keys[0], keys[-1], *scope(kind, account_id, category))).fetchone()


def reserve(db, job, now):
    if manual(job['category']):
        return
    _put(db, keys_for(db, job['target_id']), scope(job['kind'], job['account_id'], job['category']),
         now + seconds(job['kind']), job['id'])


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
        _put(db, ['id:' + row['target_id']], scope(kind, row['account_id'], row['category']), until, row['id'])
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
