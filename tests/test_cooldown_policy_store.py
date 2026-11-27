import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from monitor.cooldown import CooldownPolicy
from monitor.store import Store


class PolicyStoreTests(unittest.TestCase):
    def setUp(self):
        self.now = self.start = 1_700_000_000.0
        self.enterContext(patch('time.time', new=lambda: self.now))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'isolated.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store is not None and self.store.close())
        self.first = self.add('701000001')
        self.second = self.add('701000002')
        self.mail = self.store.add_target('本人邮件', 'smtp', 'mail')

    def add(self, login):
        return self.store.add_account('测试' + login, rf'C:\synthetic-{login}\terminal64.exe', login, 'LocalOnly', 50), login

    def loss(self, account, target):
        account_id, login = account
        self.store.sample(account_id, login, 'LocalOnly', 'USD', 0)
        self.store.update_account(account_id, target_ids=[target])
        self.store.sample(account_id, login, 'LocalOnly', 'USD', -52)

    def send(self, *, key=None, failure=None):
        job = self.store.claim()
        self.assertIsNotNone(job)
        self.assertTrue(self.store.authorized(job['id'], destination_key=key))
        self.store.finish(job['id'], failure)
        return job['id']

    def state(self, job_id):
        row = self.store._db.execute('SELECT state,due,retry_anchor,result FROM deliveries WHERE id=?', (job_id,)).fetchone()
        return dict(row)

    def test_policy_validation_is_exact_immutable_and_json_roundtrips(self):
        default = self.store.cooldown_policy()
        self.assertEqual(default, CooldownPolicy())
        self.assertEqual(default.as_dict(), {'scope': 'shared', 'normal_minutes': 5, 'spug_minutes': 30})
        for scope in ('shared', 'account'):
            for minimum, maximum in ((1, 1440), (1440, 1)):
                policy = CooldownPolicy(scope, minimum, maximum)
                self.assertEqual(CooldownPolicy.from_dict(policy.as_dict()), policy)
        with self.assertRaises(FrozenInstanceError):
            default.normal_minutes = 2
        for field in ('normal_minutes', 'spug_minutes'):
            for invalid in (0, 1441, 1.0, -6, '10', None, True, False):
                with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                    CooldownPolicy.from_dict({**default.as_dict(), field: invalid})
        for values in ([], None, {'scope': 'shared'}, {**default.as_dict(), 'extra': 1}, {**default.as_dict(), 'scope': 'other'}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                CooldownPolicy.from_dict(values)
        with self.assertRaises(ValueError):
            self.store.set_cooldown_policy(default.as_dict())

    def test_account_switch_and_shared_use_latest_attempt_across_status_and_alias(self):
        alias = self.store.add_target('同一收件人', 'smtp', 'alias')
        token = hashlib.sha256(b'synthetic-mail').hexdigest()
        self.loss(self.first, self.mail)
        self.send(key=token)
        self.store.set_cooldown_policy(CooldownPolicy('account', 2, 9))
        self.now += 10
        self.loss(self.second, alias)
        self.send(key=token)
        self.store.failure(self.second[0], 'offline', '测试中断')
        self.assertIsNone(self.store.claim())
        self.store.set_cooldown_policy(CooldownPolicy('shared', 2, 9))
        self.now = self.start + 120
        self.loss(self.first, self.mail)
        self.assertIsNone(self.store.claim())
        self.assertIn('2 分钟', self.store.history()[0]['result'])
        self.now += 10
        self.loss(self.first, self.mail)
        self.send(key=token)
        with closing(Store(self.path)) as restarted:
            self.assertEqual(restarted.cooldown_policy(), CooldownPolicy('shared', 2, 9))

    def test_shortening_retry_and_lengthening_claim_invalidate_an_older_dispatcher(self):
        self.store.set_cooldown_policy(CooldownPolicy('account', 10, 27))
        self.loss(self.first, self.mail)
        job_id = self.send(failure='合成明确拒绝')
        self.assertEqual(self.state(job_id)['due'], self.start + 600)
        self.now += 85
        with closing(Store(self.path)) as settings:
            settings.set_cooldown_policy(CooldownPolicy('account', 1, 27))
            self.assertEqual(self.store.claim()['id'], job_id)
            settings.set_cooldown_policy(CooldownPolicy('shared', 7, 27))
            self.assertFalse(self.store.authorized(job_id))
        self.assertEqual(self.state(job_id)['due'], self.start + 420)
        self.assertIn('合成明确拒绝', self.state(job_id)['result'])
        self.now = self.start + 419.999
        self.assertIsNone(self.store.claim())
        self.now = self.start + 420
        self.assertEqual(self.send(), job_id)

    def test_precheck_failure_defers_only_own_job_with_no_synthetic_shared_attempt(self):
        self.store.set_cooldown_policy(CooldownPolicy('shared', 9, 20))
        self.loss(self.first, self.mail)
        failed = self.store.claim()['id']
        self.store.finish(failed, '无法读取临时凭据')
        self.assertEqual(self.store._db.execute('SELECT COUNT(*) FROM delivery_cooldowns').fetchone()[0], 0)
        self.store.set_cooldown_policy(CooldownPolicy('shared', 2, 20))
        self.assertEqual(self.state(failed)['due'], self.start + 120)
        self.now += 1
        self.loss(self.second, self.mail)
        self.send()
        self.now = self.start + 120
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.state(failed)['state'], 'suppressed')

    def test_waiting_jobs_use_new_policy_no_replay_of_already_suppressed_events(self):
        self.loss(self.first, self.mail)
        self.send()
        self.now += 301
        self.loss(self.second, self.mail)
        claimed = self.store.claim()['id']
        self.store.set_cooldown_policy(CooldownPolicy('shared', 11, 30))
        self.assertFalse(self.store.authorized(claimed))
        self.assertIn('11 分钟', self.state(claimed)['result'])
        self.store.set_cooldown_policy(CooldownPolicy('account', 1, 1))
        self.now += 5000
        self.assertIsNone(self.store.claim())
        self.store.sample(self.second[0], self.second[1], 'LocalOnly', 'USD', -54)
        self.assertIsNone(self.store.claim())
        self.loss(self.second, self.mail)
        self.send()

    def test_neither_scope_grants_another_accounts_recipient_or_resends_after_revocation(self):
        for scope in ('shared', 'account'):
            with self.subTest(scope=scope):
                target = self.store.add_target('甲专用' + scope, 'qq', 'only-' + scope)
                self.store.set_cooldown_policy(CooldownPolicy(scope, 7, 20))
                self.loss(self.first, target)
                job = self.store.claim()
                self.assertTrue(self.store.preflight_qq(job['id'], target))
                self.store.update_account(self.first[0], target_ids=[])
                self.store.update_account(self.second[0], target_ids=[target])
                self.assertFalse(self.store.authorized(job['id'], target))
                self.assertEqual(self.state(job['id'])['state'], 'cancelled')
                self.assertIsNone(self.store.claim())
                self.assertEqual(self.store._db.execute('SELECT COUNT(*) FROM delivery_cooldowns').fetchone()[0], 0)

    def test_import_rolls_back_registry_defaults_policy_and_retry_reschedule_together(self):
        self.loss(self.first, self.mail)
        job_id = self.send(failure='临时拒绝')
        before = self.state(job_id)
        self.store._db.execute("""CREATE TRIGGER prevent_retry_write BEFORE UPDATE OF due ON deliveries
            WHEN OLD.retry_anchor IS NOT NULL BEGIN SELECT RAISE(ABORT,'offline failure'); END""")
        targets = [{'id': 'new', 'name': '邮件乙', 'kind': 'smtp'}]
        defaults = {'threshold': '61.00', 'margin_threshold': None}
        policy = CooldownPolicy('account', 19, 36)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.import_notification_settings(targets, defaults, cooldown_policy=policy)
        self.assertFalse(self.store.target_key_used('new'))
        self.assertEqual(self.store.cooldown_policy(), CooldownPolicy())
        self.assertEqual(self.store.defaults()['threshold'], '50.00')
        self.assertEqual(self.state(job_id), before)
        self.store._db.execute('DROP TRIGGER prevent_retry_write')
        self.store.import_notification_settings(targets, defaults, cooldown_policy=policy)
        self.assertEqual(self.store.cooldown_policy(), policy)
        self.assertEqual(self.state(job_id)['due'], self.start + 19 * 60)
        self.store.import_notification_settings([], defaults)
        self.assertEqual(self.store.cooldown_policy(), policy)

    def test_v11_upgrade_reconstructs_per_account_facts_but_does_not_invent_unknown_spug_owner(self):
        voice = self.store.add_target('旧自动直发', 'spug_xsend', 'voice')
        unknown = self.store.add_target('收件身份仍有效但原记录被裁剪', 'spug_xsend', 'unknown')
        self.loss(self.first, voice)
        known = self.send()
        self.store.queue_test(target_id=voice)
        self.store.close()
        self.store = None
        with closing(sqlite3.connect(self.path)) as old:
            old.executescript('''DROP TABLE delivery_cooldowns; ALTER TABLE deliveries DROP COLUMN retry_anchor;
                CREATE TABLE delivery_cooldowns(route_key TEXT,family TEXT,account_key TEXT,category TEXT,until REAL,
                owner INTEGER,PRIMARY KEY(route_key,family,account_key,category)) WITHOUT ROWID; PRAGMA user_version=11;''')
            old.executemany('INSERT INTO delivery_cooldowns VALUES(?,?,?,?,?,?)', [
                ('id:voice','xsend','','all',self.start+1800,known), ('id:unknown','xsend','','all',self.start+1800,800001),
                ('id:mail','text',self.first[0],'loss',self.start+299,800002),
                ('id:mail','text',self.first[0],'margin',self.start+300,800003)])
            old.commit()
        self.store = Store(self.path)
        self.assertEqual(self.store.cooldown_policy(), CooldownPolicy())
        self.assertTrue(self.store.claim()['manual_test'])
        self.store.set_cooldown_policy(CooldownPolicy('account', 1, 1))
        physical = [tuple(row) for row in self.store._db.execute('SELECT route_key,account_key,attempt_at,owner FROM delivery_cooldowns ORDER BY route_key')]
        self.assertEqual(physical, [('id:mail',self.first[0],self.start,800003), ('id:unknown','',self.start,800001),
                                    ('id:voice',self.first[0],self.start,known)])
        self.loss(self.second, voice)
        self.send()
        for account in (self.first, self.second):
            self.loss(account, unknown)
            self.assertIsNone(self.store.claim())
        self.now += 60
        self.loss(self.second, unknown)
        self.send()

    def test_corrupt_persisted_policy_fails_closed_without_echoing_embedded_content(self):
        self.loss(self.first, self.mail)
        task = self.store.claim()
        self.store._db.execute("INSERT INTO meta VALUES('cooldown_policy',?)", ('{"scope":"synthetic-private-value"}',))
        for action in (self.store.cooldown_policy, lambda: self.store.authorized(task['id']), lambda: Store(self.path)):
            with self.assertRaisesRegex(ValueError, '策略记录损坏') as error:
                action()
            self.assertNotIn('synthetic-private', str(error.exception))
        self.assertEqual(self.state(task['id'])['state'], 'claimed')
