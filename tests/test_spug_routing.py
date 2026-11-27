import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from monitor.spug import XSendGroup, XSendReceipt
from monitor.store import Store


class SpugRoutingTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.enterContext(patch('monitor.store.machine_name', return_value='SYNTHETIC-VPS'))
        self.login, self.server, self.alias = '88776655', 'Private-Synthetic-Server', '合成测试账户'
        self.account = self.store.add_account(self.alias, r'C:\synthetic\terminal64.exe', self.login, self.server, '50')
        self.store.add_target('授权语音甲', 'spug_xsend', 'voice')
        self.store.add_target('未分配的语音乙', 'spug_xsend', 'other')
        self.store.add_target('授权邮件甲', 'smtp', 'mail')
        self.store.add_target('未分配的邮件乙', 'smtp', 'other-mail')
        self.store.update_account(self.account, target_ids=['voice'])

    def restart(self):
        self.store.close()
        self.store = Store(self.path)
        self.store.mark_waiting()

    def sample(self, raw, when=100, **margin):
        return self.store.sample(self.account, self.login, self.server, 'USC', raw, now=when, **margin)

    def voice(self, now=100, *, authorize=True, title='浮亏告警', target='voice'):
        job = self.store.claim(now)
        self.assertIsNotNone(job)
        self.assertEqual((job['kind'], job['target_id'], job['title']), ('spug_xsend', target, title))
        if authorize:
            self.assertTrue(self.store.authorized(job['id'], job['credential_id'], now=now))
        return job

    def test_all_categories_use_fixed_title_and_snapshot_original_text_for_xsend_and_smtp(self):
        self.store.update_account(self.account, target_ids=['mail', 'voice'], margin_threshold='150')
        self.sample(-5120, margin=1, margin_level=150)
        self.store.failure(self.account, 'mismatch', '非授权账号，诊断含 private-outage-sentinel', now=105)
        self.assertEqual(self.store.queue_test(account_id=self.account), 2)
        self.assertEqual(self.store.queue_test(target_id='voice'), 1)
        self.assertEqual(self.store.queue_test(target_id='mail'), 1)
        rows = self.store._db.execute('SELECT category,kind,text,title FROM deliveries ORDER BY id').fetchall()
        expected = {'loss': '浮亏告警', 'margin': '保证金告警', 'outage': '数据中断', 'test': '通知测试', 'config_test': '通知测试'}
        actual = {row['category']: row['title'] for row in rows if row['kind'] == 'spug_xsend'}
        self.assertEqual(actual, expected)
        mail = {row['category']: row['text'] for row in rows if row['kind'] == 'smtp'}
        self.assertEqual(mail, {row['category']: row['text'] for row in rows if row['kind'] == 'spug_xsend'})
        self.assertIn('51.20 美元', mail['loss'])
        self.assertIn('阈值：', mail['margin'])
        for category in ('loss','margin','outage','test'):
            self.assertNotIn(self.alias, mail[category])
            self.assertNotIn('账户备注', mail[category])
            for private in (self.login, self.server, 'SYNTHETIC-VPS'):
                self.assertIn(private, mail[category])
                self.assertNotIn(private, actual[category])
        self.assertNotIn(self.login, mail['config_test'])
        self.assertEqual([row['message'] for row in reversed(self.store.history()) if 'Spug 直发' in row['channel']],
                         [row['text'] for row in rows if row['kind'] == 'spug_xsend'])

    def test_explicit_failure_or_unknown_even_before_io_never_redials_or_changes_channel(self):
        clock = self.enterContext(patch('monitor.store.time.time', return_value=100))
        for error, state, diagnosis, authorize in (
                (XSendReceipt((XSendGroup('voice', 'failed', 'rejected'),)), 'failed', '拒绝', True),
                (XSendReceipt((XSendGroup('voice', 'failed', 'rate'),)), 'failed', '限频', True),
                (XSendReceipt((XSendGroup('text', 'unknown', 'reply'),)), 'unknown', '回执', True),
                (XSendReceipt((XSendGroup('text', 'failed', 'tls'),)), 'failed', '证书', True),
                ('无法读取凭据 secret-sentinel-other https://example.invalid/key/123456789', 'failed', '凭据', False),
                (None, 'unknown', '结果未知', True)):
            with self.subTest(error=error):
                self.assertEqual(self.store.queue_test(target_id='voice'), 1)
                job = self.voice(clock.return_value, title='通知测试', authorize=authorize)
                self.store.finish(job['id'], error)
                self.store.finish(job['id'], now=clock.return_value + 1)
                record = self.store._db.execute('SELECT state,result,attempts FROM deliveries WHERE id=?', (job['id'],)).fetchone()
                self.assertEqual((record['state'], record['attempts']), (state, 1))
                for phrase in (diagnosis, '未自动重试'):
                    self.assertIn(phrase, record['result'])
                for private in ('已受理', 'secret-sentinel-other', 'example.invalid', '123456789'):
                    self.assertNotIn(private, record['result'])
                self.assertIsNone(self.store.claim(10**12))
                clock.return_value += 1
        self.assertTrue(all(row['channel'] == 'Spug 直发 · 授权语音甲' for row in self.store.history()))

    def test_spug_fails_once_and_only_the_separately_authorized_mail_retries(self):
        self.store.update_account(self.account, target_ids=['mail', 'voice'])
        self.sample(-5000)
        jobs = {job['kind']: job for job in (self.store.claim(100), self.store.claim(100))}
        for job in jobs.values():
            self.assertTrue(self.store.authorized(job['id'], now=100))
        self.store.finish(jobs['spug_xsend']['id'], XSendReceipt((XSendGroup('text','failed','rejected'),)), now=100)
        self.store.finish(jobs['smtp']['id'], 'SMTP 连接失败', now=100)
        self.assertIsNone(self.store.claim(399))
        retry = self.store.claim(400)
        self.assertEqual((retry['id'], retry['target_id'], retry['text']),
                         (jobs['smtp']['id'], 'mail', jobs['smtp']['text']))
        self.assertTrue(self.store.authorized(retry['id'], now=400))
        self.store.finish(retry['id'], now=400)
        self.assertIsNone(self.store.claim(10**12))
        self.assertEqual(len(self.store.history()), 2)
        self.assertTrue(any('第 2 次' in row['result'] for row in self.store.history()))

    def test_first_exact_cross_latches_after_success_or_failure_and_recovers_for_new_episode(self):
        self.sample(-4999)
        self.assertIsNone(self.store.claim(100))
        self.sample(-5000, 105)
        first = self.voice(105)
        self.store.finish(first['id'], XSendReceipt((XSendGroup('voice','accepted',request_id='test-a'),)), now=105)
        self.assertIn('受理不代表送达、响铃或接听', self.store.history()[0]['result'])
        self.sample(-5555, 110)
        self.restart()
        self.sample(-6000, 120)
        self.assertIsNone(self.store.claim(120))
        self.sample(-4999, 125)
        self.sample(-5000, 1905)
        second = self.voice(1905)
        self.assertNotEqual(first['id'], second['id'])
        self.store.finish(second['id'], '投递结果未知：超时', now=1905)
        self.sample(-10000, 1910)
        self.restart()
        self.sample(-9999, 1915)
        self.assertIsNone(self.store.claim(10**12))
        self.assertEqual(len(self.store.history()), 2)

    def test_restart_reclaims_only_never_started_call_and_never_replays_inflight(self):
        self.sample(-5000)
        first = self.voice(authorize=False)
        self.assertEqual(first['credential_id'], 'voice')
        self.restart()
        recovered = self.voice()
        self.assertEqual(recovered['id'], first['id'])
        self.restart()
        self.restart()
        self.sample(-5200, 125)
        self.assertIsNone(self.store.claim(10**12))
        row, = self.store.history()
        self.assertIn('投递结果未知', row['result'])
        self.assertIn('不再重发', row['result'])
        self.assertEqual(row['title'], '浮亏告警')
        self.assertIn(self.login, row['message'])

    def test_no_cross_account_route_and_no_replacement_or_reauthorization_replay(self):
        other_login = '91230001'
        other_account = self.store.add_account('另一账户', r'C:\other\terminal64.exe', other_login, self.server, '25')
        self.store.update_account(other_account, target_ids=['other'])
        self.sample(-5000, 100)
        self.store.sample(other_account, other_login, self.server, 'USD', -25, now=105)
        old_voice = self.voice(authorize=False)
        self.store.commit_target_edit(self.store.target_details('voice'), '新收件人', replacement_id='replacement')
        self.assertFalse(self.store.authorized(old_voice['id']))
        self.store.finish(old_voice['id'], '平台拒绝', now=106)
        self.store.update_account(self.account, target_ids=['replacement'])
        self.store.finish(self.voice(106, target='other')['id'], now=106)
        self.sample(-5500, 110)
        self.assertIsNone(self.store.claim(10**12))
        self.assertTrue(any('已取消' in row['result'] for row in self.store.history()))
        self.sample(100, 115)
        self.sample(-5000, 120)
        self.assertEqual(self.voice(120, target='replacement')['target_id'], 'replacement')

    def test_revoking_inflight_voice_then_restarting_never_reenables_voice_or_fallback(self):
        self.sample(-5000)
        self.voice()
        self.store.update_account(self.account, target_ids=[])
        self.restart()
        self.store.update_account(self.account, target_ids=['mail', 'voice'])
        self.sample(-5900, 110)
        self.assertIsNone(self.store.claim(10**12))
        row, = self.store.history()
        self.assertIn('不再重发', row['result'])
        self.assertIn('投递结果未知', row['result'])

    def test_fails_closed_if_a_corrupt_spug_record_has_extra_text_or_wrong_title_or_prior_attempt(self):
        for text, attempts in (('浮亏告警\nMT5 账号：888000', 0), ('保证金告警', 0), ('通知测试', 1)):
            with self.subTest(text=text, attempts=attempts):
                self.store.queue_test(target_id='voice')
                self.store._db.execute("UPDATE deliveries SET title=?,attempts=? WHERE state='pending'", (text, attempts))
                self.assertIsNone(self.store.claim(10**12))
                self.assertIn('取消', self.store.history()[0]['result'])
        self.store.queue_test(target_id='voice')
        valid = self.voice(10**12, title='通知测试', authorize=False)
        self.store._db.execute('UPDATE deliveries SET title=? WHERE id=?', ('附加内容', valid['id']))
        self.assertFalse(self.store.authorized(valid['id']))
        self.assertIsNone(self.store.claim(10**12))

    def test_preview_is_read_only_and_each_explicit_target_gets_one_call_per_event(self):
        self.store.update_account(self.account, target_ids=['other', 'voice', 'mail'])
        self.assertEqual(self.store.test_spug_targets(account_id=self.account), {'other', 'voice'})
        self.assertEqual(self.store.test_spug_targets(target_id='voice'), {'voice'})
        self.assertEqual(self.store.test_spug_targets(target_id='other-mail'), set())
        self.assertEqual(self.store.history(), [])
        self.assertIsNone(self.store.claim())
        self.sample(-5000, 100)
        self.sample(-6000, 105)
        seen = []
        while job := self.store.claim(105):
            self.assertTrue(self.store.authorized(job['id']))
            seen.append(job['target_id'])
            self.store.finish(job['id'], XSendReceipt((XSendGroup('voice','failed','rate'),)) if job['kind'] == 'spug_xsend' else None, now=105)
        self.assertCountEqual(seen, ['mail','other','voice'])
        self.assertIsNone(self.store.claim(10**12))
        self.assertEqual(self.store.queue_test(account_id=self.account, expected_spug={'voice','other'}), 3)

    def test_recheck_changed_account_voice_set_rejects_entire_test_including_mail(self):
        self.store.update_account(self.account, target_ids=['mail'])
        consent = self.store.test_spug_targets(account_id=self.account)
        with closing(Store(self.path)) as second:
            for changed in (['mail','voice'], ['mail','other'], ['mail','other','voice'], ['mail']):
                second.update_account(self.account, target_ids=changed)
                with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, '变更.*重新确认'):
                    self.store.queue_test(account_id=self.account, expected_spug=consent)
                self.assertEqual(self.store.history(), [])
                self.assertIsNone(self.store.claim())
                consent = self.store.test_spug_targets(account_id=self.account)
        self.assertEqual(self.store.queue_test(account_id=self.account, expected_spug=consent), 1)
        self.assertEqual(self.store.claim()['target_id'], 'mail')

    def test_settings_snapshot_cannot_test_replaced_destination_even_if_display_name_unchanged(self):
        consent = self.store.test_spug_targets(target_id='voice')
        self.store.commit_target_edit(self.store.target_details('voice'), '授权语音甲', replacement_id='replacement')
        for selected in ('voice', 'replacement', 'mail'):
            with self.subTest(selected=selected), self.assertRaisesRegex(ValueError, '变更'):
                self.store.queue_test(target_id=selected, expected_spug=consent)
        for invalid in ({}, {'account_id': self.account, 'target_id': 'mail'}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.test_spug_targets(**invalid)
        self.assertEqual(self.store.history(), [])
        consent = self.store.test_spug_targets(target_id='replacement')
        self.assertEqual(self.store.queue_test(target_id='replacement', expected_spug=consent), 1)
        self.voice(10**12, title='通知测试', target='replacement')


if __name__ == '__main__':
    unittest.main()
