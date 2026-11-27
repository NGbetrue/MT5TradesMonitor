import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from monitor.store import Store


INSERT_LOCAL = '''INSERT INTO deliveries(event_time,account,category,reason,channel,text,state,result,due)
    VALUES(?,'合成账户','local',?,'本机记录',?,'local','仅本机记录',?)'''
V6 = '''ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys;
    DROP TRIGGER keep_delivery_history; DROP TRIGGER drop_finished_outbox;
    DROP TABLE delivery_history; PRAGMA user_version=6;'''


class HistoryRetentionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.account = self.store.add_account('示例', r'C:\simulated\terminal64.exe', '88776655', 'Synthetic', '50')
        self.store.add_target('本人邮箱', 'smtp', 'mail')
        self.store.update_account(self.account, target_ids=['mail'])

    def local(self, timestamp, sequence):
        self.store._db.execute(INSERT_LOCAL, (timestamp, str(sequence), '样本 ' + str(sequence), timestamp))

    def fill(self, count=201, timestamp=1000):
        with self.store._write():
            for sequence in range(count):
                self.local(timestamp, sequence)

    def measure(self):
        return (self.store._db.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0],
                self.store._db.execute('SELECT COUNT(*) FROM delivery_history').fetchone()[0])

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def sample(self, raw, observed):
        return self.store.sample(self.account, '88776655', 'Synthetic', 'USD', raw, observed)

    def test_new_and_backdated_records_select_latest_200_by_numeric_time_then_id(self):
        times = [(sequence * 37) % 19 for sequence in range(2800)]
        with self.store._write():
            for sequence, timestamp in enumerate(times):
                self.local(timestamp, sequence)
        expected = [str(sequence) for sequence in sorted(range(len(times)), key=lambda index: (times[index], index), reverse=True)[:200]]
        self.assertEqual(self.measure(), (200, 200))
        self.assertEqual([row['reason'] for row in self.store.history(20000)], expected)
        self.assertEqual([row['message'] for row in self.store.history(3)], ['样本 ' + value for value in expected[:3]])
        for limit in (0, -1):
            self.assertEqual(self.store.history(limit), [])
        self.local(0, '迟到记录')
        self.assertEqual([row['reason'] for row in self.store.history(500)], expected)
        self.assertEqual(self.measure(), (200, 200))
        self.restart()
        self.assertEqual([row['reason'] for row in self.store.history()], expected)

    def test_overflow_pending_claimed_sending_and_revoked_cleanup_only_after_final_outcome(self):
        for key in ('a', 'b', 'c', 'd'):
            self.store.add_target(key, 'smtp', key)
            with patch('monitor.store.time.time', return_value=10):
                self.store.queue_test(target_id=key)
        already_sending, revoked, claimed = (self.store.claim(10) for _ in range(3))
        self.assertTrue(self.store.authorized(already_sending['id'], now=10))
        self.assertTrue(self.store.authorized(revoked['id'], now=10))
        self.store.remove_target(revoked['target_id'])
        self.fill()
        self.assertEqual(self.measure(), (204, 200))
        visible = self.store.history()
        self.store.finish(already_sending['id'], now=11)
        self.store.finish(revoked['id'], '确定失败', now=11)
        self.assertTrue(self.store.authorized(claimed['id'], now=11))
        self.store.finish(claimed['id'], '认证失败', now=11)
        self.assertEqual(self.measure(), (202, 200))
        last_pending = self.store.claim(11)
        self.assertEqual(last_pending['target_id'], 'd')
        self.store.remove_target('d')
        self.assertFalse(self.store.authorized(last_pending['id']))
        self.assertIsNone(self.store.claim(310))
        self.assertEqual(self.measure(), (201, 200))
        retry = self.store.claim(311)
        self.assertEqual(retry['id'], claimed['id'])
        self.assertTrue(self.store.authorized(retry['id'], now=311))
        self.store.finish(retry['id'], now=311)
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.measure(), (200, 200))
        self.assertEqual(self.store.history(), visible)

    def test_restart_recovers_hidden_claimed_but_never_replays_hidden_sending_or_risk_latch(self):
        self.store.add_target('另一邮箱', 'smtp', 'other')
        self.store.update_account(self.account, target_ids=['mail', 'other'])
        self.sample(-55, 100)
        self.assertTrue(self.store.accounts()[0]['breached'])
        first, second = self.store.claim(100), self.store.claim(100)
        self.assertIsNotNone(first)
        self.assertTrue(self.store.authorized(second['id'], now=100))
        self.fill()
        self.assertEqual(self.measure(), (202, 200))
        latest = self.store.history()
        self.restart()
        self.assertEqual(self.measure(), (201, 200))
        self.sample(-60, 1100)
        self.assertEqual(self.store.history(), latest)
        reclaimed = self.store.claim(1100)
        self.assertEqual(reclaimed['id'], first['id'])
        self.store.finish(reclaimed['id'], now=1100)
        self.restart()
        self.sample(-52, 1110)
        self.assertIsNone(self.store.claim())
        self.assertEqual((self.measure(), self.store.history()), ((200, 200), latest))
        self.sample(0, 1120)
        self.sample(-50, 1130)
        self.assertEqual({self.store.claim(1130)['target_id'] for _ in range(2)}, {'mail', 'other'})

    def test_large_legacy_migration_keeps_exact_history_and_authorized_hidden_work(self):
        self.store.add_target('另一收件箱', 'smtp', 'other')
        self.store.update_account(self.account, target_ids=['mail', 'other'])
        self.store.close()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.executescript(V6)
            legacy.executemany(INSERT_LOCAL, ((sequence % 100, str(sequence), '历史样本', sequence % 100) for sequence in range(6500)))
            legacy.executemany('''INSERT INTO deliveries(event_time,account_id,account,category,reason,actual,threshold,
                target_id,kind,channel,text,state,result,due) VALUES(-1,?,'示例','loss',?,'55','50',?,'smtp','独立邮箱',
                '合成数据',?,'旧结果',0)''', [(self.account, state, 'other' if state == 'pending' else 'mail', state)
                                            for state in ('pending','claimed','sending','sending_revoked')])
            expected = legacy.execute('SELECT reason FROM deliveries ORDER BY event_time DESC,id DESC LIMIT 200').fetchall()
            legacy.commit()
        self.store = Store(self.path)
        self.assertEqual(self.measure(), (204, 200))
        self.assertEqual([row['reason'] for row in self.store.history(5000)], [reason for reason, in expected])
        self.restart()
        self.assertEqual(self.measure(), (202, 200))
        recovered = self.store.claim(123)
        self.assertEqual(recovered['target_id'], 'other')
        self.assertTrue(self.store.authorized(recovered['id'], now=123))
        self.store.finish(recovered['id'], now=123)
        self.assertIsNone(self.store.claim(123))
        self.assertEqual(self.measure(), (200, 200))
        self.assertIsNone(self.store.claim())

    def test_legacy_backup_migration_never_promotes_to_direct_or_retries_preupgrade_sends(self):
        for name, kind in (('group', 'qq'), ('old-fallback', 'smtp')):
            self.store.add_target(name, kind, name)
        self.store.update_account(self.account, target_ids=['group', 'mail'])
        self.sample(-75, 20)
        self.store.close()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.executescript(V6)
            legacy.execute("UPDATE accounts SET fallback_id='old-fallback',fallback_rev=5")
            legacy.execute("UPDATE deliveries SET fallback_id='old-fallback',fallback_rev=5 WHERE kind='qq'")
            for state in ('pending', 'claimed', 'sending', 'sending_revoked', 'sent', 'failed'):
                legacy.execute('''INSERT INTO deliveries(event_time,account_id,account,category,reason,target_id,kind,channel,text,
                    state,result,due,is_fallback,event_id) VALUES(10,?,'示例','loss',?,'old-fallback','smtp','备用','测试',?,
                    '原始结果',10,1,?)''', (self.account, state, state, 'old-' + state))
            legacy.commit()
        self.store = Store(self.path)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 11)
        old = self.store._db.execute('SELECT fallback_id,fallback_rev,loss_routed FROM accounts').fetchone()
        self.assertEqual(tuple(old), (None, 6, 1))
        self.assertEqual(self.store.accounts()[0]['target_ids'], ['group', 'mail'])
        jobs = dict(self.store._db.execute('SELECT reason,state FROM deliveries WHERE is_fallback=1'))
        self.assertEqual(jobs, dict(pending='cancelled', claimed='cancelled', sending='unknown', sending_revoked='unknown',
                                    sent='sent', failed='failed'))
        self.assertEqual(self.store._db.execute('SELECT COUNT(*) FROM deliveries WHERE fallback_id IS NOT NULL').fetchone()[0], 0)
        for state in ('sent', 'failed'):
            self.assertEqual(self.store._db.execute('SELECT result FROM deliveries WHERE reason=?', (state,)).fetchone()[0], '原始结果')
        self.restart()
        actual = set()
        while job := self.store.claim(100):
            actual.add(job['target_id'])
            self.assertTrue(self.store.authorized(job['id']))
            self.store.finish(job['id'], '限频' if job['kind'] == 'qq' else None, now=100)
        self.assertEqual(actual, {'group', 'mail'})
        self.assertIsNone(self.store.claim())

    def test_backlog_larger_than_200_and_no_scanning_full_outbox_for_history_or_eviction(self):
        with self.store._write():
            self.store._db.executemany('''INSERT INTO deliveries(event_time,account_id,account,category,reason,target_id,
                kind,channel,text,state,result,due) VALUES(0,?,'示例','loss',?,'mail','smtp','本人邮箱','合成数据',
                'pending','等待发送',0)''', ((self.account, str(index)) for index in range(3000)))
        self.fill()
        self.assertEqual(self.measure(), (3200, 200))
        calls = []
        self.store._db.set_progress_handler(lambda: calls.append(1) or 0, 100)
        try:
            self.local(1000, 'latest')
            write_calls = len(calls)
            calls.clear()
            self.assertEqual(len(self.store.history(20000)), 200)
        finally:
            self.store._db.set_progress_handler(None, 0)
        self.assertLess(write_calls, 20)
        self.assertLess(len(calls), 100)
        self.store.update_account(self.account, enabled=False)
        self.assertEqual(self.measure(), (200, 200))
        self.assertIsNone(self.store.claim())

    def test_failed_migration_rolls_back_pruning_authorization_and_schema_together(self):
        self.store.add_target('旧备用', 'smtp', 'backup')
        self.store.close()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.executescript(V6)
            legacy.execute("UPDATE accounts SET fallback_id='backup',fallback_rev=13")
            legacy.executemany(INSERT_LOCAL, ((number, str(number), '测试', number) for number in range(300)))
            legacy.execute("CREATE TRIGGER fail_prune BEFORE DELETE ON deliveries BEGIN SELECT RAISE(ABORT,'synthetic'); END")
            legacy.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            Store(self.path)
        with closing(sqlite3.connect(self.path)) as legacy:
            self.assertEqual(legacy.execute('PRAGMA user_version').fetchone(), (6,))
            self.assertEqual(legacy.execute('SELECT COUNT(*) FROM deliveries').fetchone(), (300,))
            self.assertIsNone(legacy.execute("SELECT name FROM sqlite_master WHERE name='delivery_history'").fetchone())
            self.assertEqual(legacy.execute('SELECT fallback_id,fallback_rev FROM accounts').fetchone(), ('backup', 13))
            legacy.execute('DROP TRIGGER fail_prune')
        self.store = Store(self.path)
        self.assertEqual(self.measure(), (200, 200))


if __name__ == '__main__':
    unittest.main()
