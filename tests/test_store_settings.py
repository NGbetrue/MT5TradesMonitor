import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from monitor.store import Store


FACTORY = {'threshold': '50.00', 'margin_threshold': None}
IMPORTED = {'threshold': '82.25', 'margin_threshold': '150.12345'}


def target(key='hook', name='运维群', kind='webhook'):
    return {'id': key, 'name': name, 'kind': kind}


class StoreSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def adopt(self, login='123456789', directory='terminal-a'):
        path = rf'C:\MT5-test\{directory}\terminal64.exe'
        return self.store.adopt_local(path, login, 'Synthetic', [path])

    def account(self, key):
        return next(row for row in self.store.accounts() if row['id'] == key)

    def test_defaults_are_exact_persistent_and_share_per_account_validation(self):
        self.assertEqual(self.store.defaults(), FACTORY)
        self.store.set_defaults(' 0082.2500 ', '150.1234500')
        self.reopen()
        self.assertEqual(self.store.defaults(), IMPORTED)
        for loss, margin in ((None, '15'), ('0', None), ('1.234', '15'), ('6', '0'), ('6', 'NaN'), ('6', '-1')):
            with self.subTest(loss=loss, margin=margin), self.assertRaises(ValueError):
                self.store.set_defaults(loss, margin)
            self.assertEqual(self.store.defaults(), IMPORTED)
        self.store.set_defaults('4', '  ')
        self.assertEqual(self.store.defaults(), {'threshold': '4.00', 'margin_threshold': None})
        self.assertEqual((self.store.accounts(), self.store.history()), ([], []))

    def test_defaults_only_for_new_identity_not_existing_or_returning_with_active_latches(self):
        self.store.set_defaults(**IMPORTED)
        original = self.adopt()
        before = self.account(original)
        self.assertEqual({key: before[key] for key in IMPORTED}, IMPORTED)
        self.store.add_target('群', 'qq', 'qq')
        self.store.add_target('邮箱', 'smtp', 'mail')
        self.store.update_account(original, threshold='20', margin_threshold='400', target_ids=['qq', 'mail'])
        self.store.sample(original, '123456789', 'Synthetic', 'USC', -2000, 100, margin=1, margin_level=400)
        before, history = self.account(original), self.store.history()
        self.assertTrue(before['breached'] and before['margin_breached'])
        self.store.set_defaults('100', None)
        self.assertEqual((self.account(original), self.store.history()), (before, history))
        newcomer = self.account(self.adopt('987654321'))
        self.assertEqual((newcomer['threshold'], newcomer['margin_threshold'], newcomer['target_ids']), ('100.00', None, []))
        self.assertEqual(self.adopt(), original)
        self.store.sample(original, '123456789', 'Synthetic', 'USC', -2100, 120, margin=1, margin_level=350)
        restored = self.account(original)
        for column in ('threshold', 'margin_threshold', 'breached', 'margin_breached', 'target_ids'):
            self.assertEqual(restored[column], before[column])
        self.assertEqual([row for row in self.store.history() if row['unit']], history)

    def test_upgrading_v4_preserves_feishu_and_pending_risk_alert_not_old_manual_test(self):
        original = self.adopt()
        self.store.add_target('旧飞书', 'feishu', 'old')
        self.store.update_account(original, threshold='9', target_ids=['old'])
        self.store.sample(original, '123456789', 'Synthetic', 'USD', -10, 100)
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT key FROM meta ORDER BY key").fetchall(), [('mode',)])
            db.executescript('''DROP TRIGGER finish_manual_batch; DROP INDEX open_manual_batch; DROP TABLE manual_test_dispatches;
                ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys;
                DROP TRIGGER keep_delivery_history; DROP TRIGGER drop_finished_outbox; DROP TABLE delivery_history;
                ALTER TABLE accounts DROP COLUMN pnl_usd; ALTER TABLE targets DROP COLUMN credential_id;
                DROP TABLE target_keys; PRAGMA user_version=4;''')
            db.execute('''INSERT INTO deliveries(event_time,account_id,account,category,reason,actual,threshold,target_id,
                kind,channel,text,state,result,due) VALUES(101,NULL,'渠道配置','test','手动测试通知',NULL,NULL,'old',
                'feishu','飞书 · 旧飞书','旧渠道测试，不含财务数据','pending','等待发送',101)''')
            db.commit()
        self.store = Store(self.path)
        self.store.mark_waiting()
        self.assertEqual(self.store.defaults(), FACTORY)
        accounts, history = self.store.accounts(), self.store.history()
        rows = [target(), target('qq', '新群', 'qq'), target('mail', '新邮箱', 'smtp'), target('legacy2', '旧版另一群', 'feishu')]
        self.store.import_notification_settings(rows, IMPORTED)
        self.assertEqual(self.store.defaults(), IMPORTED)
        self.assertEqual((self.store.accounts(), self.store.history()), (accounts, history))
        self.assertEqual({row['id']: row['kind'] for row in self.store.targets()},
                         {'old': 'feishu', 'hook': 'webhook', 'qq': 'qq', 'mail': 'smtp', 'legacy2': 'feishu'})
        self.assertIn('重新点击测试', next(row['result'] for row in history if row['account'] == '渠道配置'))
        pending = self.store.claim(101)
        self.assertEqual((pending['target_id'], pending['kind']), ('old', 'feishu'))
        self.assertIn('浮亏', pending['text'])
        self.assertTrue(self.store.authorized(pending['id']))
        self.store.finish(pending['id'])
        self.assertIsNone(self.store.claim())
        self.store.queue_test(target_id='hook')
        queued = self.store.claim()
        self.assertEqual((queued['kind'], queued['target_id']), ('webhook', 'hook'))
        self.assertTrue(self.store.authorized(queued['id']))

    def test_conflicts_invalid_targets_or_unexpected_fields_reject_whole_import(self):
        self.store.add_target(' Ops 群 ', 'feishu', 'old')
        self.store.add_target('保留历史', 'qq', 'retired')
        self.store.remove_target('retired')
        original = self.store.targets()
        for bad in (target('another', ' oPs 群 '), target('old', '新邮箱', 'smtp'), target('retired'),
                    target('new', '二号', 'unknown'), target('new', '', 'qq'), target('bad/path'),
                    target(kind=[]), target(name='内\n部换行'), target('hook', '另一个名字'),
                    target('second', '运维群', 'feishu'), {'name': '缺项'}, dict(target(), url='secret-sentinel')):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as raised:
                self.store.import_notification_settings([target(), bad], IMPORTED)
            self.assertNotIn('secret-sentinel', str(raised.exception))
            self.assertEqual((self.store.targets(), self.store.defaults()), (original, FACTORY))
        for malformed in (None, 'targets', {'targets': []}, [None]):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                self.store.import_notification_settings(malformed, IMPORTED)
        self.assertEqual(self.store.history(), [])
        self.assertIsNone(self.store.claim())

    def test_invalid_defaults_or_write_failure_roll_back_new_targets_and_both_settings(self):
        self.store.set_defaults(**IMPORTED)
        for invalid in (None, {'threshold': '2'}, dict(IMPORTED, extra='no'), dict(IMPORTED, threshold='0'),
                        dict(IMPORTED, margin_threshold='-4')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.import_notification_settings([target()], invalid)
            self.assertEqual((self.store.targets(), self.store.defaults()), ([], IMPORTED))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER reject_setting BEFORE INSERT ON meta WHEN NEW.key='default_margin_threshold'
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.import_notification_settings([target()], FACTORY)
        self.reopen()
        self.assertEqual((self.store.targets(), self.store.defaults(), self.store.history()), ([], IMPORTED, []))

    def test_import_registry_and_defaults_appear_together_to_other_connection(self):
        snapshots = []
        with closing(Store(self.path)) as reader:
            def observe():
                snapshots.append((reader.targets(), reader.defaults()))
                return 1

            self.store._db.create_function('observe_snapshot', 0, observe)
            self.store._db.execute("""CREATE TEMP TRIGGER capture BEFORE INSERT ON meta
                WHEN NEW.key='default_margin_threshold' BEGIN SELECT observe_snapshot(); END""")
            self.store.import_notification_settings([target()], IMPORTED)
            self.assertEqual(snapshots, [([], FACTORY)])
            self.assertEqual((reader.targets(), reader.defaults()), ([target()], IMPORTED))
            self.store.import_notification_settings([], FACTORY)
            self.assertEqual(reader.targets(), [target()])
            self.assertEqual(reader.defaults(), FACTORY)

    def test_settings_qq_job_only_for_clicked_group_with_no_account_even_when_routes_exist(self):
        clock = self.enterContext(patch('monitor.store.time.time', return_value=100))
        for group in ('group-a', 'group-b'):
            self.store.add_target(group, 'qq', group)
        for login, mail in (('123456789', 'mail-a'), ('987654321', 'mail-b')):
            account = self.adopt(login, login)
            self.store.add_target(mail, 'smtp', mail)
            self.store.update_account(account, target_ids=['group-a', 'group-b', mail])
        for error in ('HTTP 429 限频', '访问令牌无效', '投递结果未知：可能已受理', None):
            with self.subTest(error=error):
                self.assertEqual(self.store.queue_test(target_id='group-b'), 1)
                job = self.store.claim()
                self.assertEqual((job['target_id'], job['kind']), ('group-b', 'qq'))
                for private in ('@', '123456789', '987654321', '尾号', '美元', '%', '50'):
                    self.assertNotIn(private, job['text'])
                self.assertIn('测试', job['text'])
                if error != '访问令牌无效':
                    self.assertTrue(self.store.authorized(job['id']))
                self.store.finish(job['id'], error)
                self.assertIsNone(self.store.claim())
                clock.return_value += 300
                result = self.store.history()[0]
                self.assertEqual((result['account'], result['actual'], result['threshold']), ('渠道配置', None, None))
                self.assertIn('主动测试', result['reason'])
                self.assertIn('未重复请求 QQ' if error else '接口已受理', result['result'])
                if not error:
                    self.assertIn('不代表', result['result'])
                self.assertNotIn('手机已收到', result['result'])
        self.assertEqual(len(self.store.history()), 4)

    def test_settings_qq_test_needs_no_routes_but_removal_before_send_cancels(self):
        self.store.add_target('群', 'qq', 'group')
        self.assertEqual(self.store.queue_test(target_id='group'), 1)
        claimed = self.store.claim()
        self.store.remove_target('group')
        self.assertFalse(self.store.authorized(claimed['id']))
        self.store.finish(claimed['id'], '凭据不可用')
        with self.assertRaises(ValueError):
            self.store.queue_test(target_id='group')
        self.assertIn('已取消', self.store.history()[0]['result'])
        self.assertIsNone(self.store.claim())

    def test_stopped_during_settings_qq_test_is_unknown_without_extra_delivery_or_retry(self):
        self.store.add_target('群', 'qq', 'group')
        self.store.add_target('邮箱', 'smtp', 'mail')
        self.store.update_account(self.adopt(), target_ids=['group', 'mail'])
        self.store.queue_test(target_id='group')
        self.assertTrue(self.store.authorized(self.store.claim()['id']))
        self.reopen()
        self.reopen()
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(self.store.history()), 1)
        self.assertIn('结果未知', self.store.history()[0]['result'])
        self.assertIn('未重复请求 QQ', self.store.history()[0]['result'])

    def test_only_explicit_empty_configuration_tests_can_send_without_account(self):
        self.store.add_target('群', 'qq', 'group')
        for edit in ("category='loss'", "category='test'", "actual='123.45'", "threshold='1.00'", 'is_fallback=1'):
            with self.subTest(edit=edit):
                self.store.queue_test(target_id='group')
                self.store._db.execute('UPDATE deliveries SET ' + edit + " WHERE state='pending'")
                self.assertIsNone(self.store.claim())
                self.assertIn('没有当前授权', self.store.history()[0]['result'])


if __name__ == '__main__':
    unittest.main()
