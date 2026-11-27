import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from monitor.spug import XSendGroup, XSendReceipt
from monitor.store import Store


class XSendStoreTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'live.sqlite3'
        self.now = 1_700_000_000.0
        self.enterContext(patch('monitor.store.time.time', new=lambda: self.now))
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.legacy = self.store.add_target('原 Spug', 'spug', 'template')
        self.mail = self.store.add_target('邮件', 'smtp', 'mail')
        self.account = self.store.add_account('测试账户', r'C:\synthetic\terminal64.exe', '80120101', 'Sim', '50')
        self.token = 'synthetic-offline-xsend-token'
        self.digest = hashlib.sha256(('https://push.spug.cc/xsend/' + self.token).encode()).hexdigest()

    def new(self, key='new'):
        return self.store.add_target('直发 ' + key, 'spug_xsend', key)

    def round(self, key):
        self.store.queue_test(target_id=key, expected_spug={key})
        job = self.store.claim()
        self.assertIsNotNone(job)
        self.assertEqual((job['target_id'], job['title']), (key, '通知测试'))
        self.assertTrue(self.store.authorized(job['id'], job['credential_id'], destination_key=self.digest))
        return job

    def downgrade(self, *, fail=False):
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('''DROP TRIGGER finish_manual_batch; DROP INDEX open_manual_batch; DROP TABLE manual_test_dispatches;
                ALTER TABLE deliveries DROP COLUMN retry_anchor; ALTER TABLE deliveries DROP COLUMN title;
                DROP TABLE delivery_cooldowns; CREATE TABLE delivery_cooldowns(route_key TEXT NOT NULL,family TEXT NOT NULL,
                account_key TEXT NOT NULL,category TEXT NOT NULL,until REAL NOT NULL,owner INTEGER NOT NULL,
                PRIMARY KEY(route_key,family,account_key,category)) WITHOUT ROWID; PRAGMA user_version=8;''')
            db.execute('INSERT INTO routes(account_id,target_id) VALUES(?,?)', (self.account, self.legacy))
            for state in ('pending','claimed','sending','sending_revoked','sent','failed','unknown'):
                db.execute('''INSERT INTO deliveries(event_time,account_id,account,category,reason,target_id,kind,channel,text,
                    state,result,attempts,due) VALUES(10,?,'测试账户','loss',?,?,'spug','Spug 语音 · 原 Spug','浮亏告警',?,
                    '历史回执',?,10)''', (self.account, state, self.legacy, state, int(state not in ('pending','claimed'))))
            if fail:
                db.execute("CREATE TRIGGER fail_v9 BEFORE UPDATE ON deliveries WHEN OLD.kind='spug' BEGIN SELECT RAISE(ABORT,'synthetic'); END")
            db.commit()

    def test_legacy_v8_migration_retires_only_old_outbound_jobs_and_routes_not_latches_or_saved_targets(self):
        self.store.update_account(self.account, target_ids=[self.mail], margin_threshold='100')
        self.store.sample(self.account, '80120101', 'Sim', 'USC', -5000, self.now, margin=2, margin_level=90)
        original, = self.store.accounts()
        self.downgrade()
        self.store = Store(self.path)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 12)
        self.assertEqual(self.store.accounts(), [original])
        self.assertEqual(self.store.target_details(self.legacy)['kind'], 'spug')
        self.assertTrue(original['breached'] and original['margin_breached'])
        old = {row['reason']: dict(row) for row in self.store._db.execute("SELECT * FROM deliveries WHERE kind='spug'")}
        for previous in ('pending','claimed'):
            self.assertEqual(old[previous]['state'], 'cancelled')
            self.assertIn('停用', old[previous]['result'])
        for previous in ('sending','sending_revoked'):
            self.assertEqual(old[previous]['state'], 'unknown')
            self.assertIn('不再重发', old[previous]['result'])
        for previous in ('sent','failed','unknown'):
            self.assertEqual((old[previous]['result'], old[previous]['text'], old[previous]['title']), ('历史回执','浮亏告警',None))
        self.store.mark_waiting()
        for _ in range(2):
            job = self.store.claim()
            self.assertEqual(job['kind'], 'smtp')
            self.store.finish(job['id'])
        self.assertIsNone(self.store.claim())
        with self.assertRaisesRegex(ValueError, '停用'):
            self.store.queue_test(target_id=self.legacy)

    def test_failed_upgrade_restores_old_columns_routes_and_jobs(self):
        self.downgrade(fail=True)
        with self.assertRaises(sqlite3.IntegrityError):
            Store(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (8,))
            self.assertNotIn('title', {row[1] for row in db.execute('PRAGMA table_info(deliveries)')})
            self.assertEqual(db.execute('SELECT target_id FROM routes').fetchone(), (self.legacy,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deliveries WHERE state<>reason").fetchone(), (0,))
            db.execute('DROP TRIGGER fail_v9')
        self.store = Store(self.path)
        self.assertIsNone(self.store.claim())

    def test_imported_legacy_has_no_output_and_conversion_requires_fresh_id_and_reauthorization(self):
        self.store.import_notification_settings([{'kind':'spug','id':'imported','name':'旧备用模版'}], self.store.defaults())
        for key in (self.legacy, 'imported'):
            with self.assertRaisesRegex(ValueError, '停用'):
                self.store.update_account(self.account, target_ids=[self.mail, key])
            with self.assertRaisesRegex(ValueError, '停用'):
                self.store.queue_test(target_id=key)
        original = self.store.target_details(self.legacy)
        for options in ({'new_kind':'spug_xsend'}, {'new_kind':'smtp','replacement_id':'unused'},
                        {'new_kind':'spug_xsend','replacement_id':self.mail}, {'new_kind':'spug_xsend','new_credential_id':'unused'}):
            with self.assertRaises(ValueError):
                self.store.commit_target_edit(original, original['name'], **options)
        self.assertEqual(self.store.target_details(self.legacy), original)
        self.assertFalse(self.store.target_key_used('unused'))
        converted = self.store.commit_target_edit(original, original['name'], new_kind='spug_xsend', replacement_id='converted')
        current = self.store.target_details(converted)
        self.assertEqual((current['id'], current['credential_id'], current['kind']), ('converted','converted','spug_xsend'))
        self.assertEqual(self.store.accounts()[0]['target_ids'], [])
        self.assertEqual(self.store.history(), [])
        self.assertIsNone(self.store.claim())
        self.store.update_account(self.account, target_ids=[converted])
        self.assertEqual(self.store.test_spug_targets(account_id=self.account), {converted})

    def test_failed_legacy_conversion_rolls_back_every_change(self):
        snapshot = self.store.targets(), self.store.history(), self.store.accounts()
        self.store._db.execute("CREATE TRIGGER fail_conversion BEFORE INSERT ON targets BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.commit_target_edit(self.store.target_details(self.legacy), '另建', new_kind='spug_xsend', replacement_id='unused')
        self.assertFalse(self.store.target_key_used('unused'))
        self.assertEqual((self.store.targets(), self.store.history(), self.store.accounts()), snapshot)

    def test_partial_receipts_keep_safe_request_ids_for_failed_and_unknown_groups_no_retry(self):
        key = self.new()
        for receipt, expected in ((XSendReceipt((XSendGroup('text','accepted',request_id='accepted_012'),
                XSendGroup('voice','failed','rate','rejected_150'))), 'partial'),
                (XSendReceipt((XSendGroup('text','unknown','reply','unconfirmed_012'),
                XSendGroup('voice','skipped','revoked'))), 'unknown')):
            self.now += 1800
            job = self.round(key)
            self.store.finish(job['id'], receipt)
            self.store.finish(job['id'], None)
            state, attempts, result = self.store._db.execute('SELECT state,attempts,result FROM deliveries WHERE id=?', (job['id'],)).fetchone()
            self.assertEqual((state, attempts), (expected, 1))
            for group in receipt.groups:
                if group.request_id:
                    self.assertIn(group.request_id, result)
            for part in ('文字组', '语音组', '未自动重试'):
                self.assertIn(part, result)
            self.assertIsNone(self.store.claim(self.now + 86400))
        self.assertNotIn(self.token, '\n'.join(self.store._db.iterdump()))

    def test_illformed_or_duplicate_group_receipts_never_become_success_and_never_echo_raw_details(self):
        key = self.new()
        for receipt in (None, 'private-sentinel', XSendReceipt(()),
                        XSendReceipt((XSendGroup('text','accepted', request_id='https://private-sentinel/?token=1'),)),
                        XSendReceipt((XSendGroup('voice','unknown','private-sentinel','\nprivate-sentinel'),)),
                        XSendReceipt((XSendGroup('text','accepted',request_id='safe'), XSendGroup('text','accepted',request_id='again')))):
            self.now += 1800
            job = self.round(key)
            self.store.finish(job['id'], receipt)
            state, result = self.store._db.execute('SELECT state,result FROM deliveries WHERE id=?', (job['id'],)).fetchone()
            self.assertEqual(state, 'unknown')
            self.assertNotIn('private-sentinel', result)
            self.assertNotIn('已受理', result)
            self.assertIsNone(self.store.claim())

    def test_gate_between_groups_rechecks_grant_and_current_pointer_without_reserving_a_second_round(self):
        key = self.new()
        self.store.update_account(self.account, target_ids=[key])
        self.store.queue_test(account_id=self.account)
        job = self.store.claim()
        self.assertFalse(self.store.xsend_still_authorized(job['id'], key))
        self.assertTrue(self.store.authorized(job['id'], key, destination_key=self.digest))
        limits = [tuple(row) for row in self.store._db.execute('SELECT * FROM delivery_cooldowns ORDER BY route_key')]
        self.assertTrue(self.store.xsend_still_authorized(job['id'], key))
        self.assertFalse(self.store.xsend_still_authorized(job['id'], 'bad-pointer'))
        with closing(Store(self.path)) as other:
            other.update_account(self.account, target_ids=[])
            other.update_account(self.account, target_ids=[key])
        self.assertFalse(self.store.xsend_still_authorized(job['id'], key))
        self.store.finish(job['id'], XSendReceipt((XSendGroup('text','accepted',request_id='TEXT-a'), XSendGroup('voice','skipped','revoked'))))
        self.assertIn('语音组：未发送', self.store.history()[0]['result'])
        self.assertEqual(limits, [tuple(row) for row in self.store._db.execute('SELECT * FROM delivery_cooldowns ORDER BY route_key')])
        self.assertIsNone(self.store.claim(self.now + 1800))


if __name__ == '__main__':
    unittest.main()
