import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from monitor import notify, transfer
from monitor.store import Store


MAIL = {'host': 'mail.example.invalid', 'port': 465, 'security': 'ssl', 'sender': 'from@example.invalid',
        'recipient': 'to@example.invalid', 'user': 'synthetic-user', 'password': 'synthetic-retired-pass'}
NEXT_MAIL = {**MAIL, 'password': 'synthetic-current-pass'}
QQ = {'app_id': '11111', 'group_openid': 'synthetic_group', 'app_secret': 'synthetic-app-secret'}
FEISHU = {'url': 'https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-address', 'secret': 'synthetic-signature'}
WECOM = {'url': 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic-group'}
CUSTOM = {'url': 'https://custom.example.invalid/hook', 'headers': {'Authorization': 'Bearer synthetic'}}


class ScopeTests(unittest.TestCase):
    def changed(self, kind, before, **edits):
        return notify.destination_changed(kind, notify.validate(kind, before), notify.validate(kind, {**before, **edits}))

    def test_only_smtp_password_can_rotate_on_the_same_identity(self):
        self.assertFalse(self.changed('smtp', MAIL, password=NEXT_MAIL['password']))
        for field, value in (('host', 'other.invalid'), ('user', 'other'), ('port', 587), ('security', 'starttls'),
                             ('sender', 'other@example.invalid'), ('recipient', 'other@example.invalid')):
            with self.subTest(field=field):
                self.assertTrue(self.changed('smtp', MAIL, **{field: value}))

    def test_qq_and_both_feishu_formats_separate_secret_and_destination(self):
        self.assertFalse(self.changed('qq', QQ, app_secret='synthetic-new-secret'))
        self.assertTrue(self.changed('qq', QQ, app_id='22222'))
        self.assertTrue(self.changed('qq', QQ, group_openid='other_group'))
        for kind in ('feishu', 'webhook'):
            with self.subTest(kind=kind):
                self.assertFalse(self.changed(kind, FEISHU, secret=''))
                self.assertTrue(self.changed(kind, FEISHU, url=FEISHU['url'] + '-other'))
        self.assertFalse(self.changed('webhook', WECOM, protocol='wecom'))
        self.assertTrue(self.changed('webhook', WECOM, url=WECOM['url'] + '-other'))
        self.assertTrue(self.changed('webhook', WECOM, url=FEISHU['url']))

    def test_every_custom_endpoint_change_requires_fresh_authorization(self):
        self.assertFalse(self.changed('webhook', CUSTOM))
        for edits in ({'url': CUSTOM['url'] + '?group=other'}, {'headers': {'Authorization': 'Bearer other'}},
                      {'template': '{"group":"other","message":"{{text}}"}'}, {'headers': {}}):
            with self.subTest(field=next(iter(edits))):
                self.assertTrue(self.changed('webhook', CUSTOM, **edits))


class CredentialFixture(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(folder)
        self.store = Store(self.folder / 'local.sqlite3')
        self.addCleanup(self.store.close)
        self.configs = {}
        self.vault = Mock(spec=notify.Vault)
        self.vault.load.side_effect = self.configs.__getitem__

    def add(self, kind, config):
        self.configs['target'] = notify.validate(kind, config)
        self.store.add_target('授权目标', kind, 'target')

    def rotate(self, config, key='new-key'):
        current = self.store.target_details('target')
        self.configs[key] = notify.validate(current['kind'], config)
        self.store.commit_target_edit(current, current['name'], new_credential_id=key)


class CurrentDeliveryTests(CredentialFixture):
    def setUp(self):
        super().setUp()
        self.dispatcher = notify.Dispatcher('unused', self.vault)
        self.post = self.enterContext(patch.object(notify, 'send'))
        self.token = self.enterContext(patch.object(notify.qq, 'access_token', return_value='fake-token'))

    def claim(self):
        self.store.queue_test(target_id='target')
        return self.store.claim()

    def deliver(self, job):
        receipt = self.dispatcher._deliver(self.store, job)
        if receipt is not None:
            self.store.finish(*receipt)
        return receipt

    def test_already_retired_claim_cannot_load_or_send_the_old_key(self):
        self.add('smtp', MAIL)
        old = self.claim()
        self.rotate(NEXT_MAIL)
        del self.configs['target']
        self.assertIsNone(self.deliver(old))
        self.vault.load.assert_not_called()
        new = self.store.claim()
        self.assertEqual((new['id'], new['credential_id']), (old['id'], 'new-key'))
        self.assertEqual(self.deliver(new), (old['id'], None))
        self.vault.load.assert_called_once_with('new-key')
        self.post.assert_called_once_with('smtp', NEXT_MAIL, old['text'])
        self.assertIsNone(self.store.claim())

    def test_legacy_test_without_snapshot_reads_current_key_and_does_not_fall_back(self):
        self.add('smtp', MAIL)
        self.rotate(NEXT_MAIL)
        del self.configs['target']
        job = self.claim()
        del job['credential_id']
        self.assertEqual(self.deliver(job), (job['id'], None))
        self.vault.load.assert_called_once_with('new-key')
        self.post.assert_called_once_with('smtp', NEXT_MAIL, job['text'])

    def test_rotation_during_old_key_load_requeues_before_final_authorization(self):
        self.add('smtp', MAIL)
        job = self.claim()

        def rotate_during_load(key):
            old = self.configs[key]
            self.rotate(NEXT_MAIL)
            return old

        self.vault.load.side_effect = rotate_during_load
        self.assertIsNone(self.deliver(job))
        self.post.assert_not_called()
        self.vault.load.side_effect = self.configs.__getitem__
        self.deliver(self.store.claim())
        self.post.assert_called_once_with('smtp', NEXT_MAIL, job['text'])

    def test_missing_retired_blob_during_load_does_not_consume_retry_of_requeued_record(self):
        self.add('smtp', MAIL)
        job = self.claim()

        def remove_while_opening(key):
            self.rotate(NEXT_MAIL)
            del self.configs[key]
            raise notify.DeliveryError('未找到此目标的加密凭据，请重新配置。')

        self.vault.load.side_effect = remove_while_opening
        self.deliver(job)
        self.post.assert_not_called()
        self.vault.load.side_effect = self.configs.__getitem__
        self.deliver(self.store.claim())
        self.post.assert_called_once_with('smtp', NEXT_MAIL, job['text'])
        self.assertEqual(len(self.store.history()), 1)
        self.assertIn('第 1 次', self.store.history()[0]['result'])

    def test_change_to_another_group_after_qq_auth_prevents_old_and_new_group_messages(self):
        self.add('qq', QQ)
        job = self.claim()

        def replace_after_token_requested(config):
            current = self.store.target_details('target')
            self.store.commit_target_edit(current, current['name'], replacement_id='new-group')
            self.configs['new-group'] = {**config, 'group_openid': 'other_group'}
            return 'retired-synthetic-token'

        self.token.side_effect = replace_after_token_requested
        self.assertIsNone(self.deliver(job))
        self.token.assert_called_once_with(QQ)
        self.post.assert_not_called()
        self.assertIsNone(self.store.claim())
        self.assertIn('已取消', self.store.history()[0]['result'])

    def test_deleting_already_claimed_target_never_opens_vault_or_posts(self):
        self.add('smtp', MAIL)
        job = self.claim()
        self.store.remove_target('target')
        self.assertIsNone(self.deliver(job))
        self.vault.load.assert_not_called()
        self.post.assert_not_called()


class CurrentTransferTests(CredentialFixture):
    def setUp(self):
        super().setUp()
        self.file = self.folder / 'test.json'
        self.add('smtp', MAIL)
        self.rotate(NEXT_MAIL)

    def input(self, name='授权目标', config=NEXT_MAIL):
        self.file.write_text(json.dumps({'format': 'MT5TradesMonitor.settings', 'version': 1,
            'defaults': self.store.defaults(), 'targets': [{'name': name, 'kind': 'smtp', 'config': config}]}), encoding='utf-8')

    def test_export_never_includes_stale_password_even_if_old_blob_still_exists(self):
        self.assertEqual(transfer.export_settings(self.store, self.vault, self.file), 1)
        self.vault.load.assert_called_once_with('new-key')
        plain = self.file.read_bytes()
        self.assertNotIn(MAIL['password'].encode(), plain)
        self.assertEqual(json.loads(plain)['targets'][0]['config'], NEXT_MAIL)

    def test_import_dedup_checks_current_pointer_even_without_the_first_blob(self):
        self.input()
        del self.configs['target']
        result = transfer.import_settings(self.store, self.vault, self.file)
        self.assertEqual(result, transfer.ImportResult(0, 1, 0))
        self.vault.load.assert_called_once_with('new-key')
        self.vault.create.assert_not_called()

    def test_import_with_old_password_is_never_mistaken_for_duplicate_or_overwritten(self):
        self.input(config=MAIL)
        result = transfer.import_settings(self.store, self.vault, self.file)
        self.assertEqual(result, transfer.ImportResult(1, 0, 1))
        self.vault.create.assert_called_once()
        self.assertNotIn(self.vault.create.call_args.args[0], self.configs)
        self.assertEqual(self.store.target_details('target')['credential_id'], 'new-key')

    def test_import_rejects_current_retired_blob_and_removed_target_key_before_staging(self):
        self.rotate({**MAIL, 'password': 'synthetic-currenter-pass'}, 'latest')
        del self.configs['new-key']
        self.store.add_target('已删除', 'smtp', 'previous-target')
        self.store.remove_target('previous-target')
        self.input('全新目标')
        for used in ('latest', 'new-key', 'previous-target'):
            with self.subTest(), patch.object(transfer, 'uuid4', return_value=SimpleNamespace(hex=used)):
                with self.assertRaisesRegex(transfer.TransferError, '冲突'):
                    transfer.import_settings(self.store, self.vault, self.file)
        self.vault.create.assert_not_called()
        self.vault.remove.assert_not_called()

    def test_rotation_during_export_keeps_previous_file_and_no_temporary_files(self):
        self.file.write_bytes(b'previous-file')

        def rotated(key):
            old = self.configs[key]
            self.rotate({**NEXT_MAIL, 'password': 'synthetic-newer'}, key='latest')
            return old

        self.vault.load.side_effect = rotated
        with self.assertRaisesRegex(transfer.TransferError, '变更'):
            transfer.export_settings(self.store, self.vault, self.file)
        self.assertEqual(self.file.read_bytes(), b'previous-file')
        self.assertEqual(list(self.folder.glob('*.tmp')), [])

    def test_destination_edit_during_import_cleans_only_the_staged_blob(self):
        self.input('新增的一份')

        def change_during_stage(*args):
            self.rotate({**NEXT_MAIL, 'password': 'synthetic-newer'}, key='latest')

        self.vault.create.side_effect = change_during_stage
        with self.assertRaisesRegex(transfer.TransferError, '变更'):
            transfer.import_settings(self.store, self.vault, self.file)
        self.vault.remove.assert_called_once_with(self.vault.create.call_args.args[0])
        self.assertNotIn(self.vault.remove.call_args.args[0], self.configs)
        self.assertEqual(len(self.store.targets()), 1)
        self.assertEqual(self.store.target_details('target')['credential_id'], 'latest')


if __name__ == '__main__':
    unittest.main()
