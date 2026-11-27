from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitor.store import Store


class NotificationIdentityTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = folder / 'live.sqlite3'
        self.store = Store(self.db_path)
        self.addCleanup(lambda: self.store.close())
        self.machine = self.enterContext(patch('monitor.store.machine_name', return_value='VPS-ALPHA'))
        self.login, self.server = '910000255', 'Synthetic-Broker-Live'
        self.path = folder / 'test-terminal-private' / 'terminal64.exe'
        self.account = self.store.adopt_local(self.path, self.login, self.server, {self.path})
        self.store.rename_account(self.account, '授权账户甲')
        for kind in ('qq', 'smtp', 'webhook', 'feishu'):
            self.store.add_target('已授权 ' + kind, kind, kind)

    def check_identity(self, text, machine='VPS-ALPHA'):
        self.assertEqual(text.splitlines()[:3], [f'MT5 账号：{self.login}', f'MT5 服务器：{self.server}', f'监控 VPS：{machine}'])
        for private in ('账户备注', '授权账户甲', '新备注', 'test-terminal-private', 'terminal64.exe', '持仓', '余额', '密码', '授权码', 'Windows 用户'):
            self.assertNotIn(private, text)

    def test_all_direct_channels_share_the_same_identity_and_financial_reading(self):
        self.store.update_account(self.account, target_ids=['qq', 'smtp', 'webhook', 'feishu'])
        self.store.sample(self.account, self.login, self.server, 'USC', -5120, now=100)
        messages = {}
        for _ in range(4):
            job = self.store.claim(100)
            self.assertTrue(self.store.authorized(job['id']))
            messages[job['kind']] = job['text']
            self.store.finish(job['id'], now=100)
        self.assertEqual(set(messages), {'feishu', 'webhook', 'qq', 'smtp'})
        self.assertEqual(len(set(messages.values())), 1)
        body = messages['webhook']
        self.check_identity(body)
        self.assertIn('浮亏：51.20 美元\n阈值：50.00 美元', body)
        self.machine.assert_called_once_with()

    def test_mismatch_notifies_only_original_bound_identity_without_observed_foreign_account(self):
        self.store.update_account(self.account, target_ids=['smtp'])
        self.store.sample(self.account, self.login, self.server, 'USD', -22, now=101)
        self.assertFalse(self.store.sample(self.account, '990000333', 'Other-Synthetic-Server', 'USD', -9999, now=102))
        job = self.store.claim(103)
        self.check_identity(job['text'])
        self.assertIn('绑定不符', job['text'])
        for forbidden in ('990000333', 'Other-Synthetic-Server', '22.00', '9999', '美元'):
            self.assertNotIn(forbidden, job['text'])
        self.assertEqual(self.store.accounts()[0]['loss'], '22.00')

    def test_offline_diagnostic_does_not_copy_private_details_in_notification(self):
        self.store.update_account(self.account, target_ids=['webhook'])
        self.store.failure(self.account, 'offline', 'test-terminal-private Windows 用户 SENTINEL 192.0.2.9', now=120)
        job = self.store.claim(120)
        self.check_identity(job['text'])
        self.assertIn('数据中断', job['text'])
        self.assertIn('检测时间：', job['text'])
        self.assertNotIn('192.0.2.9', job['text'])
        self.assertNotIn('SENTINEL', job['text'])
        self.assertNotIn('美元', job['text'])

    def test_direct_email_and_retry_keep_original_machine_and_hide_alias_across_restart(self):
        self.store.update_account(self.account, target_ids=['qq', 'smtp'])
        self.store.sample(self.account, self.login, self.server, 'USD', -50, now=100)
        primary = self.store.claim(100)
        self.assertTrue(self.store.authorized(primary['id']))
        self.check_identity(primary['text'])
        self.store.rename_account(self.account, '改名后')
        self.machine.side_effect = AssertionError('重试和直接邮件不可重新生成来源机器')
        self.store.close()
        self.store = Store(self.db_path)
        self.store.mark_waiting()
        mail = self.store.claim()
        self.assertEqual(mail['kind'], 'smtp')
        self.assertEqual(mail['text'], primary['text'])
        self.assertTrue(self.store.authorized(mail['id'], now=200))
        self.store.finish(mail['id'], 'SMTP 连接失败', now=200)
        self.assertIsNone(self.store.claim(499))
        retry = self.store.claim(500)
        self.assertEqual((retry['id'], retry['text']), (mail['id'], primary['text']))
        self.assertNotIn('改名后', retry['text'])

    def test_new_event_after_recovery_can_show_updated_machine_but_old_event_is_unchanged(self):
        self.store.update_account(self.account, target_ids=['webhook'])
        self.store.sample(self.account, self.login, self.server, 'USD', -51, now=100)
        old = self.store.claim(100)
        self.store.finish(old['id'], now=100)
        self.machine.return_value = 'VPS-BETA'
        self.store.rename_account(self.account, '新备注')
        self.store.sample(self.account, self.login, self.server, 'USD', 5, now=101)
        self.store.sample(self.account, self.login, self.server, 'USD', -52, now=102)
        new = self.store.claim(102)
        self.check_identity(new['text'], 'VPS-BETA')
        saved_old = self.store._db.execute('SELECT text FROM deliveries WHERE id=?', (old['id'],)).fetchone()[0]
        self.assertEqual(saved_old, old['text'])
        self.check_identity(saved_old)

    def test_290_pending_and_retry_omit_only_the_old_alias_line_while_sent_history_is_unchanged(self):
        self.store.update_account(self.account, target_ids=['qq', 'smtp', 'webhook'])
        self.store.sample(self.account, self.login, self.server, 'USC', -5120, now=100)
        sent = self.store.claim(100)
        self.assertEqual(sent['kind'], 'qq')
        self.assertTrue(self.store.authorized(sent['id'], now=100))
        self.store.finish(sent['id'], now=100)
        failed = self.store.claim(100)
        self.assertEqual(failed['kind'], 'smtp')
        self.assertTrue(self.store.authorized(failed['id'], now=100))
        self.store.finish(failed['id'], 'SMTP 连接失败', now=100)
        expected = (f'MT5 账号：{self.login}\nMT5 服务器：{self.server}\n监控 VPS：VPS-ALPHA\n'
                    '浮亏：51.20 美元\n阈值：50.00 美元\n时间：2026-03-10 12:04:45')
        old_text = '账户备注：授权账户甲\n' + expected
        self.store._db.execute('UPDATE deliveries SET text=?', (old_text,))
        self.store.rename_account(self.account, '新备注')
        self.machine.side_effect = AssertionError('已有正文不能按当前账户或机器重新生成。')
        self.store.close()
        self.store = Store(self.db_path)
        self.store.mark_waiting()
        for stamp, kind in ((101, 'webhook'), (400, 'smtp')):
            job = self.store.claim(stamp)
            self.assertEqual((job['kind'], job['text']), (kind, expected))
            self.assertTrue(self.store.authorized(job['id'], now=stamp))
            self.store.finish(job['id'], now=stamp)
        self.assertIsNone(self.store.claim(10**12))
        old_history = next(row for row in self.store.history() if row['channel'].startswith('QQ'))
        self.assertEqual((old_history['message'], old_history['account']), (old_text, '授权账户甲'))
        self.assertIn('已受理', old_history['result'])

    def test_margin_is_two_decimal_display_only_and_comparison_uses_raw_values(self):
        self.store.update_account(self.account, target_ids=['qq'], margin_threshold='150.0041')
        self.store.sample(self.account, self.login, self.server, 'USD', 0, now=100, margin=3, margin_level='150.0042')
        self.assertIsNone(self.store.claim(100))
        self.store.sample(self.account, self.login, self.server, 'USD', 0, now=102, margin=3, margin_level='150.0040')
        job = self.store.claim(102)
        self.check_identity(job['text'])
        self.assertIn('保证金比：150.00%\n阈值：150.00%', job['text'])
        self.assertNotIn('美元', job['text'])
        row = self.store.history()[0]
        self.assertEqual((row['actual'], row['threshold'], row['unit']), ('150.004', '150.0041', '%'))

    def test_per_account_tests_include_identity_no_amount_and_channel_tests_remain_anonymous(self):
        self.store.update_account(self.account, target_ids=['qq'])
        for enqueue in (lambda: self.store.queue_test(account_id=self.account),
                        lambda: self.store.queue_qq_test(self.account)):
            self.assertEqual(enqueue(), 1)
            job = self.store.claim()
            self.check_identity(job['text'])
            for forbidden in ('浮亏：', '阈值：', '保证金比：', '美元', '不含账户数据'):
                self.assertNotIn(forbidden, job['text'])
            self.store.finish(job['id'])
        self.machine.side_effect = AssertionError('设置页渠道测试不读取账户身份或机器名')
        for channel in ('qq', 'webhook', 'feishu', 'smtp'):
            self.assertEqual(self.store.queue_test(target_id=channel), 1)
            job = self.store.claim()
            self.assertEqual(job['target_id'], channel)
            self.assertIn('不含账户数据', job['text'])
            for identity in (self.login, self.server, '授权账户甲', 'VPS-ALPHA', '浮亏：', '美元'):
                self.assertNotIn(identity, job['text'])
            self.store.finish(job['id'])


if __name__ == '__main__':
    unittest.main()
