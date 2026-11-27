import base64
import json
import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from monitor import transfer
from monitor.cooldown import CooldownPolicy
from monitor.notify import DeliveryError, Vault
from monitor.schedule import MonitorSchedule
from monitor.store import Store


PASSPHRASE = 'synthetic-old-config-password'
LEGACY_211 = base64.b64decode(
    'TVQ1VHJhZGVzTW9uaXRvci5jZmcaAdhhn34gQn6Z9LIPveuQXG0xcXoOQrkqM/TzosqVc6dkfhw28/SR66pD4Cs2DV2L9ok'
    'xkvoO0ZkMT23deQgLhr9910Hq2Qn9PleMsQaoNfr+2RnkmVhh9Xj5nMWT0lqk2Ca+TKiVcVkhcV78pFljAI3qMPxQC3yurAAq'
    'EiAQfoGiSGWgpPu5dIeQyE9fJm+M4rSkgFGSLcZEM6JrwHS9AgiPoYpeJB9bBw0HZk0e7P/vakK8JHqgNcsoXmYB7NdcVdJ8Nh'
    'lekA3xgNFITtEyX5iqIEer9aa00Sit6EwX0H5PtzA04QFr0QCzMoDuMtM3nW01BRNE3nOqnBh7f3jlkAAP8U6H7a/vgeQYZ+Ew'
    'oMvWxEdzTg==')
HEADER = {'format': 'MT5TradesMonitor.settings', 'version': 1}
DEFAULTS = {'threshold': '32.75', 'margin_threshold': '175.0921'}
ONLY_WINDOWS = unittest.skipUnless(os.name == 'nt', '实际 DPAPI 凭据读写需要 Windows')
FEISHU = {'url': 'https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-feishu-key', 'secret': 'dummy-signing-sentinel'}
WECOM = {'url': 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=dummy-wecom-sentinel'}
CUSTOM = {'url': 'https://hook.example.invalid/internal?route=dummy-hook-sentinel', 'protocol': 'custom',
          'template': '{"notice":{"text":"{{text}}"}}', 'headers': {'Authorization': 'Bearer dummy-header-sentinel'}}
QQ = {'app_id': '10101010', 'app_secret': 'dummy-app-secret-sentinel', 'group_openid': 'dummy-group-openid-sentinel'}
SMTP = {'host': 'smtp.example.invalid', 'port': 465, 'security': 'ssl', 'user': 'dummy-smtp-user',
        'password': 'dummy-mail-authorization-sentinel', 'sender': 'from@example.invalid', 'recipient': 'to@example.invalid'}
SPUG = {'token': 'offline-only-transfer-sentinel', 'channels': ['app']}
OLD_TEMPLATE = {'url': 'https://push.spug.cc/send/offline-only-old-template'}


class TransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / '监控设置.json'
        self.source = Store(self.root / 'source' / 'live.sqlite3')
        self.addCleanup(self.source.close)
        self.destination = Store(self.root / 'destination' / 'live.sqlite3')
        self.addCleanup(self.destination.close)
        self.source_vault = Vault(self.root / 'source' / 'vault')
        self.destination_vault = Vault(self.root / 'destination' / 'vault')
        for name in ('create_connection', 'getaddrinfo'):
            blocker = patch.object(socket, name, side_effect=AssertionError('迁移不可连接网络'))
            blocker.start()
            self.addCleanup(blocker.stop)

    def export(self):
        return transfer.export_settings(self.source, self.source_vault, self.file)

    def import_file(self, password=None):
        return transfer.import_settings(self.destination, self.destination_vault, self.file, password)

    def add(self, key, name, kind, config, *, destination=False):
        store, vault = (self.destination, self.destination_vault) if destination else (self.source, self.source_vault)
        vault.save(key, kind, config)
        store.add_target(name, kind, key)

    def snapshot(self):
        vault = self.destination_vault
        return (self.destination.defaults(), self.destination.targets(), self.destination.accounts(), self.destination.schedule(),
                self.destination.cooldown_policy(), self.destination.history(), {path.name: path.read_bytes() for path in vault.folder.glob('*')})

    @ONLY_WINDOWS
    def test_real_dpapi_round_trip_all_channels_and_defaults_no_accounts_routes_or_history(self):
        configs = (('qq', 'QQ 群', 'qq', QQ), ('mail', '邮件', 'smtp', SMTP), ('old', '原飞书', 'feishu', FEISHU),
                   ('corp', '企微群', 'webhook', WECOM), ('custom', '自建通知', 'webhook', CUSTOM),
                   ('direct', 'Spug App', 'spug_xsend', SPUG),
                   ('new', '新飞书', 'webhook', {**FEISHU, 'url': FEISHU['url'] + '-two'}))
        for row in configs:
            self.add(*row)
        self.add('retired', '已撤权的目标', 'smtp', SMTP)
        self.source.remove_target('retired')
        self.source.set_defaults(**DEFAULTS)
        self.source.set_cooldown_policy(CooldownPolicy('account', 9, 61))
        alias, login, server = '只存在于源账户', '812348901234', 'Synthetic-Broker-Private'
        key = self.source.add_account(alias, r'C:\Fake-Private\terminal64.exe', login, server, '999.95')
        self.source.update_account(key, target_ids=['qq', 'custom', 'mail', 'direct'])
        self.source.sample(key, login, server, 'USD', -1500.31, 100)
        self.assertTrue(self.source.history())

        self.assertEqual(self.export(), len(configs))
        plain = self.file.read_bytes()
        sentinels = ('dummy-wecom-sentinel', CUSTOM['headers']['Authorization'], QQ['app_secret'],
                     QQ['group_openid'], SMTP['password'], FEISHU['secret'], 'smtp.example.invalid',
                     SPUG['token'])
        for value in (*sentinels, DEFAULTS['margin_threshold'], '自建通知'):
            self.assertIn(value.encode(), plain)
        self.assertTrue(plain.startswith(b'{\n  "format":'))
        self.assertTrue(plain.endswith(b'\n'))
        document = json.loads(plain.decode('utf-8'))
        self.assertEqual(set(document), {'format', 'version', 'defaults', 'targets', 'schedule', 'cooldown_policy'})
        self.assertEqual({key: document[key] for key in HEADER}, {**HEADER, 'version': 3})
        self.assertEqual(document['cooldown_policy'], {'scope': 'account', 'normal_minutes': 9, 'spug_minutes': 61})
        self.assertEqual(document['schedule'], {'mode': 'all_day', 'start': '09:00', 'end': '18:00'})
        self.assertEqual(document['defaults'], DEFAULTS)
        self.assertEqual(next(row['config'] for row in document['targets'] if row['kind'] == 'spug_xsend'), SPUG)
        self.assertTrue(all(set(row) == {'kind', 'config', 'name'} for row in document['targets']))
        for private in (key, alias, login, server, 'Fake-Private', '1500.31', '999.95', '已撤权的目标', PASSPHRASE):
            self.assertNotIn(private.encode(), plain)

        self.assertEqual(self.import_file(), transfer.ImportResult(len(configs), 0, 0))
        self.assertEqual(self.destination.defaults(), DEFAULTS)
        self.assertEqual(self.destination.cooldown_policy(), CooldownPolicy('account', 9, 61))
        self.assertEqual((self.destination.accounts(), self.destination.history(), self.destination.claim()), ([], [], None))
        imported = {row['name']: row for row in self.destination.targets()}
        self.assertEqual(set(imported), {name for _, name, _, _ in configs})
        for original_id, name, kind, _ in configs:
            row = imported[name]
            self.assertNotEqual(row['id'], original_id)
            self.assertEqual(row['kind'], kind)
            self.assertEqual(self.destination_vault.load(row['id']), self.source_vault.load(original_id))
        for folder in (self.source_vault.folder, self.destination_vault.folder):
            for blob in folder.glob('*.dpapi'):
                contents = blob.read_bytes()
                for value in sentinels:
                    self.assertNotIn(value.encode(), contents)
        for store in (self.source, self.destination):
            database = '\n'.join(store._db.iterdump())
            for value in sentinels:
                self.assertNotIn(value, database)

        back = self.root / '回程.json'
        transfer.export_settings(self.destination, self.destination_vault, back)
        self.assertEqual(json.loads(back.read_bytes()), document)
        history, accounts = self.source.history(), self.source.accounts()
        self.assertEqual(transfer.import_settings(self.source, self.source_vault, back),
                         transfer.ImportResult(0, len(configs), 0))
        self.assertEqual((self.source.history(), self.source.accounts()), (history, accounts))

    @ONLY_WINDOWS
    def test_imports_checked_in_ciphertext_generated_by_released_v211_into_new_dpapi(self):
        existing = MonitorSchedule('daily', '22:00', '06:00')
        self.destination.set_schedule(existing)
        self.destination.set_cooldown_policy(CooldownPolicy('account', 2, 3))
        self.file = self.root / '旧群.MT5CFG'
        self.file.write_bytes(LEGACY_211)
        self.assertEqual(self.import_file(PASSPHRASE), transfer.ImportResult(1, 0, 0))
        self.assertEqual(self.destination.defaults(), DEFAULTS)
        row, = self.destination.targets()
        self.assertEqual((row['name'], row['kind']), ('旧版测试群', 'qq'))
        self.assertEqual(self.destination_vault.load(row['id']), QQ)
        self.assertEqual((self.destination.accounts(), self.destination.history()), ([], []))
        self.assertEqual(self.file.read_bytes(), LEGACY_211)
        self.assertEqual(self.destination.schedule(), existing)
        self.assertEqual(self.destination.cooldown_policy(), CooldownPolicy('account', 2, 3))

    def test_new_config_imports_both_policies_while_v1_and_v2_preserve_local_intervals(self):
        night = MonitorSchedule('daily', '22:00', '06:00')
        self.source.set_schedule(night)
        policy = CooldownPolicy('account', 12, 120)
        self.source.set_cooldown_policy(policy)
        self.export()
        document = json.loads(self.file.read_bytes())
        self.assertEqual(document['schedule'], {'mode': 'daily', 'start': '22:00', 'end': '06:00'})
        self.assertEqual(self.import_file(), transfer.ImportResult(0, 0, 0))
        self.assertEqual(self.destination.schedule(), night)
        self.assertEqual(self.destination.cooldown_policy(), policy)
        self.file.write_text(json.dumps({**HEADER, 'defaults': DEFAULTS, 'targets': []}), encoding='utf8')
        self.import_file()
        self.assertEqual(self.destination.schedule(), night)
        self.assertEqual(self.destination.defaults(), DEFAULTS)
        self.assertEqual(self.destination.cooldown_policy(), policy)
        self.file.write_text(json.dumps({**HEADER, 'version': 2, 'targets': [], 'defaults': DEFAULTS,
                             'schedule': {'mode': 'all_day', 'start': '09:00', 'end': '18:00'}}), encoding='utf8')
        self.import_file()
        self.assertEqual(self.destination.schedule(), MonitorSchedule())
        self.assertEqual(self.destination.cooldown_policy(), policy)

    def test_invalid_v3_intervals_are_rejected_before_updating_targets_or_settings(self):
        self.destination.set_cooldown_policy(CooldownPolicy('account', 7, 60))
        original = self.snapshot()
        policy = CooldownPolicy().as_dict()
        document = {**HEADER, 'version': 3, 'schedule': {'mode': 'daily', 'start': '07:00', 'end': '09:00'},
                    'targets': [{'name': '不应写入', 'kind': 'qq', 'config': QQ}], 'defaults': DEFAULTS}
        for invalid in (None, {}, [], {**policy, 'scope': 'global'}, {**policy, 'spug_minutes': 1441},
                        {**policy, 'normal_minutes': 0}, {**policy, 'spug_minutes': '30'},
                        {**policy, 'normal_minutes': True}, {**policy, 'normal_minutes': 1.5}, {**policy, 'extra': 1}):
            with self.subTest(invalid=invalid):
                self.file.write_text(json.dumps({**document, 'cooldown_policy': invalid}), encoding='utf8')
                with self.assertRaisesRegex(transfer.TransferError, '告警间隔'):
                    self.import_file()
                self.assertEqual(self.snapshot(), original)

    def test_export_detects_interval_edits_without_replacing_existing_file(self):
        self.file.write_bytes(b'previous')
        policies = [CooldownPolicy(), CooldownPolicy('account', 7, 60)]
        with patch.object(self.source, 'cooldown_policy', side_effect=policies), self.assertRaisesRegex(transfer.TransferError, '告警间隔'):
            self.export()
        self.assertEqual(self.file.read_bytes(), b'previous')

    def test_invalid_v2_schedule_is_rejected_without_partial_updates(self):
        original = self.snapshot()
        for bad in (None, {}, {'mode': 'daily', 'start':'08:30', 'end':'08:30'},
                    {'mode': 'bad-value', 'start': '08:00', 'end': '09:00'},
                    {'mode': 'daily', 'start': '06:00', 'end': '24:00'},
                    {'mode': 'daily', 'start': 600, 'end': '21:30'},
                    {'mode': 'daily', 'start': '06:00', 'end': '21:30', 'location': 'bad-value'}):
            with self.subTest(bad=bad):
                self.file.write_text(json.dumps({**HEADER, 'version': 2, 'schedule': bad,
                                     'targets': [], 'defaults': DEFAULTS}), encoding='utf8')
                with self.assertRaisesRegex(transfer.TransferError, '时段') as caught:
                    self.import_file()
                self.assertNotIn('bad-value', str(caught.exception))
                self.assertEqual(self.snapshot(), original)

    def test_export_keeps_previous_file_if_schedule_changes_while_writing(self):
        self.file.write_bytes(b'previous configuration')
        with patch.object(self.source, 'schedule', side_effect=[MonitorSchedule(), MonitorSchedule('daily', '01:00', '08:00')]), self.assertRaisesRegex(transfer.TransferError, '时段'):
            self.export()
        self.assertEqual(self.file.read_bytes(), b'previous configuration')
        self.assertEqual(list(self.root.glob('.mt5settings-*')), [])

    def test_legacy_wrong_password_changed_header_tag_or_ciphertext_modify_nothing(self):
        self.file = self.root / '旧文件.mt5cfg'
        self.file.write_bytes(LEGACY_211)
        old = self.snapshot()
        with self.assertRaisesRegex(transfer.TransferError, '口令'):
            self.import_file(PASSPHRASE + '-wrong')
        for offset in (len(transfer._PREFIX), transfer._HEADER_BYTES - 1, transfer._HEADER_BYTES, len(LEGACY_211) - 1):
            with self.subTest(offset=offset):
                altered = bytearray(LEGACY_211)
                altered[offset] ^= 1
                self.file.write_bytes(altered)
                with self.assertRaisesRegex(transfer.TransferError, '损坏|更改'):
                    self.import_file(PASSPHRASE)
                self.assertEqual(self.snapshot(), old)

    def test_magic_version_size_and_extension_rejected_before_key_derivation(self):
        old = self.snapshot()
        self.file = self.root / '旧文件.mt5cfg'
        with patch.object(transfer, '_key', side_effect=AssertionError('应当先拒绝文件格式')):
            for blob in (b'', b'{"targets":[]}', transfer._MAGIC + b'\xff' + bytes(128), transfer._PREFIX,
                         transfer._PREFIX + bytes(transfer._SALT_BYTES + transfer._NONCE_BYTES + transfer._TAG_BYTES),
                         transfer._PREFIX + bytes(transfer._MAX_FILE - len(transfer._PREFIX) + 1)):
                with self.subTest(length=len(blob)):
                    self.file.write_bytes(blob)
                    with self.assertRaises(transfer.TransferError):
                        self.import_file(PASSPHRASE)
            with self.assertRaises(transfer.TransferError):
                transfer.import_settings(self.destination, self.destination_vault, self.root / 'live.sqlite3')
        self.assertEqual(self.snapshot(), old)

    def test_malformed_json_documents_never_partially_apply_or_expose_input(self):
        valid = {'name': '临时群', 'kind': 'qq', 'config': QQ}
        documents = [b'\xff', b'[', b'[]', b'{"targets":[],"defaults":{}}', LEGACY_211,
                     json.dumps({**HEADER, 'targets': [], 'defaults': DEFAULTS}).replace('"targets": []', '"targets": [], "targets": []').encode(),
                     {'format': 'bogus-sentinel', 'targets': [], 'defaults': DEFAULTS},
                     *({'version': version, 'targets': [], 'defaults': DEFAULTS} for version in ('1', None, 2, True, 1.0)),
                     {'targets': [], 'defaults': DEFAULTS, 'accounts': []}, {'targets': [], 'defaults': None},
                     {'targets': [], 'defaults': {**DEFAULTS, 'threshold': 'NaN'}},
                     {'targets': [], 'defaults': {**DEFAULTS, 'margin_threshold': 7}},
                     {'targets': [valid, {**valid, 'config': {}}], 'defaults': DEFAULTS},
                     {'targets': [valid, {**valid, 'kind': 'bogus-sentinel'}], 'defaults': DEFAULTS},
                     {'targets': [valid, {**valid, 'destinations': []}], 'defaults': DEFAULTS},
                     {'targets': [valid, {**valid, 'config': {**QQ, 'notes': 'bogus-sentinel'}}], 'defaults': DEFAULTS},
                     {'targets': [valid, {'name': '直发', 'kind': 'spug_xsend', 'config': {**SPUG, 'content': 'bogus-sentinel'}}], 'defaults': DEFAULTS},
                     {'targets': [valid, {'name': '直发', 'kind': 'spug_xsend', 'config': {**SPUG, 'channels': []}}], 'defaults': DEFAULTS},
                     {'targets': [valid, {'name': '直发', 'kind': 'spug_xsend', 'config': {**SPUG, 'targets': 'unexpected'}}], 'defaults': DEFAULTS},
                     {'targets': [valid, {**valid, 'config': {**QQ, 'app_id': float('nan')}}], 'defaults': DEFAULTS},
                     {'targets': [valid, {**valid, 'kind': 'smtp', 'config': {**SMTP, 'password': '\ud800'}}], 'defaults': DEFAULTS},
                     {'targets': [valid] * (transfer._MAX_TARGETS + 1), 'defaults': DEFAULTS}]
        old = self.snapshot()
        for index, document in enumerate(documents):
            with self.subTest(case=index):
                self.file.write_bytes(document if isinstance(document, bytes) else json.dumps({**HEADER, **document}).encode())
                with self.assertRaises(transfer.TransferError) as error:
                    self.import_file()
                for private in (PASSPHRASE, QQ['app_secret'], 'bogus-sentinel'):
                    self.assertNotIn(private, str(error.exception))
                self.assertEqual(self.snapshot(), old)

    def test_json_accepts_bom_and_stops_at_8_mib_without_using_legacy_crypto(self):
        with patch.object(transfer, '_key', side_effect=AssertionError('JSON 不可执行口令派生')):
            self.file = self.root / '配置.JSON'
            self.source.set_defaults(**DEFAULTS)
            self.export()
            plain = self.file.read_bytes()
            self.file.write_bytes(b'\xef\xbb\xbf' + plain)
            self.assertEqual(self.import_file(), transfer.ImportResult(0, 0, 0))
            self.assertEqual(self.destination.defaults(), DEFAULTS)
            self.file.write_bytes(plain + b' ' * (transfer._MAX_FILE + 1 - len(plain)))
            with self.assertRaisesRegex(transfer.TransferError, '8 MiB'):
                self.import_file()
        self.file.write_bytes(b'original')
        with patch.object(transfer, '_MAX_FILE', 16), self.assertRaisesRegex(transfer.TransferError, '上限'):
            self.export()
        self.assertEqual(self.file.read_bytes(), b'original')
        self.assertEqual(list(self.root.glob('.mt5settings-*')), [])

    def test_password_only_for_legacy_import_and_no_legacy_export(self):
        self.export()
        with self.assertRaisesRegex(transfer.TransferError, '明文'):
            self.import_file(PASSPHRASE)
        self.file = self.root / '旧版.mt5cfg'
        self.file.write_bytes(LEGACY_211)
        for password in ('short', ' ' * 12, 'a' * 257, '\ud800' * 10, None):
            with self.subTest(length=len(password) if password is not None else None), self.assertRaises(transfer.TransferError):
                self.import_file(password)
        with self.assertRaisesRegex(transfer.TransferError, '仅供导入'):
            self.export()
        self.assertEqual(self.file.read_bytes(), LEGACY_211)
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_unreadable_source_credential_or_export_write_failure_preserves_old_file(self):
        self.file.write_bytes(b'previous-json-sentinel')
        self.source.add_target('缺失的凭据', 'smtp', 'no-such-file')
        with self.assertRaisesRegex(transfer.TransferError, '凭据'):
            self.export()
        self.assertEqual(self.file.read_bytes(), b'previous-json-sentinel')
        self.source.remove_target('no-such-file')
        with patch.object(transfer.os, 'replace', side_effect=PermissionError('file in use')), self.assertRaises(OSError):
            self.export()
        self.assertEqual(self.file.read_bytes(), b'previous-json-sentinel')
        self.assertEqual(list(self.root.glob('*.tmp')), [])
        self.assertEqual(self.source.history(), [])

    def test_missing_import_file_leaves_existing_settings_unchanged(self):
        self.destination.set_defaults(**DEFAULTS)
        old = self.snapshot()
        with self.assertRaises(OSError):
            self.import_file()
        self.assertEqual(self.snapshot(), old)

    @ONLY_WINDOWS
    def test_conflicting_imports_rename_once_and_never_rebind_destinations(self):
        self.add('existing', 'Inbox', 'smtp', SMTP, destination=True)
        account = self.destination.add_account('已有账户', r'C:\Fake\terminal64.exe', '81000001', 'Synthetic', '5')
        self.destination.update_account(account, target_ids=['existing'])
        self.destination.sample(account, '81000001', 'Synthetic', 'USD', -5, 100)
        self.add('incoming', 'iNbOx', 'smtp', {**SMTP, 'recipient': 'new@example.invalid'})
        self.source.set_defaults(**DEFAULTS)
        self.export()
        old_vault = self.destination_vault.load('existing')
        old_account, old_history = self.destination.accounts(), self.destination.history()
        self.assertEqual(self.import_file(), transfer.ImportResult(1, 0, 1))
        rows = self.destination.targets()
        new = next(row for row in rows if row['id'] != 'existing')
        self.assertTrue(new['name'].startswith('iNbOx') and new['name'] != 'iNbOx')
        self.assertEqual(self.destination_vault.load(new['id'])['recipient'], 'new@example.invalid')
        self.assertEqual(self.destination_vault.load('existing'), old_vault)
        old = self.snapshot()
        self.assertEqual(self.import_file(), transfer.ImportResult(0, 1, 0))
        self.assertEqual(self.snapshot(), old)
        self.assertEqual((self.destination.accounts(), self.destination.history()), (old_account, old_history))
        self.assertEqual(self.destination.claim()['target_id'], 'existing')

    @ONLY_WINDOWS
    def test_import_spug_never_grants_phone_access_to_existing_account_even_on_name_collision(self):
        with_voice = {**SPUG, 'channels': ['voice']}
        self.add('voice', '值班提醒', 'spug_xsend', with_voice)
        self.export()
        self.add('old-voice', '值班提醒', 'spug_xsend', SPUG, destination=True)
        account = self.destination.add_account('已有账户', r'C:\Offline\terminal64.exe', '123456', 'Offline', '20')
        self.destination.update_account(account, target_ids=['old-voice'])
        self.assertEqual(self.import_file(), transfer.ImportResult(1, 0, 1))
        self.assertEqual(self.import_file(), transfer.ImportResult(0, 1, 0))
        added, = [row for row in self.destination.targets() if row['id'] != 'old-voice']
        self.assertEqual(self.destination_vault.load(added['id']), with_voice)
        self.assertEqual(self.destination.test_spug_targets(account_id=account), {'old-voice'})
        self.assertEqual((self.destination.history(), self.destination.claim()), ([], None))

    @ONLY_WINDOWS
    def test_mixed_old_and_direct_spug_import_roundtrips_without_activation_or_conversion(self):
        records = [{'name': '旧电话', 'kind': 'spug', 'config': OLD_TEMPLATE},
                   {'name': '本人 App', 'kind': 'spug_xsend', 'config': SPUG}]
        self.file.write_text(json.dumps({**HEADER, 'defaults': DEFAULTS, 'targets': records}), encoding='utf8')
        self.assertEqual(self.import_file(), transfer.ImportResult(2, 0, 0))
        self.assertEqual(self.import_file(), transfer.ImportResult(0, 2, 0))
        old, = [row for row in self.destination.targets() if row['kind'] == 'spug']
        self.assertEqual(self.destination_vault.load(old['id']), OLD_TEMPLATE)
        with self.assertRaises(ValueError):
            self.destination.queue_test(target_id=old['id'])
        self.assertIsNone(self.destination.claim())
        outbound = self.root / '再导出.json'
        transfer.export_settings(self.destination, self.destination_vault, outbound)
        self.assertCountEqual(json.loads(outbound.read_bytes())['targets'], records)

    @ONLY_WINDOWS
    def test_same_legacy_and_new_feishu_group_skips_but_different_signature_is_distinct(self):
        self.add('legacy', '群甲', 'feishu', FEISHU, destination=True)
        self.add('new', '群甲', 'webhook', {**FEISHU, 'protocol': 'auto'})
        self.export()
        self.assertEqual(self.import_file(), transfer.ImportResult(0, 1, 0))
        self.assertEqual(self.destination.targets(), [{'id': 'legacy', 'name': '群甲', 'kind': 'feishu'}])
        self.source_vault.save('new', 'webhook', {**FEISHU, 'secret': 'other-test-signature'})
        self.export()
        self.assertEqual(self.import_file(), transfer.ImportResult(1, 0, 1))
        self.assertEqual(self.import_file(), transfer.ImportResult(0, 1, 0))
        self.assertEqual(self.destination_vault.load('legacy'), FEISHU)

    @ONLY_WINDOWS
    def test_vault_failure_partway_removes_only_new_files_and_never_starts_database_import(self):
        self.add('a', 'A群', 'qq', QQ)
        self.add('b', 'B邮件', 'smtp', SMTP)
        self.add('existing', '原配置', 'feishu', FEISHU, destination=True)
        self.source.set_defaults(**DEFAULTS)
        self.export()
        old = self.snapshot()
        create = self.destination_vault.create
        created = []

        def fail_second(key, kind, config):
            if created:
                raise DeliveryError('测试模拟凭据写入失败')
            create(key, kind, config)
            created.append(key)

        with patch.object(self.destination_vault, 'create', side_effect=fail_second), patch.object(
                self.destination, 'import_notification_settings', side_effect=AssertionError('不可提前写库')):
            with self.assertRaises(DeliveryError):
                self.import_file()
        self.assertEqual(len(created), 1)
        self.assertEqual(self.snapshot(), old)

    @ONLY_WINDOWS
    def test_collision_with_unregistered_vault_file_fails_closed_without_replacement(self):
        self.add('a', '新群', 'qq', QQ)
        self.destination_vault.save('collision', 'smtp', SMTP)
        self.source.set_defaults(**DEFAULTS)
        self.export()
        old = self.snapshot()
        with patch.object(transfer, 'uuid4', return_value=SimpleNamespace(hex='collision')):
            with self.assertRaises((DeliveryError, OSError)):
                self.import_file()
        self.assertEqual(self.snapshot(), old)
        self.assertEqual(self.destination_vault.load('collision'), SMTP)

    @ONLY_WINDOWS
    def test_database_commit_failure_rolls_back_every_new_target_default_and_dpapi_blob(self):
        self.add('a', 'A群', 'qq', QQ)
        self.add('b', 'B邮件', 'smtp', SMTP)
        self.add('existing', '原群', 'qq', QQ, destination=True)
        self.source.set_defaults(**DEFAULTS)
        self.source.set_schedule(MonitorSchedule('daily', '20:15', '03:00'))
        self.source.set_cooldown_policy(CooldownPolicy('account', 10, 45))
        self.export()
        old = self.snapshot()
        self.destination._db.execute("""CREATE TRIGGER fail_transfer BEFORE INSERT ON meta
            WHEN NEW.key='cooldown_policy' BEGIN SELECT RAISE(ABORT, 'synthetic SQL write failure'); END""")
        with patch.object(self.destination_vault, 'create', wraps=self.destination_vault.create) as create:
            with self.assertRaises(sqlite3.IntegrityError):
                self.import_file()
            self.assertEqual(create.call_count, 2)
        self.assertEqual(self.snapshot(), old)
        self.destination._db.execute('DROP TRIGGER fail_transfer')
        self.assertEqual(self.import_file(), transfer.ImportResult(2, 0, 0))
        self.assertEqual(self.destination.cooldown_policy(), CooldownPolicy('account', 10, 45))


if __name__ == '__main__':
    unittest.main()
