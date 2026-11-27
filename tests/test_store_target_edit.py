import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from monitor.store import Store


class TargetEditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'live.sqlite3'
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.account = self.store.add_account('合成账户', r'C:\synthetic\terminal64.exe', '1000123', 'Synthetic', '50')
        self.store.add_target('旧群', 'qq', 'group')
        self.store.add_target('收件邮箱', 'smtp', 'mail')
        self.store.update_account(self.account, target_ids=['group'])

    def sample(self, amount=-51, now=100):
        self.store.sample(self.account, '1000123', 'Synthetic', 'USD', amount, now)

    def edit(self, key, name, **kwargs):
        return self.store.commit_target_edit(self.store.target_details(key), name, **kwargs)

    def account_row(self):
        return self.store.accounts()[0]

    def test_v4_upgrade_is_nondestructive_and_reserves_even_inactive_keys(self):
        self.store.set_defaults('75', '400')
        self.store.add_target('已移除群', 'qq', 'retired')
        self.store.remove_target('retired')
        self.sample()
        targets, accounts, history = self.store.targets(), self.store.accounts(), self.store.history()
        self.store.close()
        with closing(sqlite3.connect(self.path)) as legacy:
            legacy.executescript('''ALTER TABLE deliveries DROP COLUMN title; DROP TABLE delivery_cooldowns; DROP TABLE delivery_destination_keys;
                DROP TRIGGER keep_delivery_history; DROP TRIGGER drop_finished_outbox; DROP TABLE delivery_history;
                ALTER TABLE accounts DROP COLUMN pnl_usd; ALTER TABLE targets DROP COLUMN credential_id;
                DROP TABLE target_keys; PRAGMA user_version=4;''')
        self.store = Store(self.path)
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 12)
        self.assertEqual((self.store.targets(), self.store.accounts(), self.store.history()), (targets, accounts, history))
        self.assertEqual(self.store.defaults(), {'threshold': '75.00', 'margin_threshold': '400.00'})
        self.assertEqual(self.store.target_details('group'), dict(id='group', kind='qq', name='旧群', credential_id='group'))
        self.assertTrue(self.store.target_key_used('retired'))
        self.assertFalse(self.store.target_key_used('not-used'))
        self.assertIsNone(self.store._db.execute("SELECT credential_id FROM targets WHERE id='group'").fetchone()[0])
        with self.assertRaises(ValueError):
            self.store.target_details('retired')
        self.assertEqual(self.store.claim(100)['credential_id'], 'group')

    def test_rename_preserves_direct_route_claim_and_historical_name(self):
        self.sample()
        job = self.store.claim(100)
        accounts, history = self.store.accounts(), self.store.history()
        self.assertEqual(self.edit('group', '  原收件群（新备注）  '), 'group')
        self.assertEqual(self.store.target_details('group'), dict(id='group', kind='qq', name='原收件群（新备注）', credential_id='group'))
        self.assertEqual(set(self.store.targets()[0]), {'id', 'name', 'kind'})
        self.assertEqual((self.store.accounts(), self.store.history()), (accounts, history))
        self.assertTrue(self.store.authorized(job['id'], 'group'))
        self.store.finish(job['id'], '限频', now=101)
        self.assertIsNone(self.store.claim(101))
        self.sample(-10, 110)
        self.sample(-51, 115)
        loss_events = [item['channel'] for item in self.store.history()]
        self.assertIn('QQ 官方机器人 · 旧群', loss_events)
        self.assertIn('QQ 官方机器人 · 原收件群（新备注）', loss_events)

    def test_rotation_keeps_authorized_jobs_but_stale_claim_cannot_send_or_redirect(self):
        self.store.update_account(self.account, target_ids=['group', 'mail'])
        self.sample()
        old = self.store.claim(100)
        self.assertEqual(old['credential_id'], 'group')
        self.assertEqual(self.edit('group', '群新名', new_credential_id='qq-v2'), 'group')
        self.assertFalse(self.store.authorized(old['id'], old['credential_id']))
        self.store.finish(old['id'], '凭据不可用', now=101)
        self.assertEqual(len(self.store.history()), 2)
        same = self.store.claim(101)
        self.assertEqual((same['id'], same['target_id'], same['credential_id']), (old['id'], 'group', 'qq-v2'))
        self.assertFalse(self.store.authorized(same['id'], old['credential_id']))
        self.assertTrue(self.store.authorized(same['id'], same['credential_id']))
        self.store.finish(same['id'], '限频', now=101)
        history = self.store.history()
        self.edit('mail', '收件邮箱', new_credential_id='mail-v2')
        self.assertEqual(self.store.history(), history)
        self.assertEqual(self.account_row()['target_ids'], ['group', 'mail'])
        mail = self.store.claim(101)
        self.assertEqual((mail['target_id'], mail['credential_id']), ('mail', 'mail-v2'))
        self.assertTrue(self.store.authorized(mail['id'], 'mail-v2'))
        self.store.finish(mail['id'], now=101)
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.account_row()['breached'])

    def test_credential_rotation_does_not_replay_inflight_or_reset_attempts_and_due_time(self):
        self.store.update_account(self.account, target_ids=['mail'])
        self.sample()
        first = self.store.claim(100)
        self.assertTrue(self.store.authorized(first['id'], 'mail', now=100))
        self.edit('mail', '收件邮箱', new_credential_id='mail-v2')
        self.assertIsNone(self.store.claim())
        self.store.finish(first['id'], '认证失败', now=100)
        self.edit('mail', '收件邮箱', new_credential_id='mail-v3')
        self.assertIsNone(self.store.claim(399))
        retry = self.store.claim(400)
        self.assertEqual((retry['id'], retry['credential_id']), (first['id'], 'mail-v3'))
        self.assertTrue(self.store.authorized(retry['id'], 'mail-v3', now=400))
        self.store.finish(retry['id'], now=400)
        self.assertIn('第 2 次', self.store.history()[0]['result'])
        self.assertTrue(self.store.target_key_used('mail-v2'))

    def test_replacement_with_same_name_revokes_claim_and_pending_only_for_affected_group(self):
        self.sample()
        self.store.queue_test(target_id='group')
        old = self.store.claim(100)
        history_before = self.store.history()
        self.assertEqual(self.edit('group', '旧群', replacement_id='different-group'), 'different-group')
        self.assertEqual(self.store.target_details('different-group')['credential_id'], 'different-group')
        with self.assertRaises(ValueError):
            self.store.target_details('group')
        self.assertEqual(self.account_row()['target_ids'], [])
        history = self.store.history()
        self.assertEqual([(item['account'], item['channel'], item['actual']) for item in history],
                         [(item['account'], item['channel'], item['actual']) for item in history_before])
        self.assertTrue(all('已取消' in item['result'] for item in history))
        self.assertFalse(self.store.authorized(old['id'], old['credential_id']))
        self.store.finish(old['id'], '凭据不存在')
        self.store.update_account(self.account, target_ids=['different-group'])
        self.sample(-56, 110)
        self.assertIsNone(self.store.claim())
        self.sample(0, 115)
        self.sample(-52, 120)
        self.assertEqual(self.store.claim(120)['target_id'], 'different-group')

    def test_replacing_inflight_group_does_not_redirect_unknown_receipt_or_unbind_other_groups(self):
        self.store.add_target('保留群', 'qq', 'other')
        self.store.update_account(self.account, target_ids=['group', 'other'])
        self.sample()
        old = self.store.claim(100)
        self.assertEqual(old['target_id'], 'group')
        self.assertTrue(self.store.authorized(old['id']))
        self.edit('group', '其他收件身份', replacement_id='replacement')
        self.assertEqual(self.account_row()['target_ids'], ['other'])
        self.store.finish(old['id'], '投递结果未知：超时', now=101)
        self.assertTrue(any('投递结果未知' in row['result'] for row in self.store.history()))
        remaining = self.store.claim(101)
        self.assertEqual(remaining['target_id'], 'other')
        self.store.finish(remaining['id'])
        self.assertIsNone(self.store.claim())

    def test_replacing_direct_mail_cancels_pending_delivery_and_prevents_snapshot_replay(self):
        self.store.update_account(self.account, target_ids=['group', 'mail'])
        self.sample()
        qq = self.store.claim(100)
        self.store.finish(qq['id'], 'HTTP 429', now=101)
        old = self.store.claim(101)
        self.assertEqual(old['target_id'], 'mail')
        self.edit('mail', '收件邮箱', replacement_id='new-mail')
        self.assertEqual(self.account_row()['target_ids'], ['group'])
        self.assertFalse(self.store.authorized(old['id']))
        self.store.update_account(self.account, target_ids=['group', 'new-mail'])
        self.assertIsNone(self.store.claim())
        self.sample(0, 105)
        self.sample(-52, 110)
        qq = self.store.claim(110)
        self.edit('new-mail', '下一个收件人', replacement_id='third-mail')
        self.store.update_account(self.account, target_ids=['group', 'third-mail'])
        self.store.finish(qq['id'], '限频', now=111)
        self.assertIsNone(self.store.claim())
        self.assertTrue(any('原授权已撤销' in row['result'] for row in self.store.history()))

    def test_stale_or_malformed_snapshot_rejected_without_writing_or_leaking_fields(self):
        original = self.store.target_details('group')
        with closing(Store(self.path)) as another:
            another.commit_target_edit(original, '新的备注')
        with self.assertRaises(ValueError):
            self.store.commit_target_edit(original, '过期的备注', new_credential_id='not-consumed')
        self.assertFalse(self.store.target_key_used('not-consumed'))
        before = self.store.target_details('group')
        for bad in (None, {'id': 'group'}, {**before, 'account': 'private-sentinel'}, {**before, 'kind': 'smtp'},
                    {**before, 'id': []}, {**before, 'credential_id': 'private-sentinel'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as error:
                self.store.commit_target_edit(bad, '不应成功', replacement_id='unused')
            self.assertNotIn('private-sentinel', str(error.exception))
        self.assertFalse(self.store.target_key_used('unused'))
        self.assertEqual(self.store.target_details('group'), before)
        self.edit('group', before['name'], new_credential_id='qq-v2')
        with self.assertRaises(ValueError):
            self.store.commit_target_edit(before, '过期指针', replacement_id='unused')
        self.store.remove_target('group')
        with self.assertRaises(ValueError):
            self.store.commit_target_edit(before, '已移除', replacement_id='unused')
        self.assertFalse(self.store.target_key_used('unused'))

    def test_active_inactive_historical_keys_never_reused_by_new_edit_replace_or_import(self):
        self.store.add_target('临时', 'qq', 'retired')
        self.edit('retired', '临时', new_credential_id='retired-v2')
        self.edit('retired', '临时', new_credential_id='retired-v3')
        self.store.remove_target('retired')
        self.edit('mail', '收件邮箱', new_credential_id='mail-v2')
        self.edit('group', '旧群', new_credential_id='group-v2')
        current = self.store.target_details('group')
        self.sample()
        snapshot = self.store.accounts(), self.store.targets(), self.store.history()
        self.store.close()
        self.store = Store(self.path)
        for used in ('group', 'mail', 'retired', 'retired-v2', 'retired-v3', 'mail-v2', 'group-v2'):
            self.assertTrue(self.store.target_key_used(used))
            with self.subTest(key=used):
                for field in ('replacement_id', 'new_credential_id'):
                    with self.assertRaises(ValueError):
                        self.store.commit_target_edit(current, '修改失败', **{field: used})
                with self.assertRaises(ValueError):
                    self.store.add_target('不能用', 'smtp', used)
                with self.assertRaises(ValueError):
                    self.store.import_notification_settings([{'id': used, 'kind': 'smtp', 'name': '不能用'}], self.store.defaults())
        for invalid in (None, [], '', 'path/to/file', 'synthetic-key\nother'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.target_key_used(invalid)
        with self.assertRaises(ValueError):
            self.store.commit_target_edit(current, '互斥参数', new_credential_id='key-a', replacement_id='key-b')
        self.assertEqual((self.store.accounts(), self.store.targets(), self.store.history()), snapshot)
        self.assertFalse(self.store.target_key_used('key-a'))
        self.assertFalse(self.store.target_key_used('key-b'))

    def test_name_conflict_respects_legacy_feishu_family_casefold_and_rolls_back(self):
        self.store.add_target('Existing WebHook', 'feishu', 'legacy')
        self.store.add_target('另一个', 'webhook', 'hook')
        self.store.update_account(self.account, target_ids=['hook'])
        self.sample()
        snapshot = self.store.accounts(), self.store.targets(), self.store.history()
        for options in ({}, {'new_credential_id': 'staged'}, {'replacement_id': 'staged'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.edit('hook', ' existing webhook  ', **options)
        self.assertEqual((self.store.accounts(), self.store.targets(), self.store.history()), snapshot)
        self.assertFalse(self.store.target_key_used('staged'))
        self.assertEqual(self.store.claim(100)['credential_id'], 'hook')

    def test_injected_write_failure_rolls_back_revocation_and_credential_reservation(self):
        self.sample()
        pending = self.store.claim(100)
        snapshot = self.store.accounts(), self.store.targets(), self.store.history()
        self.store._db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON targets WHEN NEW.id='new-group'
            BEGIN SELECT RAISE(ABORT,'synthetic write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.edit('group', '旧群', replacement_id='new-group')
        self.assertFalse(self.store.target_key_used('new-group'))
        self.assertEqual((self.store.accounts(), self.store.targets(), self.store.history()), snapshot)
        self.store._db.execute("""CREATE TRIGGER fail_rotate BEFORE UPDATE OF name ON targets
            BEGIN SELECT RAISE(ABORT,'synthetic write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.edit('group', '新名', new_credential_id='staged')
        self.assertFalse(self.store.target_key_used('staged'))
        self.assertEqual(self.store.target_details('group')['credential_id'], 'group')
        self.assertEqual((self.store.accounts(), self.store.targets(), self.store.history()), snapshot)
        self.assertTrue(self.store.authorized(pending['id'], 'group'))


if __name__ == '__main__':
    unittest.main()
