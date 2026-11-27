import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from monitor.store import SCHEMA, Store


class QQRoutesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.a = self.store.add_account('账户甲', self.root / 'a/terminal64.exe', '123456789', 'Synthetic', '50')
        self.b = self.store.add_account('账户乙', self.root / 'b/terminal64.exe', '987654321', 'Synthetic', '50')
        for key, kind in (('qa', 'qq'), ('qb', 'qq'), ('qtwo', 'qq'), ('ma', 'smtp'), ('mb', 'smtp'), ('fs', 'feishu')):
            self.store.add_target('授权-' + key, kind, key)

    def row(self, key):
        return next(row for row in self.store.accounts() if row['id'] == key)

    def route(self, key, targets):
        self.store.update_account(key, target_ids=targets)

    def first(self, name, now=100, authorize=True):
        job = self.store.claim(now)
        self.assertIsNotNone(job, name)
        self.assertEqual(job['target_id'], name)
        if authorize:
            self.assertTrue(self.store.authorized(job['id'], now=now))
        return job

    def cross(self, key=None, raw=-5120, now=100):
        account = self.row(self.a if key is None else key)
        self.store.sample(account['id'], account['login'], account['server'], 'USC', raw, now)

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def test_loss_identity_and_amount_fields_match_across_all_selected_targets(self):
        self.route(self.a, ['qa', 'fs', 'mb', 'ma'])
        self.cross()
        expected = ['账户备注：账户甲', 'MT5 账号：123456789', 'MT5 服务器：Synthetic', '浮亏：51.20 美元',
                    '阈值：50.00 美元', '时间：' + datetime.fromtimestamp(100).strftime('%Y-%m-%d %H:%M:%S')]
        for target in ('fs', 'qa', 'ma', 'mb'):
            job = self.first(target)
            lines = job['text'].splitlines()
            machine = lines.pop(3)
            self.assertTrue(machine.startswith('监控 VPS：') and machine.removeprefix('监控 VPS：'))
            self.assertEqual(lines, expected)
            self.store.finish(job['id'], 'HTTP 429，限频' if target == 'qa' else None, now=100)
        self.assertIsNone(self.store.claim(500))

    def test_multiple_qq_failures_do_not_duplicate_direct_email_or_use_other_account_routes(self):
        self.route(self.a, ['qa', 'qtwo', 'ma'])
        self.route(self.b, ['qb', 'mb'])
        self.cross()
        self.assertEqual(len(self.store.history()), 3)
        for target, error in (('qa', 'QQ 接口拒绝请求（平台码 40034105）：没有主动消息权限。'),
                              ('qtwo', 'QQ 接口拒绝请求（HTTP 429）：触发频率或配额限制。')):
            self.store.finish(self.first(target)['id'], error, now=101)
        self.store.finish(self.first('ma', 101)['id'], now=101)
        self.assertIsNone(self.store.claim(1000))
        rows = self.store.history()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['account'] == '账户甲' for row in rows))
        self.assertTrue(any('40034105' in row['result'] for row in rows))
        self.assertTrue(any('HTTP 429' in row['result'] and '未重复' in row['result'] for row in rows))
        self.assertEqual(sum(row['channel'].startswith('邮件 ·') for row in rows), 1)

    def test_success_only_means_api_accepted_and_does_not_add_another_job(self):
        self.route(self.a, ['qa'])
        self.cross()
        self.store.finish(self.first('qa')['id'], now=100)
        self.assertIsNone(self.store.claim(1000))
        result = self.store.history()[0]['result']
        self.assertIn('接口已受理', result)
        self.assertIn('不代表', result)
        self.assertNotIn('手机已收到', result)

    def test_claimed_credential_failure_stops_without_logging_credentials_or_sending_mail(self):
        self.route(self.a, ['qa'])
        self.cross()
        job = self.first('qa', authorize=False)
        self.store.finish(job['id'], '凭据损坏，token secret-sentinel https://sensitive.invalid', now=100)
        result = self.store.history()[-1]['result']
        self.assertIn('凭据', result)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertNotIn('sentinel', str(db.execute('SELECT * FROM deliveries').fetchall()))
            self.assertNotIn('sensitive.invalid', str(db.execute('SELECT * FROM deliveries').fetchall()))
        self.assertIsNone(self.store.claim(500))

    def test_qq_specific_rejections_and_pending_review_are_explained_without_raw_content(self):
        self.route(self.a, ['qa'])
        clock = self.enterContext(patch('monitor.store.time.time', return_value=100))
        for diagnostic, reason in (('平台码 40034101', '不在该群'), ('平台码 40054003', '不在该群'),
                                   ('平台码 40054002', '禁言'), ('平台码 40034105', '主动群消息权限不足'),
                                   ('TLS 证书', 'TLS 证书验证失败'), ('重定向', '拒绝跳转'),
                                   ('非法 AppSecret', '官方机器人凭据'), ('等待审核', '投递结果未知')):
            with self.subTest(diagnostic=diagnostic):
                self.store.queue_qq_test(self.a)
                job = self.first('qa', clock.return_value)
                self.store.finish(job['id'], diagnostic + ' raw-secret-sentinel')
                outcome = self.store.history()[0]['result']
                self.assertIn(reason, outcome)
                self.assertNotIn('sentinel', outcome)
                self.assertNotIn('已受理', outcome)
                clock.return_value += 300

    def test_revoke_and_rebind_same_mail_cannot_replay_old_event(self):
        self.route(self.a, ['qa', 'ma'])
        self.cross()
        job = self.first('qa')
        self.route(self.a, ['qa'])
        self.route(self.a, ['qa', 'ma'])
        self.store.finish(job['id'], 'HTTP 429，限频', now=101)
        self.assertTrue(any('已取消' in row['result'] for row in self.store.history()))
        self.assertIsNone(self.store.claim(1000))
        self.cross(raw=-10, now=105)
        self.cross(raw=-5000, now=400)
        self.store.finish(self.first('qa', 400)['id'], 'HTTP 429，限频', now=400)
        self.first('ma', 400)

    def test_no_cross_account_or_later_new_recipient(self):
        self.route(self.a, ['qa'])
        self.route(self.b, ['qb', 'mb'])
        self.cross()
        self.route(self.a, ['qa', 'ma'])
        self.store.finish(self.first('qa')['id'], '投递结果未知：未获确认', now=100)
        self.assertIsNone(self.store.claim(1000))
        result = self.store.history()[0]['result']
        self.assertIn('结果未知', result)
        self.assertEqual(len(self.store.history()), 1)

    def test_permission_rechecked_at_each_direct_mail_delivery_including_retry(self):
        self.route(self.a, ['qa', 'ma'])
        self.cross()
        self.store.finish(self.first('qa')['id'], '限频', now=100)
        self.store.finish(self.first('ma')['id'], '连接失败', now=100)
        self.assertIsNone(self.store.claim(399))
        retry = self.first('ma', 400, authorize=False)
        self.route(self.a, ['qa', 'mb'])
        self.assertFalse(self.store.authorized(retry['id']))
        self.assertIsNone(self.store.claim(1000))
        self.assertTrue(any('不再授权' in row['result'] for row in self.store.history()))

    def test_direct_mail_limited_to_three_attempts_with_no_new_job(self):
        self.route(self.a, ['qa', 'ma'])
        self.cross()
        self.store.finish(self.first('qa')['id'], '结果失败', now=100)
        for stamp in (100, 400, 700):
            self.store.finish(self.first('ma', stamp)['id'], 'SMTP 拒绝', now=stamp)
        self.assertIsNone(self.store.claim(1000))
        self.assertEqual(len(self.store.history()), 2)
        self.assertTrue(any('已尝试 3 次' in row['result'] for row in self.store.history()))

    def test_only_direct_routing_api_and_independent_group_removal(self):
        self.route(self.a, ['qa', 'ma'])
        with self.assertRaises(TypeError):
            self.store.update_account(self.a, fallback_id='mb')
        with self.assertRaises(ValueError):
            self.route(self.a, ['ma', 'missing'])
        self.assertNotIn('fallback_id', self.row(self.a))
        self.assertEqual(self.row(self.a)['target_ids'], ['ma', 'qa'])
        self.store.remove_target('qa')
        self.assertEqual(self.row(self.a)['target_ids'], ['ma'])

    def test_qq_revoke_during_request_wont_redirect_on_old_failure(self):
        self.route(self.a, ['qa', 'qtwo'])
        self.cross()
        job = self.first('qa')
        self.store.update_account(self.a, target_ids=['qtwo'])
        self.store.update_account(self.a, target_ids=['qa', 'qtwo'])
        self.store.finish(job['id'], '投递结果未知：可能已接收', now=100)
        self.store.finish(self.first('qtwo')['id'], now=100)
        self.assertIsNone(self.store.claim(1000))
        self.assertTrue(any('投递结果未知' in row['result'] for row in self.store.history()))

    def test_crash_with_sending_qq_is_unknown_and_does_not_queue_any_other_delivery(self):
        self.route(self.a, ['qa', 'qtwo'])
        self.cross()
        self.first('qa')
        self.first('qtwo')
        self.restart()
        self.restart()
        history = self.store.history()
        self.assertEqual(sum('结果未知' in item['result'] for item in history), 2)
        self.assertEqual(len(history), 2)
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.row(self.a)['breached'])

    def test_account_qq_test_requires_routing_and_does_not_send_amount_or_involve_direct_email(self):
        self.assertEqual(self.store.queue_qq_test(self.a), 0)
        self.assertIn('未绑定 QQ 群', self.store.history()[0]['result'])
        self.route(self.a, ['qa', 'fs', 'ma'])
        self.store.update_account(self.a, enabled=False)
        self.assertEqual(self.store.queue_qq_test(self.a), 1)
        qq_job = self.first('qa', time.time()+1)
        self.store.finish(qq_job['id'], 'QQ 拒绝', now=time.time())
        self.assertIn('账户备注：账户甲', qq_job['text'])
        self.assertIn('MT5 账号：123456789', qq_job['text'])
        for private in ('账户乙', '987654321', '美元', '阈值：', '51.20'):
            self.assertNotIn(private, qq_job['text'])
        self.assertTrue(all(row['actual'] is None for row in self.store.history()))
        self.assertIsNone(self.store.claim(time.time()+1))

    def test_connection_loss_remains_separate_and_direct_email_contains_no_amount(self):
        self.route(self.a, ['qa', 'ma'])
        self.store.failure(self.a, 'offline', '暂时不可连接', now=100)
        direct = self.first('qa')
        self.store.finish(direct['id'], 'QQ 拒绝', now=100)
        mail = self.first('ma')
        self.assertEqual(direct['text'], mail['text'])
        self.assertIn('数据中断', mail['text'])
        self.assertNotIn('美元', mail['text'])
        self.assertNotIn('暂时不可连接', mail['text'])

    def test_legacy_backup_marked_pending_or_claimed_never_sends_even_to_a_direct_recipient(self):
        self.route(self.a, ['ma'])
        for state in ('pending', 'claimed'):
            with self.subTest(state=state):
                self.store.queue_test(account_id=self.a)
                row = self.store._db.execute('SELECT max(id) FROM deliveries').fetchone()[0]
                self.store._db.execute('UPDATE deliveries SET state=?,is_fallback=1 WHERE id=?', (state, row))
                if state == 'pending':
                    self.assertIsNone(self.store.claim())
                else:
                    self.assertFalse(self.store.authorized(row))
                actual = self.store._db.execute('SELECT state,attempts FROM deliveries WHERE id=?', (row,)).fetchone()
                self.assertEqual(tuple(actual), ('cancelled', 0))
        self.assertIsNone(self.store.claim())

    def test_direct_qq_old_snapshot_does_not_override_delivery_or_create_duplicate_email(self):
        self.route(self.a, ['qa', 'ma'])
        self.cross()
        self.store._db.execute("UPDATE accounts SET fallback_id='mb',fallback_rev=10 WHERE id=?", (self.a,))
        self.store._db.execute("UPDATE deliveries SET fallback_id='mb',fallback_rev=10 WHERE target_id='qa'")
        self.store.finish(self.first('qa')['id'], '投递结果未知：网络中断', now=101)
        mail = self.first('ma', now=101)
        self.store.finish(mail['id'], now=102)
        self.restart()
        self.assertIsNone(self.store.claim())
        rows = self.store._db.execute('SELECT target_id,is_fallback,attempts FROM deliveries ORDER BY id').fetchall()
        self.assertEqual([tuple(row) for row in rows], [('qa', 0, 1), ('ma', 0, 1)])

    def test_mail_sends_independently_before_qq_finishes(self):
        self.route(self.a, ['qa', 'ma'])
        self.cross()
        qq_job = self.first('qa')
        mail = self.first('ma')
        self.store.finish(mail['id'], now=100)
        self.store.finish(qq_job['id'], 'HTTP 429', now=102)
        self.assertIsNone(self.store.claim(1000))
        self.assertEqual(len(self.store.history()), 2)

    def test_old_live_schema_preserves_routes_latch_history_and_pending_with_new_payload(self):
        old = self.root / 'legacy.sqlite3'
        with closing(sqlite3.connect(old)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO meta VALUES('mode','live')")
            db.execute("""INSERT INTO accounts(id,name,path,terminal_key,login,server,threshold,health,currency,
                profit,loss,last_ok,breached,loss_routed) VALUES('old','旧账户','x','key','1001','Server','50.00',
                'ok','USC','-5120','51.20',100,1,1)""")
            db.execute("INSERT INTO targets VALUES('mail','本人邮箱','smtp',1)")
            db.execute("INSERT INTO routes VALUES('old','mail')")
            for state in ('sent', 'pending'):
                db.execute("""INSERT INTO deliveries(event_time,account_id,account,category,reason,actual,threshold,
                    target_id,kind,channel,text,state,result,due,attempts) VALUES(?,'old','旧账户','loss','浮亏超线',
                    '51.20','50.00','mail','smtp','邮件 · 本人邮箱',?,?,?,?,1)""",
                    (100 if state == 'pending' else 1, 'MT5TradesMonitor｜原内容\n采集时间（监控机）：2001-09-11 00:00:00',
                     state, '旧结果', 120 if state == 'pending' else 2))
            db.commit()
        with closing(Store(old)) as migrated:
            migrated.mark_waiting()
            account = migrated.accounts()[0]
            self.assertEqual((account['target_ids'], account['loss'], account['breached']), (['mail'], '51.20', True))
            migrated.sample('old', '1001', 'Server', 'USC', -6000, now=105)
            self.assertEqual(len(migrated.history()), 2)
            self.assertIsNone(migrated.claim(419))
            job = migrated.claim(420)
            self.assertEqual(job['target_id'], 'mail')
            self.assertEqual(job['text'], '账户备注：旧账户\n浮亏：51.20 美元\n阈值：50.00 美元\n时间：2001-09-11 00:00:00')
            self.assertTrue(migrated.authorized(job['id'], now=420))
            migrated.finish(job['id'], now=420)
            self.assertTrue(any('第 2 次' in row['result'] for row in migrated.history()))
        with closing(Store(old)) as reopened:
            self.assertIsNone(reopened.claim())
            self.assertEqual(len(reopened.history()), 2)

    def test_nonlive_legacy_marker_rejected_before_schema_migration(self):
        old = self.root / 'other-mode.sqlite3'
        with closing(sqlite3.connect(old)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO meta VALUES('mode','not-live')")
            db.commit()
        with self.assertRaisesRegex(ValueError, '未导入'):
            Store(old)
        with closing(sqlite3.connect(old)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (0,))
            self.assertFalse(any(row[1] == 'fallback_id' for row in db.execute('PRAGMA table_info(accounts)')))


if __name__ == '__main__':
    unittest.main()
