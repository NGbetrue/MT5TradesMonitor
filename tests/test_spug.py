from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import ssl
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from monitor import notify, spug, spug_tls
from monitor.store import Store


TOKEN = 'SYNTHETIC-only-Credential'
URL = 'https://push.spug.cc/xsend/' + TOKEN
OLD_URL = URL.replace('/xsend/', '/send/')
CONFIG = {'token': TOKEN, 'channels': ['wx_mp', 'voice', 'mail', 'app']}
PRIVATE = 'private-test-marker'
DETAIL = 'MT5 账号：12345555\nMT5 服务器：Synthetic\n监控 VPS：VPS-PRIVATE\n浮亏：99.09 美元；' + PRIVATE
ACK = b'{"code":200,"msg":"ok","request_id":"synthetic-ack_ID"}'


class SpugTests(unittest.TestCase):
    def setUp(self):
        self.https = self.enterContext(patch.object(http.client, 'HTTPSConnection', autospec=True))
        self.connection = self.https.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = ACK
        for operation in ('socket.socket.connect', 'socket.getaddrinfo', 'socket.socket.connect_ex'):
            blocker = self.enterContext(patch(operation, side_effect=AssertionError('禁止使用真实服务')))
            self.addCleanup(blocker.assert_not_called)

    def send(self, channels=None, *, text=DETAIL, title='浮亏告警', **kwargs):
        config = CONFIG if channels is None else {'token': TOKEN, 'channels': channels}
        return notify.send('spug_xsend', config, text, title=title, **kwargs)

    def packets(self):
        return [json.loads(call.kwargs['body']) for call in self.connection.request.call_args_list]

    def test_accepts_only_explicit_channels_and_normalizes_bare_token_or_official_link(self):
        self.assertEqual(notify.validate('spug_xsend', {**CONFIG, 'token': URL.replace('push.spug.cc', 'PUSH.Spug.cc'),
                                                      'channels': list(reversed(CONFIG['channels']))}), CONFIG)
        self.assertEqual(notify.validate('spug_xsend', {**CONFIG, 'token': 'a.b~c-1_2'})['token'], 'a.b~c-1_2')
        for token in (OLD_URL, URL + '?targets=1', URL + '#', URL + '\r\n', URL + '/', URL.replace('https:', 'http:'),
                      URL.replace('.cc/', '.cc.invalid/'), URL.replace('.cc/', '.cc@other.invalid/'),
                      URL.replace('.cc/', '.cc:443/'), URL.replace('/xsend/', '/xsend/%2F'), '../abc', '.', '..', None, ''):
            with self.subTest(case='invalid-token'), self.assertRaises(notify.DeliveryError) as caught:
                notify.validate('spug_xsend', {**CONFIG, 'token': token})
            self.assertNotIn(TOKEN, str(caught.exception))
        for invalid in (None, (), ['app', 'app'], [''], [], ['default'], ['sms'], ['wx'], ['all'], ['app', 'sms'],
                        [1], {'voice'}, 'mail|app', ['voice', ['mail']]):
            with self.subTest(channels=invalid), self.assertRaises(notify.DeliveryError):
                notify.validate('spug_xsend', {**CONFIG, 'channels': invalid})
        for field in ('to', 'targets', 'phone', 'title', 'tags', 'channel', 'type', 'content', 'headers', 'times'):
            with self.subTest(field=field), self.assertRaises(notify.DeliveryError):
                notify.validate('spug_xsend', {**CONFIG, field: PRIVATE})
        self.https.assert_not_called()

    def test_legacy_spug_or_any_reserved_webhook_cannot_send_or_write_through_regular_validation(self):
        self.assertEqual(notify.normalize_config('spug', {'url': OLD_URL}), {'url': OLD_URL})
        with self.assertRaises(notify.DeliveryError):
            notify.normalize_config('spug', {'url': URL})
        with self.assertRaisesRegex(notify.DeliveryError, '停用'):
            notify.send('spug', {'url': OLD_URL}, '通知测试')
        for base in (URL, OLD_URL):
            segment = base.split('/')[-2]
            for path in (base, base + '?q=anything', base.replace(segment + '/', segment + '%2F'),
                         base.replace(segment + '/', '%25' + format(ord(segment[0]), 'x') + segment[1:] + '/'),
                         base.replace(segment, segment.upper()), base.replace('.cc/', '.cc:443/')):
                old_config = {'url': path, 'protocol': 'custom', 'template': '{"details":"{{text}}"}',
                              'secret': '', 'headers': {'Authorization': PRIVATE}}
                self.assertEqual(notify.normalize_config('webhook', old_config)['protocol'], 'custom')
                with self.subTest(case='reserved'), self.assertRaisesRegex(notify.DeliveryError, '新增 Spug 直发') as caught:
                    notify.send('webhook', old_config, DETAIL)
                self.assertNotIn(PRIVATE, str(caught.exception))
                self.assertNotIn(TOKEN, str(caught.exception))
        for ordinary in ('https://hooks.example.invalid/xsend/t', 'https://push.spug.cc/another-route/send'):
            self.assertEqual(notify.validate('webhook', {'url': ordinary})['protocol'], 'custom')
        self.https.assert_not_called()

    def test_scope_changes_revoke_but_aliases_different_channel_selections_share_destination_key(self):
        different = {**CONFIG, 'channels': ['mail']}
        self.assertTrue(notify.destination_changed('spug_xsend', CONFIG, different))
        self.assertTrue(notify.destination_changed('spug_xsend', CONFIG, {**CONFIG, 'token': TOKEN + '-2'}))
        normalized = notify.validate('spug_xsend', {**CONFIG, 'token': URL})
        self.assertFalse(notify.destination_changed('spug_xsend', CONFIG, normalized))
        self.assertEqual(notify._destination_key('spug_xsend', different), hashlib.sha256(URL.encode()).hexdigest())

    def test_all_allowed_titles_text_and_voice_separated_with_verified_tls_and_exact_path(self):
        for title in set(spug.TITLES.values()):
            self.https.reset_mock()
            gate = Mock(return_value='')
            actual = self.send(title=title, gate=gate)
            self.assertEqual(actual.groups, tuple(spug.XSendGroup(item, 'accepted', request_id='synthetic-ack_ID')
                                                  for item in ('text', 'voice')))
            gate.assert_called_once_with()
            self.assertEqual(self.packets(), [{'title': title, 'channel': 'wx_mp|mail|app', 'content': DETAIL},
                                              {'channel': 'voice', 'title': title}])
            for call in self.https.call_args_list:
                self.assertEqual(call.args, ('push.spug.cc',))
                self.assertEqual(call.kwargs['context'].verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(call.kwargs['context'].check_hostname)
                self.assertGreaterEqual(call.kwargs['context'].minimum_version, ssl.TLSVersion.TLSv1_2)
                self.assertTrue(0 < call.kwargs['timeout'] < 60)
            for call in self.connection.request.call_args_list:
                self.assertEqual(call.args, ('POST', '/xsend/' + TOKEN))
                self.assertEqual(call.kwargs['headers'], {'Content-Type': 'application/json; charset=utf-8'})
            self.assertEqual(self.connection.close.call_count, 2)

    def test_only_selected_group_and_channels_sent_once_no_default(self):
        for channels, group, channel in ((['voice'], 'voice', 'voice'), (['app'], 'text', 'app'),
                                          (['mail', 'wx_mp'], 'text', 'wx_mp|mail')):
            self.https.reset_mock()
            gate = Mock(side_effect=AssertionError('无第二组时不检查第二组'))
            actual = self.send(channels, gate=gate)
            self.assertEqual([row.group for row in actual.groups], [group])
            self.assertEqual(self.packets()[0]['channel'], channel)
            self.assertEqual('content' in self.packets()[0], group == 'text')
            self.assertNotIn('targets', self.packets()[0])
            self.connection.request.assert_called_once()
            gate.assert_not_called()

    def test_forbids_arbitrary_or_detailed_title_before_any_group_even_when_voice_not_selected(self):
        for title in (DETAIL, '浮亏告警 ' + DETAIL, '通知测试\n', '测试12345555', '', None):
            with self.subTest(), self.assertRaises(notify.DeliveryError):
                self.send(['app'], title=title)
        self.https.assert_not_called()

    def test_requires_integer_code_and_safe_request_id_never_persists_credential_echo(self):
        for raw in (b'{}', b'null', b'{"code":"200"}', b'{"code":false}', b'{"code":200,"request_id":42}',
                    b'{"code":200,"request_id":""}', b'{"code":200}', b'{"code":200,"request_id":"a b"}',
                    b'{"code":200,"code":200,"request_id":"x"}', b'raw response' * 2000, b'\xff',
                    json.dumps({'code': 200, 'request_id': 'echo-' + TOKEN.lower()}).encode()):
            self.response.read.return_value = raw
            with self.subTest(size=len(raw)):
                self.assertEqual(self.send(['app']).groups, (spug.XSendGroup('text', 'unknown', 'reply'),))

    def test_business_rejection_preserves_clean_request_number_and_known_diagnostic_only(self):
        for code, message, reason in ((413, '请添加 IP 白名单', 'ip'), (450, '余额不足', 'balance'), (429, '', 'rate'),
                                      (460, '未绑定此通道', 'binding'), (403, '', 'credentials'), (422, '', 'rejected')):
            self.response.read.return_value = json.dumps({'code': code, 'msg': message + URL + PRIVATE,
                                                         'request_id': 'synthetic-error-id'}).encode()
            actual = self.send(['app'])
            self.assertEqual(actual.groups, (spug.XSendGroup('text', 'failed', reason, 'synthetic-error-id'),))
            self.assertNotIn(PRIVATE, repr(actual))
            self.assertNotIn(TOKEN, repr(actual))

    def test_ambiguous_transport_or_explicit_rejection_never_follows_redirect_or_retries(self):
        for status, outcome in ((401, 'failed'), (403, 'failed'), (429, 'failed'), (202, 'unknown'),
                                (307, 'unknown'), (308, 'unknown'), (408, 'unknown'), (502, 'unknown')):
            self.https.reset_mock()
            self.response.status = status
            with self.subTest(status=status):
                row, = self.send(['voice']).groups
                self.assertEqual((row.group, row.status, row.request_id), ('voice', outcome, 'synthetic-ack_ID'))
                self.connection.request.assert_called_once()
                self.response.getheader.assert_not_called()
                self.https.assert_called_once()

    def test_preflight_certificate_and_connection_errors_send_no_data_and_lost_ack_not_retried(self):
        for error, reason in ((ssl.SSLCertVerificationError(PRIVATE), 'tls'), (TimeoutError(PRIVATE), 'connect')):
            self.connection.connect.side_effect = error
            self.assertEqual(self.send(['voice']).groups, (spug.XSendGroup('voice', 'failed', reason),))
            self.connection.request.assert_not_called()
        self.connection.connect.side_effect = None
        for method in (self.connection.request, self.connection.getresponse, self.response.read):
            self.https.reset_mock()
            method.side_effect = TimeoutError(PRIVATE)
            row, = self.send(['app']).groups
            self.assertEqual((row.status, row.request_id), ('unknown', ''))
            self.connection.request.assert_called_once()
            self.connection.close.assert_called_once()
            method.side_effect = None

    def test_tls_check_only_connects_to_verified_fixed_host_and_never_touches_http_or_credentials(self):
        with (patch.object(notify.Vault, 'load') as vault,
              patch.object(spug, 'validate_xsend') as validator,
              patch.object(spug, 'send_xsend') as sender):
            message = spug.check_tls()
        self.assertIn('已验证 push.spug.cc', message)
        self.assertIn('未发送通知', message)
        self.assertEqual(self.https.call_args.args, ('push.spug.cc',))
        context = self.https.call_args.kwargs['context']
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual([method[0] for method in self.connection.method_calls], ['connect', 'close'])
        for guarded in (vault, validator, sender):
            guarded.assert_not_called()

    def test_missing_windows_verifier_never_falls_back_or_exposes_an_import_error(self):
        with (patch.object(spug_tls.sys, 'platform', 'win32'), patch.dict(sys.modules, {'truststore': None}),
              patch.object(ssl, 'create_default_context') as fallback):
            with self.assertRaisesRegex(spug.SpugError, '安全连接组件不可用') as caught:
                spug.check_tls()
            self.assertNotIn('sys.modules', str(caught.exception))
            self.assertEqual(self.send(['voice']).groups, (spug.XSendGroup('voice', 'failed', 'tls_backend'),))
            fallback.assert_not_called()
            self.https.assert_not_called()

    def test_nonwindows_retains_stdlib_verified_tls_without_loading_truststore(self):
        with (patch.object(spug_tls.sys, 'platform', 'linux'), patch.dict(sys.modules, {'truststore': None}),
              patch.object(ssl, 'create_default_context', wraps=ssl.create_default_context) as standard):
            context = spug_tls.create_context()
        standard.assert_called_once_with()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_windows_hresult_and_openssl_failures_are_sanitized_for_both_selfcheck_and_real_posts(self):
        diagnostic = '\n'.join((TOKEN, URL, PRIVATE, 'CN=sensitive-certificate'))
        for code, reason in ((0x800B0101, 'tls_time'), (9, 'tls_time'), (10, 'tls_time'),
                             (-2146762481, 'tls_host'), (62, 'tls_host'), (0x800B0109, 'tls_chain'),
                             (0x800B010A, 'tls_chain'), (20, 'tls_chain'), (0x800B010C, 'tls_revoked'),
                             (23, 'tls_revoked'), (0x80092013, 'tls_revocation'), (999999, 'tls')):
            with self.subTest(code=code):
                self.https.reset_mock()
                error = ssl.SSLCertVerificationError(diagnostic)
                error.verify_code, error.verify_message = code, diagnostic
                self.connection.connect.side_effect = error
                with self.assertRaises(spug.SpugError) as caught:
                    spug.check_tls()
                self.assertEqual(str(caught.exception), 'Spug：' + spug.GROUP_REASONS[reason] + '。')
                self.assertEqual(self.send(['app']).groups, (spug.XSendGroup('text', 'failed', reason),))
                self.assertEqual(self.connection.close.call_count, 2)
                self.connection.request.assert_not_called()
                self.connection.getresponse.assert_not_called()

    def test_cryptapi_errors_and_noncertificate_handshake_have_fixed_local_diagnostics(self):
        native = OSError(PRIVATE)
        native.winerror = 0x800B010C
        for error, reason in ((native, 'tls_revoked'), (ssl.SSLError(PRIVATE), 'tls_handshake'),
                              (ValueError(PRIVATE + URL), 'tls_handshake'), (TimeoutError(PRIVATE), 'connect')):
            self.connection.connect.side_effect = error
            with self.assertRaises(spug.SpugError) as caught:
                spug.check_tls()
            self.assertIn(spug.GROUP_REASONS[reason], str(caught.exception))
            self.assertNotIn(PRIVATE, str(caught.exception))
            self.connection.request.assert_not_called()

    def test_two_failed_tls_groups_do_not_send_or_redial_and_store_only_safe_reasons(self):
        dispatcher, store, _, job = self.real_queue()
        error = ssl.SSLCertVerificationError(PRIVATE + URL)
        error.verify_code = 0x800B0109
        self.connection.connect.side_effect = error
        job_id, receipt = dispatcher._deliver(store, job)
        self.assertEqual(receipt.groups, tuple(spug.XSendGroup(group, 'failed', 'tls_chain') for group in ('text', 'voice')))
        store.finish(job_id, receipt)
        result = store.history()[0]['result']
        self.assertIn('证书链', result)
        self.assertIn('未自动重试', result)
        self.assertNotIn('已受理', result)
        self.assertNotIn(PRIVATE, result)
        self.assertNotIn(TOKEN, result)
        self.assertIsNone(store.claim(10**12))
        self.assertEqual(self.connection.connect.call_count, 2)
        self.connection.request.assert_not_called()

    def test_existing_store_legacy_job_even_if_forced_into_dispatcher_never_reads_or_posts(self):
        vault = Mock(spec=notify.Vault)
        dispatcher = notify.Dispatcher('unused', vault)
        store = Mock()
        store.target_details.return_value = {'id': 'old', 'kind': 'spug', 'credential_id': 'secret-location'}
        receipt = dispatcher._deliver(store, {'id': 1, 'credential_id': 'secret-location', 'target_id': 'old', 'kind': 'spug', 'text': DETAIL})
        self.assertIn('停用', receipt[1])
        self.assertNotIn(PRIVATE, receipt[1])
        store.authorized.assert_not_called()
        vault.load.assert_not_called()
        self.https.assert_not_called()

    def real_queue(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        store = self.enterContext(closing(Store(Path(folder) / 'live.db')))
        account = store.add_account('测试账户', r'C:\Units\Private\terminal64.exe', '12345555', 'Test-Broker', '20')
        store.add_target('已授权的直发', 'spug_xsend', 'direct')
        store.update_account(account, target_ids=['direct'])
        vault = Mock(spec=notify.Vault)
        vault.load.return_value = CONFIG
        dispatcher = notify.Dispatcher('unused', vault)
        store.sample(account, '12345555', 'Test-Broker', 'USD', '-99.09', now=100)
        return dispatcher, store, account, store.claim(100)

    def test_real_queue_partial_success_receipts_in_history_nonrepeating_and_no_raw_platform_text(self):
        dispatcher, store, account, job = self.real_queue()
        self.response.read.side_effect = [json.dumps({'code': 403, 'request_id': 'text-ref', 'msg': '余额 ' + TOKEN + PRIVATE}).encode(),
                                          b'{"code":200,"request_id":"voice-ref"}']
        store.rename_account(account, '已经改名')
        job_id, receipt = dispatcher._deliver(store, job)
        self.assertEqual(receipt.groups, (spug.XSendGroup('text', 'failed', 'balance', 'text-ref'),
                                          spug.XSendGroup('voice', 'accepted', request_id='voice-ref')))
        store.finish(job_id, receipt, now=100)
        text, voice = self.packets()
        for marker in ('99.09', '12345555', 'Test-Broker', '监控 VPS：'):
            self.assertIn(marker, text['content'])
        for marker in ('账户备注', '测试账户', '已经改名'):
            self.assertNotIn(marker, text['content'])
        self.assertEqual(voice, {'title': '浮亏告警', 'channel': 'voice'})
        result = store.history()[0]['result']
        for marker in ('text-ref', 'voice-ref', '余额'):
            self.assertIn(marker, result)
        dump = '\n'.join(store._db.iterdump())
        for marker in (PRIVATE, TOKEN):
            self.assertNotIn(marker, dump)
        self.assertIsNone(store.claim(10**12))
        self.assertEqual(self.https.call_count, 2)

    def test_new_manual_confirmation_after_provider_refusal_and_lost_receipt_is_independent(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = self.enterContext(closing(Store(Path(directory) / 'live.db')))
        store.add_target('合成直发', 'spug_xsend', 'configured')
        vault = Mock(spec=notify.Vault)
        vault.load.return_value = CONFIG
        sender = notify.Dispatcher('unused', vault)
        self.response.read.side_effect = [b'{"code":429,"request_id":"denied-first"}', TimeoutError(PRIVATE),
                                          b'{"code":200,"request_id":"text-second"}', b'{"code":200,"request_id":"voice-second"}']
        job_ids = []
        for states in (['failed', 'unknown'], ['accepted', 'accepted']):
            self.assertEqual(store.queue_test(target_id='configured', expected_spug={'configured'}), 1)
            job = store.claim()
            self.assertIsNotNone(job, '刚刚确认的新测试必须取得独立任务，不能被上次请求拦截。')
            job_ids.append(job['id'])
            result = sender._deliver(store, job)
            self.assertEqual([group.status for group in result[1].groups], states)
            store.finish(*result)
            self.assertIsNone(store.claim(), '不能因其中一组未获受理而自动再次发送。')
        self.assertNotEqual(*job_ids)
        packets = self.packets()
        self.assertEqual(len(packets), 4)
        self.assertEqual(packets[:2], packets[2:])
        self.assertEqual(packets[1], {'title': '通知测试', 'channel': 'voice'})
        self.assertNotIn('MT5 账号', packets[0]['content'])
        rows = store._db.execute('SELECT state,result FROM deliveries ORDER BY id').fetchall()
        self.assertEqual([row['state'] for row in rows], ['unknown', 'sent'])
        self.assertIn('文字组：失败', rows[0]['result'])
        self.assertIn('语音组：结果未知', rows[0]['result'])
        self.assertNotIn('平台已受理', rows[0]['result'])
        self.assertNotIn(PRIVATE, rows[0]['result'])
        self.assertIn('不代表送达', rows[1]['result'])

    def test_two_groups_recheck_route_and_shutdown_after_first_without_losing_first_receipt(self):
        for change, reason in (('route', 'revoked'), ('delete', 'revoked'), ('disable', 'revoked'),
                               ('stop', 'stopped'), ('db-error', 'verify')):
            with self.subTest(change=change):
                self.https.reset_mock()
                dispatcher, store, account, job = self.real_queue()
                def first_response(_):
                    if change == 'route':
                        store.update_account(account, target_ids=[])
                    elif change == 'delete':
                        store.remove_target('direct')
                    elif change == 'disable':
                        store.update_account(account, enabled=False)
                    elif change == 'stop':
                        dispatcher.close()
                    return ACK
                self.response.read.side_effect = first_response
                if change == 'db-error':
                    self.enterContext(patch.object(store, 'xsend_still_authorized', side_effect=sqlite3.OperationalError(PRIVATE)))
                receipt = dispatcher._deliver(store, job)
                self.assertEqual(receipt[1].groups, (spug.XSendGroup('text', 'accepted', request_id='synthetic-ack_ID'),
                                                     spug.XSendGroup('voice', 'skipped', reason)))
                store.finish(*receipt, now=100)
                self.assertIn('synthetic-ack_ID', store.history()[0]['result'])
                self.connection.request.assert_called_once()
                self.assertIsNone(store.claim(10**12))

    @unittest.skipUnless(os.name == 'nt', 'Windows 当前用户 DPAPI 专项')
    def test_personal_credential_dpapi_and_legacy_restore_are_distinct_no_overwrite_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = notify.Vault(folder)
            vault.create('direct', 'spug_xsend', {**CONFIG, 'token': URL})
            self.assertEqual(vault.load('direct'), CONFIG)
            vault.restore_legacy_spug('legacy', {'url': OLD_URL})
            self.assertEqual(vault.load('legacy'), {'url': OLD_URL})
            with self.assertRaisesRegex(notify.DeliveryError, '未覆盖'):
                vault.restore_legacy_spug('direct', {'url': OLD_URL})
            with self.assertRaisesRegex(notify.DeliveryError, '停用'):
                vault.save('legacy', 'spug', {'url': OLD_URL})
            files = list(Path(folder).iterdir())
            self.assertEqual(len(files), 2)
            self.assertTrue(all(file.suffix == '.dpapi' and TOKEN.encode() not in file.read_bytes() for file in files))


if __name__ == '__main__':
    unittest.main()
