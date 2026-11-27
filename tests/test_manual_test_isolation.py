import concurrent.futures
import hashlib
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from monitor.store import Store


def digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


class ManualTestsIsolation(unittest.TestCase):
    def setUp(self):
        self.now = 1_700_000_000.0
        self.enterContext(patch('time.time', new=lambda: self.now))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'isolated.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store is not None and self.store.close())
        self.account = self.store.add_account('合成账户', r'C:\synthetic\terminal64.exe', '12345551', 'Synthetic', 50)

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def key(self, name, kind='spug_xsend'):
        return self.store.add_target(name, kind, name)

    def claim(self):
        job = self.store.claim()
        self.assertIsNotNone(job)
        self.assertIs(job.get('manual_test'), True)
        return job['id']

    def permit(self, job, address='same-receiver-and-channels'):
        return self.store.authorized(job, destination_key=digest(address))

    def counts(self):
        return tuple(self.store._db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in
                     ('manual_test_dispatches', 'delivery_cooldowns', 'delivery_destination_keys'))

    def downgrade(self):
        self.store.close()
        self.store = None
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('''DROP TRIGGER finish_manual_batch; DROP INDEX open_manual_batch;
                DROP TABLE manual_test_dispatches; DROP TABLE delivery_cooldowns; ALTER TABLE deliveries DROP COLUMN retry_anchor;
                CREATE TABLE delivery_cooldowns(route_key TEXT NOT NULL,family TEXT NOT NULL,account_key TEXT NOT NULL,
                    category TEXT NOT NULL,until REAL NOT NULL,owner INTEGER NOT NULL,
                    PRIMARY KEY(route_key,family,account_key,category)) WITHOUT ROWID; PRAGMA user_version=10;''')

    def test_batch_may_outlive_owner_history_and_restart_without_duplicate_fee(self):
        self.store.update_account(self.account, target_ids=[self.key('alpha'), self.key('beta')])
        self.store.queue_test(account_id=self.account)
        owner = self.claim()
        self.assertTrue(self.permit(owner))
        self.store.finish(owner, '投递结果未知：合成测试')
        self.assertEqual(self.counts(), (1, 0, 0))
        for _ in range(205):
            self.store.queue_qq_test(self.account)
        self.assertIsNone(self.store._db.execute('SELECT id FROM deliveries WHERE id=?', (owner,)).fetchone())
        self.assertEqual(len(self.store.history()), 200)
        self.restart()
        self.assertFalse(self.permit(self.claim()))
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.counts(), (0, 0, 0))
        self.store.queue_test(target_id='alpha')
        self.assertTrue(self.permit(self.claim()))

    def test_parallel_same_batch_only_one_effect_but_identical_new_click_never_blocked(self):
        self.store.update_account(self.account, target_ids=[self.key('one'), self.key('two')])
        def take_batch():
            barrier = threading.Barrier(2)
            def authorize(job):
                with closing(Store(self.path)) as reader:
                    barrier.wait(timeout=5)
                    return reader.authorized(job, destination_key=digest('identical'))
            self.store.queue_test(account_id=self.account)
            jobs = [self.claim(), self.claim()]
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                allowed = tuple(executor.map(authorize, jobs))
            self.assertCountEqual(allowed, (True, False))
            return jobs[allowed.index(True)]
        first, second = take_batch(), take_batch()
        self.assertNotEqual(first, second)
        self.assertEqual(self.counts(), (2, 0, 0))
        self.store.finish(first)
        self.store.finish(second)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_identical_qq_preflight_never_starts_or_extends_another_click(self):
        self.store.update_account(self.account, target_ids=[self.key('a', 'qq'), self.key('b', 'qq')])
        self.store.queue_qq_test(self.account)
        for _ in range(2):
            first, second = self.claim(), self.claim()
            self.assertTrue(self.store.preflight_qq(first, destination_key=digest('same')))
            self.assertEqual(self.counts(), (0, 0, 0))
            self.assertTrue(self.permit(first, 'same'))
            self.assertFalse(self.store.preflight_qq(second, destination_key=digest('same')))
            self.store.finish(first, '平台拒绝')
            self.assertEqual(self.counts(), (0, 0, 0))
            if _ == 0:
                self.store.queue_test(account_id=self.account)

    def test_manual_text_backoff_is_one_job_not_a_five_minute_cooldown(self):
        self.store.update_account(self.account, target_ids=[self.key('mail', 'smtp'), self.key('mail-alias', 'smtp')])
        self.store.queue_test(account_id=self.account)
        original, alias = self.claim(), self.claim()
        self.assertTrue(self.permit(original))
        self.store.finish(original, '邮箱明确拒绝')
        self.assertFalse(self.permit(alias))
        self.store.queue_test(target_id='mail')
        independent = self.claim()
        self.assertTrue(self.permit(independent))
        self.store.finish(independent)
        self.assertEqual(self.counts(), (1, 0, 0))
        self.assertIsNone(self.store.claim())
        self.now += 300
        self.restart()
        self.assertEqual(self.claim(), original)
        self.assertTrue(self.permit(original))
        self.store.finish(original)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_manual_reservation_and_sending_are_atomic_and_revocation_precedes_dedup(self):
        self.store.update_account(self.account, target_ids=[self.key('a'), self.key('b')])
        self.store.queue_test(account_id=self.account)
        first, other = self.claim(), self.claim()
        self.store._db.execute("""CREATE TRIGGER fail_manual BEFORE UPDATE OF state ON deliveries
            WHEN NEW.state='sending' BEGIN SELECT RAISE(ABORT,'offline fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.permit(first)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.store._db.execute('DROP TRIGGER fail_manual')
        self.assertTrue(self.permit(first))
        self.store.update_account(self.account, target_ids=[])
        self.assertFalse(self.permit(other))
        self.assertFalse(self.store.xsend_still_authorized(first, 'a'))
        self.store.finish(first)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_v10_removes_only_provable_test_windows_cancels_old_batch_not_real_jobs(self):
        self.store.update_account(self.account, target_ids=[self.key('known-test'), self.key('official'), self.key('pending-mail', 'smtp')])
        self.store.sample(self.account, '12345551', 'Synthetic', 'USD', -50)
        auto = self.store._db.execute("SELECT id FROM deliveries WHERE target_id='official'").fetchone()[0]
        self.store._db.execute("UPDATE deliveries SET state='sent',attempts=1 WHERE id=?", (auto,))
        self.store.queue_test(account_id=self.account)
        manual = self.store._db.execute("SELECT id FROM deliveries WHERE category='test' AND target_id='known-test'").fetchone()[0]
        self.store._db.execute("UPDATE deliveries SET state='sent',attempts=1,result='旧测试原回执' WHERE id=?", (manual,))
        self.store._db.execute("UPDATE deliveries SET state='claimed' WHERE category='test' AND target_id='official'")
        self.store.queue_test(target_id='official')
        self.store._db.execute("UPDATE deliveries SET state='suppressed',result='旧冷却原结果' WHERE category='config_test'")
        self.downgrade()
        with closing(sqlite3.connect(self.path)) as old:
            until = self.now + 1000
            old.executemany('INSERT INTO delivery_cooldowns VALUES(?,?,?,?,?,?)',
                [('id:known-test', 'xsend', '', 'all', until, manual), ('sha256:' + digest('known'), 'xsend', '', 'all', until, manual),
                 ('id:mail', 'text', '', 'test', until, 999999), ('id:official', 'xsend', '', 'all', until, auto),
                 ('id:unknown-owner', 'xsend', '', 'all', until, 888888), ('id:official-mail', 'text', self.account, 'loss', until, auto)])
            old.commit()
        self.store = Store(self.path)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 12)
        physical = {row[0] for row in self.store._db.execute('SELECT route_key FROM delivery_cooldowns')}
        self.assertEqual(physical, {'id:official', 'id:unknown-owner', 'id:official-mail'})
        self.assertEqual(self.store.accounts()[0]['breached'], True)
        states = self.store._db.execute("SELECT state,result FROM deliveries WHERE category IN ('test','config_test') ORDER BY id").fetchall()
        self.assertCountEqual([row['state'] for row in states], ['sent', 'cancelled', 'cancelled', 'suppressed'])
        self.assertTrue(all('重新点击' in row['result'] for row in states if row['state'] == 'cancelled'))
        self.assertIn('旧冷却原结果', [row['result'] for row in states])
        self.assertIn('旧测试原回执', [row['result'] for row in states])
        self.restart()
        active = []
        while task := self.store.claim():
            self.assertNotIn('manual_test', task)
            active.append(task['target_id'])
            self.assertTrue(self.store.authorized(task['id']))
            self.store.finish(task['id'])
        self.assertCountEqual(active, ['pending-mail', 'known-test'])

    def test_failed_upgrade_rolls_back_old_window_history_and_schema(self):
        self.key('mail', 'smtp')
        self.store.queue_test(target_id='mail')
        self.downgrade()
        with closing(sqlite3.connect(self.path)) as old:
            old.executescript("""INSERT INTO delivery_cooldowns VALUES('id:mail','text','','test',12345,1);
                CREATE TRIGGER fail_v11 BEFORE UPDATE OF state ON deliveries WHEN NEW.state='cancelled'
                BEGIN SELECT RAISE(ABORT,'synthetic'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            Store(self.path)
        with closing(sqlite3.connect(self.path)) as old:
            self.assertEqual(old.execute('PRAGMA user_version').fetchone()[0], 10)
            self.assertEqual(old.execute('SELECT COUNT(*) FROM delivery_cooldowns').fetchone()[0], 1)
            self.assertEqual(old.execute('SELECT state FROM deliveries').fetchone()[0], 'pending')
            self.assertIsNone(old.execute("SELECT name FROM sqlite_schema WHERE name='manual_test_dispatches'").fetchone())
            old.execute('DROP TRIGGER fail_v11')
        self.store = Store(self.path)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertIsNone(self.store.claim())
