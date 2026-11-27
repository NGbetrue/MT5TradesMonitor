import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from monitor.notify import DeliveryError, Vault
from monitor.store import Store
from monitor.workspace import Workspace


@unittest.skipUnless(os.name == 'nt', '使用真正的 Windows 当前用户 DPAPI')
class WorkspaceTargetEditTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ws = object.__new__(Workspace)
        self.ws.stopped = False
        self.ws.credential_warning = ''
        self.ws.store = Store(directory / 'test.db')
        self.addCleanup(self.ws.store.close)
        self.ws.vault = Vault(directory / 'vault')
        self.config = {'app_id': '98765', 'app_secret': 'old-test-secret', 'group_openid': 'test-unchanged-group'}
        self.key = self.ws.save_target('群', 'qq', self.config)
        self.before = self.ws.target_for_edit(self.key)

    def test_rejected_edit_does_not_publish_or_orphan_a_new_credential(self):
        rotated = {**self.config, 'app_secret': 'dummy-new-secret'}
        with patch.object(self.ws.store, 'commit_target_edit', side_effect=sqlite3.OperationalError('test')):
            with self.assertRaises(sqlite3.OperationalError):
                self.ws.edit_target(self.before, '新名', 'qq', rotated)
        self.assertEqual(self.ws.target_for_edit(self.key), self.before)
        self.assertEqual(len(list(self.ws.vault.folder.iterdir())), 1)
        with self.assertRaises(ValueError):
            self.ws.edit_target(self.before, '群', 'qq', {**rotated, 'group_openid': 'another-test-group'})
        self.assertEqual(self.ws.target_for_edit(self.key), self.before)

    def test_old_editor_cannot_revert_password_and_removal_uses_current_vault_file(self):
        rotated = {**self.config, 'app_secret': 'dummy-new-secret'}
        self.assertEqual(self.ws.edit_target(self.before, '群', 'qq', rotated), self.key)
        current = self.ws.target_for_edit(self.key)
        self.assertNotEqual(current['credential_id'], self.key)
        self.assertEqual(current['config'], rotated)
        with self.assertRaises(ValueError):
            self.ws.edit_target(self.before, '其他名', 'qq', self.config)
        self.ws.remove_target(self.key)
        self.assertFalse(list(self.ws.vault.folder.iterdir()))
        self.assertTrue(self.ws.store.target_key_used(current['credential_id']))

    def test_failed_old_file_cleanup_does_not_undo_committed_edit_or_select_the_old_secret(self):
        updated = {**self.config, 'app_secret': 'dummy-new-secret'}
        with patch.object(self.ws.vault, 'remove', side_effect=DeliveryError('旧文件占用')):
            self.assertEqual(self.ws.edit_target(self.before, '新备注', 'qq', updated), self.key)
        self.assertIn('清理', self.ws.credential_warning)
        self.assertEqual(self.ws.target_for_edit(self.key)['config'], updated)

    def test_legacy_spug_conversion_requires_consent_preserves_unrelated_routes_and_rolls_back_on_conflict(self):
        old_config = {'url': 'https://push.spug.cc/send/offline-template-before-upgrade'}
        direct = {'token': 'local-test-xsend-key', 'channels': ['app']}
        self.ws.vault.restore_legacy_spug('old', old_config)
        self.ws.store.import_notification_settings([{'id': 'old', 'name': '原来的电话', 'kind': 'spug'}], self.ws.store.defaults())
        before = self.ws.target_for_edit('old')
        existing = self.ws.save_target('已占用名称', 'spug_xsend', direct)
        account = self.ws.store.add_account('甲', r'C:\offline\terminal64.exe', '900001', 'Offline', '50')
        self.ws.store.update_account(account, target_ids=[self.key, existing])
        files_before = {path.name for path in self.ws.vault.folder.iterdir()}
        with self.assertRaisesRegex(ValueError, '授权'):
            self.ws.edit_target(before, '原来的电话', 'spug_xsend', direct)
        with self.assertRaisesRegex(ValueError, '名称|重名'):
            self.ws.edit_target(before, '已占用名称', 'spug_xsend', direct, confirm_destination=True)
        self.assertEqual(self.ws.target_for_edit('old'), before)
        self.assertEqual({path.name for path in self.ws.vault.folder.iterdir()}, files_before)
        fresh = self.ws.edit_target(before, '原来的电话', 'spug_xsend', direct, confirm_destination=True)
        self.assertNotEqual(fresh, 'old')
        self.assertEqual(self.ws.target_for_edit(fresh)['config'], direct)
        with self.assertRaises(ValueError):
            self.ws.target_for_edit('old')
        self.assertEqual(set(self.ws.account(account)['target_ids']), {self.key, existing})
        self.assertEqual((self.ws.store.history(), self.ws.store.claim()), ([], None))
