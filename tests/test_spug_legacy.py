import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from monitor import notify, transfer
from monitor.dialogs import TargetDialog
from monitor.store import Store
from monitor.workspace import Workspace


TEMPLATE_CODE = 'SYNTHETIC_legacy_voice_token'
URL = 'https://push.spug.cc/send/' + TEMPLATE_CODE
HEADER = 'Bearer synthetic-legacy-authorization'
BODY_VALUE = 'synthetic-private-field'
LEGACY = {'url': URL, 'protocol': 'custom', 'secret': '', 'template': '{"key":"' + BODY_VALUE + '","body":"{{text}}"}',
          'headers': {'Authorization': HEADER}}
NORMAL = {'url': 'https://authorized.example.invalid/alert'}


@unittest.skipUnless(os.name == 'nt', '实际导入旧凭据使用 Windows 当前用户 DPAPI')
class LegacySpugWebhookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.workspace('source')
        for name in ('http.client.HTTPSConnection', 'socket.socket.connect', 'socket.getaddrinfo', 'monitor.spug._post'):
            guard = self.enterContext(patch(name, side_effect=AssertionError('旧 Webhook 不得访问网络或拨号')))
            self.addCleanup(guard.assert_not_called)
        blob, salt = self.source.vault._location('old')
        blob.parent.mkdir(parents=True, exist_ok=True)
        envelope = json.dumps({'version': 1, 'kind': 'webhook', 'config': LEGACY}).encode('utf-8')
        blob.write_bytes(notify._dpapi(envelope, salt, protect=True))
        self.source.store.add_target('旧模板', 'webhook', 'old')

    def workspace(self, machine):
        workspace = object.__new__(Workspace)
        workspace.stopped = False
        workspace.credential_warning = ''
        workspace.store = Store(self.folder / machine / 'db.sqlite3')
        self.addCleanup(workspace.store.close)
        workspace.vault = notify.Vault(self.folder / machine / 'credentials')
        return workspace

    def account(self, workspace):
        return workspace.store.add_account('账户甲', str(self.folder / 'fake' / 'terminal64.exe'), '12344555', 'Synthetic', '20')

    def assert_redacted(self, text):
        for secret in (TEMPLATE_CODE, HEADER, BODY_VALUE, URL):
            self.assertNotIn(secret, text)

    def test_old_dpapi_editor_can_open_masked_but_saving_same_official_address_is_blocked(self):
        existing = self.source.target_for_edit('old')
        self.assertEqual(existing['config'], LEGACY)
        save = Mock()
        dialog = TargetDialog(None, 'webhook', save, existing=existing)
        try:
            self.assertIn('新增 Spug 直发', dialog.protocol_label.text())
            for field in ('url', 'headers', 'template'):
                self.assertEqual(dialog.fields[field].echoMode(), QLineEdit.EchoMode.Password)
                self.assert_redacted(dialog.fields[field].displayText() + dialog.fields[field].toolTip())
            dialog.name_edit.setText('仍是通用 Webhook')
            dialog.save_button.click()
            self.assertIn('新增 Spug 直发', dialog.feedback.text())
            self.assert_redacted(dialog.feedback.text())
            save.assert_not_called()
            dialog.fields['url'].setText(NORMAL['url'])
            self.assertEqual((dialog.fields['headers'].text(), dialog.fields['template'].text()), ('', ''))
            dialog.save_button.click()
            save.assert_called_once_with('仍是通用 Webhook', 'webhook', notify.validate('webhook', NORMAL))
        finally:
            dialog.reject()
            dialog.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_changing_to_normal_url_requires_revocation_and_never_grants_voice_permission(self):
        account = self.account(self.source)
        store = self.source.store
        store.update_account(account, target_ids=['old'])
        store.sample(account, '12344555', 'Synthetic', 'USD', -42, now=100)
        job = store.claim(now=100)
        existing = self.source.target_for_edit('old')
        with self.assertRaisesRegex(ValueError, '确认'):
            self.source.edit_target(existing, '新接口', 'webhook', NORMAL)
        self.assertEqual(store.accounts()[0]['target_ids'], ['old'])
        replacement = self.source.edit_target(existing, '新接口', 'webhook', NORMAL, confirm_destination=True)
        self.assertNotEqual(replacement, 'old')
        self.assertEqual(self.source.target_for_edit(replacement)['kind'], 'webhook')
        self.assertEqual(self.source.target_for_edit(replacement)['config'], notify.validate('webhook', NORMAL))
        self.assertEqual(store.accounts()[0]['target_ids'], [])
        self.assertFalse(store.test_spug_targets(account_id=account))
        self.assertFalse(store.authorized(job['id']))
        self.assertIsNone(store.claim())
        self.assertIn('取消', store.history()[0]['result'])

    def test_mixed_json_round_trip_keeps_original_kind_headers_template_and_no_inherited_routes(self):
        self.source.save_target('普通目标', 'webhook', NORMAL)
        self.source.save_target('独立新增的直发', 'spug_xsend', {'token': 'synthetic-xsend-key', 'channels': ['app']})
        self.source.store.update_account(self.account(self.source), target_ids=['old'])
        filename = self.folder / 'mixed.json'
        self.assertEqual(transfer.export_settings(self.source.store, self.source.vault, filename), 3)
        first = json.loads(filename.read_text(encoding='utf-8'))
        old = next(row for row in first['targets'] if row['name'] == '旧模板')
        self.assertEqual(old, {'name': '旧模板', 'kind': 'webhook', 'config': LEGACY})
        destination = self.workspace('destination')
        existing_account = self.account(destination)
        self.assertEqual(transfer.import_settings(destination.store, destination.vault, filename), transfer.ImportResult(3, 0, 0))
        self.assertEqual(transfer.import_settings(destination.store, destination.vault, filename), transfer.ImportResult(0, 3, 0))
        targets = {row['name']: row for row in destination.store.targets()}
        self.assertNotEqual(targets['旧模板']['id'], targets['独立新增的直发']['id'])
        self.assertEqual(destination.target_for_edit(targets['旧模板']['id'])['config'], LEGACY)
        self.assertFalse(destination.store.test_spug_targets(account_id=existing_account))
        self.assertFalse(destination.store.accounts()[0]['target_ids'])
        self.assertIsNone(destination.store.claim())
        back = self.folder / 'back.json'
        self.assertEqual(transfer.export_settings(destination.store, destination.vault, back), 3)
        self.assertEqual(json.loads(back.read_text(encoding='utf-8')), first)
        self.assertEqual(transfer.import_settings(self.source.store, self.source.vault, back), transfer.ImportResult(0, 3, 0))
        self.assertEqual(self.source.store.accounts()[0]['target_ids'], ['old'])

    def test_legacy_already_queued_financial_message_and_retries_never_contact_official_endpoint(self):
        account = self.account(self.source)
        store = self.source.store
        store.update_account(account, target_ids=['old'])
        store.sample(account, '12344555', 'Synthetic', 'USD', -42, now=100)
        dispatcher = notify.Dispatcher('unused', self.source.vault)
        for stamp in (100, 700, 1900):
            job = store.claim(now=stamp)
            self.assertEqual(job['kind'], 'webhook')
            self.assertIn('42.00 美元', job['text'])
            receipt = dispatcher._deliver(store, job)
            self.assertEqual(receipt[0], job['id'])
            self.assertIn('新增 Spug 直发', receipt[1])
            self.assert_redacted(receipt[1])
            store.finish(*receipt, now=stamp)
        self.assertIsNone(store.claim(10000))
        self.assertEqual(len(store.history()), 1)
        self.assert_redacted(store.history()[0]['result'])
        self.assert_redacted('\n'.join(store._db.iterdump()))

    def test_ordinary_create_save_and_edit_cannot_add_the_legacy_address_or_replace_files(self):
        existing = self.source.target_for_edit('old')
        old_file, = self.source.vault.folder.glob('*.dpapi')
        ciphertext = old_file.read_bytes()
        for operation in (lambda: self.source.save_target('新模板', 'webhook', LEGACY),
                          lambda: self.source.vault.create('new-template', 'webhook', LEGACY),
                          lambda: self.source.vault.save('old', 'webhook', LEGACY),
                          lambda: self.source.edit_target(existing, '误保存', 'webhook', LEGACY, confirm_destination=True)):
            with self.subTest(), self.assertRaisesRegex(ValueError, '新增 Spug 直发') as caught:
                operation()
            self.assert_redacted(str(caught.exception))
        self.assertEqual(old_file.read_bytes(), ciphertext)
        self.assertEqual(len(self.source.store.targets()), 1)
        self.assertEqual(list(self.source.vault.folder.iterdir()), [old_file])

    def test_import_compatibility_does_not_allow_invalid_header_or_template_or_overwrite_file(self):
        for invalid in ({**LEGACY, 'headers': {'Host': HEADER}}, {**LEGACY, 'template': '{"bad":"' + BODY_VALUE + '"}'},
                        {**LEGACY, 'url': 'http://push.spug.cc/send/' + TEMPLATE_CODE}):
            document = {'format': 'MT5TradesMonitor.settings', 'version': 1, 'defaults': self.source.store.defaults(), 'targets': [
                {'name': '有效', 'kind': 'webhook', 'config': NORMAL}, {'name': '无效', 'kind': 'webhook', 'config': invalid}]}
            path = self.folder / 'mixed-invalid.json'
            path.write_text(json.dumps(document), encoding='utf-8')
            with self.subTest(), self.assertRaises(transfer.TransferError) as caught:
                transfer.import_settings(self.source.store, self.source.vault, path)
            self.assert_redacted(str(caught.exception))
            self.assertEqual(len(self.source.store.targets()), 1)
        with self.assertRaisesRegex(notify.DeliveryError, '未覆盖'):
            self.source.vault.restore_blocked_webhook('old', LEGACY)
        self.assertEqual(self.source.target_for_edit('old')['config'], LEGACY)


if __name__ == '__main__':
    unittest.main()
