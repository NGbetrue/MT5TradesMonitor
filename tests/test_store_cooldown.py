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
    return hashlib.sha256(value.encode()).hexdigest()


class StoreCooldownTests(unittest.TestCase):
    def setUp(self):
        self.start = self.now = 1_700_000_000.0
        self.enterContext(patch('monitor.store.time.time', new=lambda: self.now))
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.primary = self.add_account('10000001')
        self.credential = 'synthetic-private-authorized-endpoint'
        self.key = digest(self.credential)

    def at(self, seconds):
        self.now = self.start + seconds

    def target(self, key, kind='smtp'):
        self.store.add_target('授权 ' + key, kind, key)
        return key

    def add_account(self, login):
        return self.store.add_account('合成 ' + login, rf'C:\synthetic-{login}\terminal64.exe', login, 'Synthetic', '50')

    def claim(self):
        job = self.store.claim(self.now)
        self.assertIsNotNone(job)
        return job

    def authorize(self, job, key=None):
        return self.store.authorized(job['id'], job['credential_id'], now=self.now, destination_key=key)

    def windows(self):
        return [tuple(row) for row in self.store._db.execute('SELECT * FROM delivery_cooldowns ORDER BY route_key,family,account_key')]

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def loss_for(self, *targets):
        self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', 0, self.now)
        self.store.update_account(self.primary, target_ids=targets)
        self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', -55, self.now)

    def test_backdated_job_does_not_get_replayed_when_first_external_attempt_was_delayed(self):
        self.target('mail')
        self.target('twin')
        self.loss_for('mail')
        first = self.claim()
        self.at(100)
        self.assertTrue(self.authorize(first, self.key))
        self.store.finish(first['id'])
        self.at(220)
        self.loss_for('mail')
        self.assertIn('仅记录，不补发', self.store.history()[0]['result'])
        self.loss_for('twin')
        limits = self.windows()
        self.at(450)
        self.assertFalse(self.authorize(self.claim(), self.key))
        self.assertEqual(self.windows(), limits)
        self.assertIsNone(self.store.claim(self.now))
        self.loss_for('twin')
        self.assertTrue(self.authorize(self.claim(), self.key))
        self.assertNotIn(self.credential, '\n'.join(self.store._db.iterdump()))

    def test_suppressed_recovery_recross_counts_as_one_episode_no_automatic_expiry_send(self):
        self.store.update_account(self.primary, target_ids=[self.target('cash')])
        def sample(profit):
            self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', profit, self.now)
        sample(-50)
        first = self.claim()
        self.assertTrue(self.authorize(first))
        self.store.finish(first['id'])
        self.at(299.999)
        sample(0)
        sample(-51)
        self.assertIn('冷却', self.store.history()[0]['result'])
        self.restart()
        self.at(300)
        sample(-55)
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.store.accounts()[0]['breached'])
        sample(1)
        sample(-50)
        self.assertTrue(self.authorize(self.claim()))

    def test_only_original_retry_is_allowed_at_300_second_boundary_up_to_three_attempts(self):
        self.target('web', 'webhook')
        self.loss_for('web')
        job = self.claim()
        self.at(130)
        self.assertTrue(self.authorize(job, self.key))
        self.at(159)
        self.store.finish(job['id'], '连接失败')
        for boundary in (430, 730):
            self.restart()
            self.at(boundary - 0.001)
            self.loss_for('web')
            self.assertIsNone(self.store.claim())
            self.at(boundary)
            retry = self.claim()
            self.assertEqual(job['id'], retry['id'])
            self.assertTrue(self.authorize(retry, self.key))
            self.store.finish(retry['id'], '连接失败')
        self.at(1030)
        self.assertIsNone(self.store.claim())
        state, attempts = self.store._db.execute('SELECT state,attempts FROM deliveries WHERE id=?', (job['id'],)).fetchone()
        self.assertEqual((state, attempts), ('failed', 3))
        self.loss_for('web')
        self.assertTrue(self.authorize(self.claim(), self.key))

    def test_automatic_voice_shared_across_accounts_categories_and_recreated_targets_after_pruning(self):
        first_target = self.target('voice', 'spug_xsend')
        self.store.update_account(self.primary, target_ids=[first_target], margin_threshold='150')
        self.loss_for(first_target)
        first = self.claim()
        self.assertTrue(self.authorize(first, self.key))
        self.store.finish(first['id'], '投递结果未知：超时')
        self.at(5)
        self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', -55, self.now, margin=1, margin_level=120)
        self.store.failure(self.primary, 'offline', '断线', self.now)
        for _ in range(220):
            self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', 0, self.now)
            self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', -55, self.now)
        self.assertEqual(len(self.store.history(1000)), 200)
        self.assertTrue(all('冷却' in row['result'] for row in self.store.history()))
        self.assertIsNone(self.store._db.execute('SELECT id FROM deliveries WHERE id=?', (first['id'],)).fetchone())
        previous = self.windows()
        self.restart()
        self.store.remove_target('voice')
        self.target('voice-new', 'spug_xsend')
        other = self.add_account('10000002')
        self.store.update_account(other, target_ids=['voice-new'])
        self.at(1799.999)
        self.store.sample(other, '10000002', 'Synthetic', 'USD', -55, self.now)
        self.assertFalse(self.authorize(self.claim(), self.key))
        self.assertEqual(self.windows(), previous)
        self.at(1800)
        self.assertIsNone(self.store.claim())
        self.store.sample(other, '10000002', 'Synthetic', 'USD', 0, self.now)
        self.store.sample(other, '10000002', 'Synthetic', 'USD', -55, self.now)
        self.assertTrue(self.authorize(self.claim(), self.key))

    def test_text_manual_never_reserves_and_shared_automatic_accounts_and_reasons_use_one_window(self):
        self.target('qq', 'qq')
        self.store.update_account(self.primary, target_ids=['qq'], margin_threshold='200')
        self.store.queue_test(account_id=self.primary)
        self.assertTrue(self.authorize(self.claim(), self.key))
        self.store.queue_qq_test(self.primary)
        self.assertTrue(self.authorize(self.claim(), self.key))
        self.store.queue_test(target_id='qq')
        self.assertTrue(self.authorize(self.claim(), self.key))
        self.assertEqual(self.windows(), [])
        self.store.sample(self.primary, '10000001', 'Synthetic', 'USD', -52, self.now, margin=2, margin_level=100)
        self.store.failure(self.primary, 'offline', '未连接', now=self.now)
        beta = self.add_account('10000003')
        self.store.update_account(beta, target_ids=['qq'])
        self.store.queue_test(account_id=beta)
        self.store.sample(beta, '10000003', 'Synthetic', 'USD', -55, self.now)
        for _ in range(2):
            self.assertTrue(self.authorize(self.claim(), self.key))
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(self.windows()), 2)
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM deliveries WHERE state='suppressed'").fetchone()[0], 3)

    def test_atomic_racing_aliases_and_failed_sending_transition_leaves_no_reservation(self):
        self.loss_for(self.target('one'), self.target('two'))
        jobs = [self.claim(), self.claim()]
        self.store._db.execute("""CREATE TRIGGER fail_send BEFORE UPDATE OF state ON deliveries WHEN NEW.state='sending'
            BEGIN SELECT RAISE(ABORT,'synthetic fault'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.authorize(jobs[0], self.key)
        self.assertFalse(self.windows())
        self.assertIsNone(self.store._db.execute('SELECT * FROM delivery_destination_keys').fetchone())
        self.store._db.execute('DROP TRIGGER fail_send')
        barrier = threading.Barrier(2)
        def race(job):
            with closing(Store(self.path)) as store:
                barrier.wait(timeout=5)
                return store.authorized(job['id'], job['credential_id'], now=self.now, destination_key=self.key)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(race, jobs), [True, False])
        states = dict(self.store._db.execute('SELECT state,attempts FROM deliveries'))
        self.assertEqual(states, {'sending': 1, 'suppressed': 0})
        self.assertEqual(len(self.windows()), 2)

    def test_token_preflight_never_reserves_and_final_check_cannot_bypass_revocation(self):
        self.store.update_account(self.primary, target_ids=[self.target('qq', 'qq')])
        self.store.queue_qq_test(self.primary)
        job = self.claim()
        self.assertFalse(self.store.preflight_qq(job['id'], 'stale', now=self.now, destination_key=self.key))
        self.assertTrue(self.store.preflight_qq(job['id'], 'qq', now=self.now, destination_key=self.key))
        self.assertFalse(self.windows())
        self.store.finish(job['id'], '访问令牌获取失败')
        self.store.queue_qq_test(self.primary)
        job = self.claim()
        self.assertTrue(self.store.preflight_qq(job['id'], 'qq', destination_key=self.key))
        self.store.update_account(self.primary, target_ids=[])
        self.assertFalse(self.authorize(job, self.key))
        self.assertFalse(self.windows())
        for invalid in (self.credential, 'https://private.invalid', 'A' * 64, []):
            with self.subTest(value=type(invalid).__name__), self.assertRaises(ValueError) as raised:
                self.store.bind_cooldown_destination('qq', 'qq', invalid)
            self.assertNotIn(str(invalid), str(raised.exception))

    def test_migration_only_recovers_proven_keys_and_applies_same_deadline_to_aliases(self):
        for key, state, age in (('sent', 'sent', 5), ('possible', 'unknown', 10), ('in-flight', 'sending', 6000),
                                ('fresh', 'claimed', 1), ('expired', 'sent', 90000)):
            self.target(key, 'smtp' if key == 'expired' else 'qq')
            self.at(-age)
            self.loss_for(key)
            self.store._db.execute('UPDATE deliveries SET state=?,attempts=? WHERE target_id=?',
                                   (state, int(state != 'claimed'), key))
        self.target('new-alias', 'qq')
        self.target('never-used', 'qq')
        self.at(0)
        self.store.close()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.executescript('ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys; PRAGMA user_version=7;')
        self.store = Store(self.path)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 12)
        pending = self.store.unresolved_cooldown_targets(self.now)
        self.assertEqual({row['id'] for row in pending}, {'sent', 'possible', 'in-flight'})
        self.assertTrue(all(set(row) == {'id','kind','name','credential_id'} for row in pending))
        self.assertFalse(self.store.bind_cooldown_destination('sent', 'wrong-pointer', self.key))
        for row in pending:
            self.assertTrue(self.store.bind_cooldown_destination(row['id'], row['credential_id'], self.key if row['id'] == 'sent' else digest(row['id'])))
        self.assertFalse(self.store.unresolved_cooldown_targets())
        self.at(299.999)
        self.loss_for('new-alias')
        self.assertFalse(self.authorize(self.claim(), self.key))
        self.at(300)
        self.loss_for('new-alias')
        self.assertTrue(self.authorize(self.claim(), self.key))
        self.loss_for('never-used')
        self.assertTrue(self.authorize(self.claim(), digest('independent')))

    def test_v7_unknown_final_send_time_starts_only_used_qq_or_voice_scopes_at_upgrade(self):
        self.at(-86400)
        for key, kind, final in (('older-voice','spug','sent'), ('old-qq','qq','failed'), ('old-smtp','smtp','sent')):
            self.target(key, kind)
            if kind == 'spug':
                self.store._db.execute('''INSERT INTO deliveries(event_time,account,account_id,category,reason,target_id,kind,channel,text,state,
                    result,due) VALUES(?,'合成账户',?,'loss','浮亏告警',?,'spug','旧语音','浮亏告警','sent','原始结果',?)''',
                    (self.now, self.primary, key, self.now))
            else:
                self.loss_for(key)
            self.store._db.execute('UPDATE deliveries SET state=?,attempts=1 WHERE target_id=?', (final, key))
        self.target('tested-only', 'qq')
        self.store.queue_test(target_id='tested-only')
        self.store._db.execute("UPDATE deliveries SET state='sent',attempts=1 WHERE target_id='tested-only'")
        self.target('unused-voice', 'spug_xsend')
        self.at(0)
        self.store.close()
        with closing(sqlite3.connect(self.path)) as old:
            old.executescript('ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys; PRAGMA user_version=7;')
        self.store = Store(self.path)
        self.assertEqual({row['id'] for row in self.store.unresolved_cooldown_targets()}, {'old-qq'})
        with self.assertRaisesRegex(ValueError, '停用'):
            self.store.queue_test(target_id='older-voice')
        self.loss_for('old-qq')
        self.assertIsNone(self.store.claim())
        self.store.queue_test(target_id='old-qq')
        self.assertTrue(self.authorize(self.claim()))
        for key in ('old-smtp','unused-voice'):
            self.store.queue_test(target_id=key)
            self.assertTrue(self.authorize(self.claim()))

    def test_durable_target_only_reservation_can_bind_digest_without_extending_it(self):
        self.loss_for(self.target('mail'))
        job = self.claim()
        self.assertTrue(self.authorize(job))
        self.at(120)
        self.restart()
        original, = self.windows()
        self.assertEqual([row['id'] for row in self.store.unresolved_cooldown_targets()], ['mail'])
        self.assertTrue(self.store.bind_cooldown_destination('mail', 'mail', self.key))
        self.assertTrue(self.store.bind_cooldown_destination('mail', 'mail', self.key))
        self.assertEqual(len(self.windows()), 2)
        self.assertTrue(all(row[1:] == original[1:] for row in self.windows()))
        self.assertFalse(self.store.unresolved_cooldown_targets())
        self.at(300)
        self.loss_for('mail')
        self.assertTrue(self.authorize(self.claim(), self.key))


if __name__ == '__main__':
    unittest.main()
