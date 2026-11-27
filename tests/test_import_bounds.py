import errno
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InternalError, UnsupportedAlgorithm

from monitor import transfer
from monitor.notify import Vault
from monitor.store import Store


HEADER = {'format': 'MT5TradesMonitor.settings', 'version': 1}
DEFAULTS = {'threshold': '77.50', 'margin_threshold': '123.45'}
SENTINEL = 'synthetic-only-no-log-sentinel'


def webhook_row(index):
    quoted = ',{}[]\\"\\\\' * 8
    template = json.dumps({'message': '{{text}}', 'static': quoted}, ensure_ascii=False)
    headers = {f'X-Dummy-{number}': f'{SENTINEL}-{number}' for number in range(16)}
    return {'name': f'合成目标 {index}', 'kind': 'webhook', 'config': {'url': f'https://example.invalid/test/{index}',
            'template': template, 'headers': headers, 'secret': '', 'protocol': 'custom'}}


class ImportBoundsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / 'incoming.json'
        self.store = Store(self.root / 'live.sqlite3')
        self.addCleanup(self.store.close)
        self.vault = Vault(self.root / 'vault')
        self.enterContext(patch.object(socket, 'getaddrinfo', side_effect=AssertionError('导入不应解析外部地址')))
        self.enterContext(patch.object(socket, 'create_connection', side_effect=AssertionError('导入不应连接外部服务')))

    def input(self, rows):
        content = {**HEADER, 'defaults': DEFAULTS, 'targets': rows}
        self.file.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8-sig')

    def read(self, password=None):
        return transfer.import_settings(self.store, self.vault, self.file, password)

    def snapshot(self):
        return (self.store.defaults(), self.store.targets(), self.store.accounts(), self.store.history(),
                {path.name: path.read_bytes() for path in self.vault.folder.glob('*')})

    @unittest.skipUnless(os.name == 'nt', '实际 DPAPI 往返需要 Windows')
    def test_valid_512_full_webhook_rows_with_escaped_punctuation_and_bom_at_8_mib(self):
        rows = [webhook_row(index) for index in range(512)]
        self.input(rows)
        with self.file.open('ab') as output:
            output.write(b' ' * (8 * 1024 * 1024 - output.tell()))
        self.assertEqual(self.file.stat().st_size, 8 * 1024 * 1024)
        self.assertEqual(self.read(), transfer.ImportResult(512, 0, 0))
        registry = self.store.targets()
        self.assertEqual(len(registry), 512)
        self.assertEqual(len(list(self.vault.folder.glob('*.dpapi'))), 512)
        by_name = {row['name']: row for row in registry}
        self.assertEqual(self.vault.load(by_name['合成目标 511']['id']), rows[-1]['config'])
        self.assertEqual((self.store.defaults(), self.store.accounts(), self.store.history()), (DEFAULTS, [], []))
        self.assertEqual(self.read(), transfer.ImportResult(0, 512, 0))

    def test_preflight_refuses_depth_wide_or_dense_containers_and_huge_string_before_json(self):
        before = self.snapshot()
        def array(item, count):
            return b'[' + b','.join([item] * count) + b']'
        inner = array(b'0', 256)
        prefix = b'{"sensitive":"' + SENTINEL.encode() + b'","targets":'
        for bad, reason in ((b'[' * 40 + b'0' + b']' * 40, '嵌套'),
                            (array(b'{}', 513), '512'),
                            (b'{' + b','.join((f'"k{i}":0'.encode() for i in range(33))) + b'}', '字段'),
                            (array(inner, 280), '过多'),
                            (b'"' + b'a' * 70000 + b'"', '文本'), (b'[{]', '括号')):
            self.file.write_bytes(prefix + bad + b'}')
            with self.subTest(reason=reason), patch.object(transfer.json, 'loads', side_effect=AssertionError('已经超过预检限额')):
                with self.assertRaisesRegex(transfer.TransferError, reason) as error:
                    self.read()
                self.assertNotIn(SENTINEL, str(error.exception))
        self.assertEqual(self.snapshot(), before)
        self.input([])
        self.assertEqual(self.read(), transfer.ImportResult(0, 0, 0))
        self.assertEqual(self.store.defaults(), DEFAULTS)

    def test_data_like_delimiters_odd_even_escapes_and_unicode_quotes_do_not_change_depth(self):
        template = json.dumps({'message': '{{text}}', 'metadata': ['末尾反斜线\\', '\\"[][]',
                              '\\\\\\"{,}', '""', '\\', ',', ':', '\\u0022', '标点：［］，{}' * 250]}, ensure_ascii=False)
        row = webhook_row(0)
        row['config']['template'] = template
        self.input([row])
        with patch.object(self.vault, 'create') as staged:
            self.assertEqual(self.read(), transfer.ImportResult(1, 0, 0))
        self.assertEqual(staged.call_args.args[2]['template'], template)
        self.assertEqual(self.store.history(), [])

    def test_bad_file_guidance_names_supported_formats_without_echoing_content(self):
        before = self.snapshot()
        for raw in (f'broken: {{"token":"{SENTINEL}"', '{"key":"' + SENTINEL, '[' + SENTINEL + '}',
                    json.dumps({'secret-field': SENTINEL}), 'not-json: ' + SENTINEL):
            self.file.write_text(raw, encoding='utf-8')
            with self.assertRaises(transfer.TransferError) as error:
                self.read()
            for format_name in ('JSON', '.mt5cfg'):
                self.assertIn(format_name, str(error.exception))
            self.assertNotIn(SENTINEL, str(error.exception))
        self.assertEqual(self.snapshot(), before)

    def test_json_inside_webhook_template_is_bounded_before_its_decoder_builds_containers(self):
        row = webhook_row(0)
        row['config']['template'] = '{"message":"{{text}}","note":"' + SENTINEL + '","nested":' + '['*80 + '0' + ']'*80 + '}'
        self.input([row])
        with patch.object(transfer, 'normalize_config', side_effect=AssertionError('无效的嵌套报文不能进入渠道解析器')):
            with self.assertRaisesRegex(transfer.TransferError, '嵌套') as error:
                self.read()
        self.assertNotIn(SENTINEL, str(error.exception))
        self.assertFalse(self.vault.folder.exists())

    def test_invalid_old_file_and_crypto_backend_shortages_give_redacted_actionable_diagnostics(self):
        before = self.snapshot()
        self.file = self.root / 'old.mt5cfg'
        self.file.write_bytes(transfer._PREFIX + bytes(transfer._SALT_BYTES + transfer._NONCE_BYTES + transfer._TAG_BYTES + 2))
        for failure, phrase in ((MemoryError(SENTINEL), '关闭其他程序'), (ValueError(SENTINEL), '重新|重试'),
                                (InternalError(SENTINEL, []), '内存|组件'),
                                (UnsupportedAlgorithm(SENTINEL), '加密组件'), (OSError(errno.ENOMEM, SENTINEL), '内存')):
            with self.subTest(exception=type(failure).__name__), patch.object(transfer, '_key', side_effect=failure):
                with self.assertRaisesRegex(transfer.TransferError, phrase) as error:
                    self.read('unit-test-synthetic-password')
                self.assertNotIn(SENTINEL, str(error.exception))
        self.assertEqual(self.snapshot(), before)
        self.file = self.root / 'retry.json'
        self.input([])
        self.assertEqual(self.read(), transfer.ImportResult(0, 0, 0))

    @unittest.skipUnless(os.name == 'nt', '实际 DPAPI 回滚需要 Windows')
    def test_resource_failure_during_staging_rolls_back_new_blob_and_retry_succeeds(self):
        self.store.set_defaults('28', None)
        self.input([webhook_row(1), webhook_row(2)])
        before = self.snapshot()
        created = []
        real_create = self.vault.create

        def fail_second(key, kind, config):
            if created:
                raise MemoryError(SENTINEL)
            real_create(key, kind, config)
            created.append(key)

        with patch.object(self.vault, 'create', side_effect=fail_second):
            with self.assertRaisesRegex(transfer.TransferError, '内存不足') as error:
                self.read()
        self.assertEqual(len(created), 1)
        self.assertNotIn(SENTINEL, str(error.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.read(), transfer.ImportResult(2, 0, 0))

    def test_decoder_resource_shortage_and_missing_file_do_not_poison_next_import(self):
        self.input([])
        unchanged = self.snapshot()
        with patch.object(transfer.json, 'loads', side_effect=MemoryError(SENTINEL)):
            with self.assertRaisesRegex(transfer.TransferError, '内存') as error:
                self.read()
        self.assertNotIn(SENTINEL, str(error.exception))
        self.assertEqual(self.snapshot(), unchanged)
        self.file.unlink()
        with self.assertRaises(FileNotFoundError):
            self.read()
        self.input([])
        self.assertEqual(self.read(), transfer.ImportResult(0, 0, 0))


if __name__ == '__main__':
    unittest.main()
