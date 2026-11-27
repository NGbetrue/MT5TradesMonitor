from contextlib import closing
import ntpath
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from monitor.store import Store


class LocalAccountTests(unittest.TestCase):
    first = r'C:\MT5\Primary\terminal64.exe'
    second = r'C:\MT5\Second\terminal64.exe'
    third = r'C:\MT5\Third\terminal64.exe'
    login_a = '700012345'
    login_b = '700099991'
    server = 'Broker-Current'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name) / 'live.sqlite3'
        self.store = Store(self.database)
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        self.store.close()
        self.store = Store(self.database)
        self.store.mark_waiting()

    def row(self, account_id):
        return next(row for row in self.store.accounts() if row['id'] == account_id)

    def adopt(self, login=None, *, path=None, server=None, live_paths=None):
        path = path or self.first
        return self.store.adopt_local(path, login or self.login_a, server or self.server,
                                      [path] if live_paths is None else live_paths)

    def test_first_read_uses_masked_name_with_no_inherited_routes_and_canonical_path(self):
        self.store.add_target('已有邮箱', 'smtp', 'old-target')
        account = self.adopt()
        original = self.row(account)
        self.assertNotIn(self.login_a, original['name'])
        self.assertIn('2345', original['name'])
        self.assertEqual((original['attached'], original['enabled'], original['threshold'], original['margin_threshold'],
                          original['target_ids'], original['last_ok']), (True, True, '50.00', None, [], None))
        self.assertEqual(account, self.adopt(path=self.first.upper().replace('\\', '/')))
        self.assertEqual(self.store.accounts(), [original])

    def test_names_with_same_suffix_and_short_logins_never_collide_or_show_full_login(self):
        keys = [self.adopt(self.login_a), self.adopt('900002345', path=self.second),
                self.adopt('1234', path=self.third), self.adopt('3', path=r'C:\MT5\Four\terminal64.exe')]
        names = [self.row(key)['name'] for key in keys]
        self.assertEqual(len(set(names)), len(names))
        for key, name in zip(keys, names):
            self.assertNotIn(self.row(key)['login'], name)

    def test_account_switch_preserves_old_values_routes_and_latches_without_sharing_them(self):
        first_id = self.adopt()
        group = self.store.add_target('甲授权群', 'qq', 'qa')
        self.store.add_target('未选邮箱', 'smtp', 'ma')
        self.store.rename_account(first_id, '甲的组合')
        self.store.update_account(first_id, threshold='17', margin_threshold='150', target_ids=[group])
        self.store.sample(first_id, self.login_a, self.server, 'USC', -1800, now=100, margin='1', margin_level='120')
        before = self.row(first_id)
        second_id = self.adopt(self.login_b)
        self.assertNotEqual(first_id, second_id)
        paused = self.row(first_id)
        self.assertEqual((paused['health'], paused['attached'], paused['margin_state']), ('mismatch', False, 'stale'))
        for field in ('name', 'threshold', 'margin_threshold', 'loss', 'breached', 'margin_breached', 'margin_level',
                      'last_ok', 'margin_last_ok', 'last_seen', 'target_ids'):
            self.assertEqual(paused[field], before[field], field)
        second = self.row(second_id)
        self.assertEqual((second['threshold'], second['margin_threshold'], second['target_ids'],
                          second['loss'], second['margin_level']), ('50.00', None, [], None, None))
        self.assertFalse(self.store.sample(first_id, self.login_a, self.server, 'USD', 5000, now=125, margin=0))
        self.store.failure(first_id, 'offline', '旧回调', now=126)
        self.assertEqual(self.row(first_id), paused)
        self.assertTrue(self.store.sample(second_id, self.login_b, self.server, 'USD', -5000, now=125))
        self.assertIn('未分配', next(row['result'] for row in self.store.history() if row['account'] == second['name']))
        self.assertEqual(first_id, self.adopt())
        rebound = self.row(first_id)
        self.assertEqual((rebound['attached'], rebound['health'], rebound['target_ids'], rebound['loss']),
                         (True, 'waiting', [group], before['loss']))
        self.assertFalse(self.row(second_id)['attached'])
        self.store.sample(first_id, self.login_a, self.server, 'USC', -2000, now=150, margin=1, margin_level=100)
        self.assertEqual([row['unit'] for row in self.store.history() if row['account'] == '甲的组合' and row['unit']].count('USD'), 1)
        self.assertEqual([row['unit'] for row in self.store.history() if row['account'] == '甲的组合' and row['unit']].count('%'), 1)

    def test_same_login_different_server_is_independent_and_cannot_use_old_id(self):
        old = self.adopt()
        new = self.adopt(server='Broker-Other')
        self.assertNotEqual(old, new)
        self.assertFalse(self.row(old)['attached'])
        self.assertFalse(self.store.sample(new, self.login_a, self.server, 'USD', -88, now=100))
        self.assertIsNone(self.row(new)['loss'])

    def test_duplicate_identity_keeps_still_running_owner_even_when_other_directory_switches(self):
        primary = self.adopt()
        other = self.adopt(self.login_b, path=self.second)
        both = {self.first, self.second}
        self.assertIsNone(self.adopt(path=self.second, live_paths=both))
        self.assertFalse(self.row(other)['attached'])
        self.assertEqual(self.row(primary)['path'], self.first)
        self.assertEqual(len(self.store.accounts()), 2)
        self.assertFalse(self.store.sample(other, self.login_b, self.server, 'USD', -900, now=123))
        self.assertEqual(primary, self.adopt(path=self.second, live_paths={self.second}))
        self.assertEqual(self.row(primary)['path'], self.second)

    def test_stop_blocks_identity_and_attached_path_across_restart_revokes_jobs_keeps_history(self):
        key = self.adopt()
        self.store.rename_account(key, '已授权账户')
        self.store.add_target('邮件', 'smtp', 'ma')
        self.store.update_account(key, target_ids=['ma'])
        self.store.sample(key, self.login_a, self.server, 'USD', -55, now=100)
        pending = self.store.claim(now=100)
        self.store.stop_local(key)
        self.assertFalse(self.store.authorized(pending['id']))
        self.reopen()
        normalized = ntpath.normcase(ntpath.normpath(os.path.realpath(self.first)))
        self.assertEqual(self.store.ignored_count(), 1)
        self.assertEqual(self.store.ignored_paths(), {normalized})
        self.assertIsNone(self.adopt(self.login_b, path=self.first.upper()))
        self.assertIsNone(self.adopt(self.login_a, path=self.second))
        self.assertEqual(self.store.accounts(), [])
        self.assertIn('取消', self.store.history()[0]['result'])
        self.assertEqual(self.store.history()[0]['account'], '已授权账户')
        self.store.allow_local_again()
        fresh = self.adopt()
        self.assertNotEqual(key, fresh)
        self.assertEqual((self.store.ignored_count(), self.store.ignored_paths(), self.row(fresh)['target_ids']), (0, set(), []))

    def test_stopping_detached_identity_never_excludes_new_accounts_directory(self):
        old = self.adopt()
        new = self.adopt(self.login_b)
        self.store.stop_local(old)
        self.assertEqual(self.store.ignored_paths(), set())
        self.assertEqual(new, self.adopt(self.login_b))
        self.assertIsNone(self.adopt(self.login_a))
        self.assertFalse(self.row(new)['attached'])
        self.assertEqual(new, self.adopt(self.login_b))

    def test_rename_keeps_alias_local_preserves_old_history_and_prevents_alias_collisions(self):
        key = self.adopt()
        self.store.add_target('授权邮件', 'smtp', 'ma')
        self.store.update_account(key, target_ids=['ma'])
        default = self.row(key)['name']
        self.store.sample(key, self.login_a, self.server, 'USD', -60, now=100)
        first_job = self.store.claim(now=100)
        self.assertTrue(self.store.authorized(first_job['id'], now=100))
        self.store.finish(first_job['id'], now=100)
        self.store.rename_account(key, '前缀' + self.login_a)
        self.store.sample(key, self.login_a, self.server, 'USD', 5, now=105)
        self.store.sample(key, self.login_a, self.server, 'USD', -62, now=400)
        second_job = self.store.claim(now=400)
        self.assertNotIn(default, first_job['text'])
        self.assertNotIn('账户备注', first_job['text'])
        self.assertIn('MT5 账号：' + self.login_a, second_job['text'].splitlines())
        self.assertNotIn('前缀', second_job['text'])
        self.assertNotIn('账户备注', second_job['text'])
        self.assertEqual(self.store.history()[0]['account'], '前缀' + self.login_a)
        self.assertEqual(self.store.history()[-1]['account'], default)
        duplicate = self.adopt('900002345', path=self.second)
        with self.assertRaisesRegex(ValueError, '不同的备注'):
            self.store.rename_account(duplicate, '前缀900002345')
        with self.assertRaisesRegex(ValueError, '不同的备注'):
            self.store.rename_account(duplicate, '前缀' + self.login_a)

    def test_nonlocal_invalid_id_and_empty_server_never_create_or_detach_account(self):
        good = self.adopt()
        for path in (r'\\remote\share\terminal64.exe', r'\\?\C:\hidden\terminal64.exe',
                     'relative/terminal64.exe', r'C:\dir\..\other\terminal64.exe', r'C:\dir\editor64.exe'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.adopt(self.login_b, path=path)
        for login, server in (('0', self.server), ('abc', self.server), (self.login_b, '\nother')):
            with self.subTest(login=login), self.assertRaises(ValueError):
                self.adopt(login, server=server)
        self.assertTrue(self.row(good)['attached'])
        self.assertEqual(len(self.store.accounts()), 1)

    def test_v3_migration_keeps_existing_settings_readings_routes_latches_and_pending_job(self):
        key = self.adopt()
        self.store.add_target('先前邮件', 'smtp', 'ma')
        self.store.update_account(key, threshold='49', margin_threshold='115', target_ids=['ma'])
        self.store.sample(key, self.login_a, self.server, 'USD', -54, now=100, margin=1, margin_level=110)
        snapshot = self.row(key)
        history = self.store.history()
        self.store.close()
        with closing(sqlite3.connect(self.database)) as old:
            old.executescript('''ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys;
                DROP TRIGGER keep_delivery_history; DROP TRIGGER drop_finished_outbox; DROP TABLE delivery_history;
                ALTER TABLE accounts DROP COLUMN pnl_usd; ALTER TABLE targets DROP COLUMN credential_id; DROP TABLE target_keys;
                DROP TABLE local_exclusions; ALTER TABLE accounts DROP COLUMN attached; PRAGMA user_version=3;''')
        self.store = Store(self.database)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 11)
        self.assertEqual(self.row(key), snapshot)
        self.assertEqual(self.store.history(), history)
        self.assertEqual(self.adopt(), key)
        self.assertEqual(self.store.claim(now=101)['target_id'], 'ma')

    def test_failed_adoption_rolls_back_both_detach_and_outage(self):
        old = self.adopt()
        self.store._db.execute("CREATE TRIGGER simulate_abort BEFORE INSERT ON accounts BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.adopt(self.login_b)
        self.assertTrue(self.row(old)['attached'])
        self.assertEqual(self.store.history(), [])
