import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from monitor import notify, webhook


FEISHU = 'https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-hook'
WECOM = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic-key'
CUSTOM = 'https://alerts.example.invalid:8443/events?api_key=synthetic-key'
AUTH = 'Bearer synthetic-authorization'
MESSAGE = '账户：测试专用\n浮亏 51.20 美元；"阈值"：50；字面字符：\\{{text}}'


def settings(url=CUSTOM, **changes):
    return {'url': url, **changes}


class WebhookValidationTests(unittest.TestCase):
    def test_auto_recognition_is_local_precise_and_normalization_idempotent(self):
        with patch('socket.getaddrinfo', side_effect=AssertionError('校验不得查询 DNS')):
            for url, protocol in ((FEISHU, 'feishu'), (WECOM, 'wecom'), (CUSTOM, 'custom'),
                                  (FEISHU.replace('open.feishu.cn', 'open.feishu.cn.other.invalid'), 'custom'),
                                  ('https://qyapi.weixin.qq.com/another-internal-api', 'custom')):
                with self.subTest(protocol=protocol):
                    config = notify.validate('webhook', settings(url, protocol='auto'))
                    self.assertEqual(config['protocol'], protocol)
                    self.assertEqual(webhook.detect_protocol(url), protocol)
                    self.assertEqual(config, notify.validate('webhook', config))
                    self.assertEqual(set(config), {'url', 'protocol', 'secret', 'template', 'headers'})

    def test_https_hosts_ports_encoded_resources_and_authorized_private_origins(self):
        for url, canonical in [('HTTPS://EXAMPLE.INVALID', 'https://example.invalid/'),
                               ('https://alerts-intranet/notify', 'https://alerts-intranet/notify'),
                               ('https://192.168.15.4:444/alerts', 'https://192.168.15.4:444/alerts'),
                               ('https://[2001:db8::3]:8443?a=1&b=%E6%B5%8B',
                                'https://[2001:db8::3]:8443/?a=1&b=%E6%B5%8B')]:
            with self.subTest(url=url):
                self.assertEqual(notify.validate('webhook', settings(url))['url'], canonical)

    def test_rejects_ambiguous_non_https_or_unescaped_urls_without_echoing_them(self):
        for url in ('http://example.invalid', 'file:///C:/private', 'C:\\private', '//example.invalid',
                    'https:////bad.invalid', ' https://example.invalid', 'https://private@example.invalid',
                    'https://name:private@example.invalid', 'https://example.invalid%2f@other.invalid/',
                    'https://example.invalid:0/a', 'https://example.invalid:65536', 'https://example.invalid:',
                    'https://example.invalid:00080', 'https://[broken', 'https://[v1.example]/',
                    'https://a.invalid\x00/b', 'https://a.invalid/\tpath', 'https://a.invalid/a b',
                    'https://a.invalid/x#', 'https://a.invalid/?key=synthetic-key#private',
                    'https://a.invalid/x%0d%0AHost', 'https://a.invalid/%00', 'https://a.invalid/%5Cprivate',
                    'https://a.invalid/a\\b', 'https://a.invalid/%', 'https://a.invalid//other.invalid',
                    'https://a.invalid/a/%2e%2e/b', 'https://2130706433/x', 'https://0x7f.0.0.1/',
                    'https://01.2.3.4/', 'https://foo..invalid/', 'https://a.invalid/%xx',
                    'https://a.invalid/\r\nHeaders', 'https://ｑ.invalid/', 'https://a.invalid/' + 'q' * 4096):
            with self.subTest(url_type=url[:20]), self.assertRaises(notify.DeliveryError) as error:
                notify.validate('webhook', settings(url))
            self.assertNotIn('synthetic-key', str(error.exception))
            self.assertNotIn('private', str(error.exception))

    def test_official_urls_cannot_choose_wrong_protocol_or_fall_back_with_bad_key(self):
        for config in (settings(FEISHU, protocol='custom'), settings(WECOM, protocol='feishu'),
                       settings(CUSTOM, protocol='wecom'), settings(WECOM.replace('?key=', '?token=')),
                       settings(WECOM + '&redirect=private'), settings(FEISHU + '?redirect=private'),
                       settings(WECOM.replace('.com/', '.com:444/')), settings(FEISHU + '/'),
                       settings(WECOM.split('=')[0] + '='), settings(WECOM.replace('/send?', '/send/?')),
                       settings(FEISHU.replace('/hook/', '/%68ook/')), settings(WECOM.replace('/send?', '/%73end?'))):
            with self.subTest(), self.assertRaises(notify.DeliveryError):
                notify.validate('webhook', config)

    def test_secrets_and_templates_cannot_be_misapplied_to_another_protocol(self):
        for config in (settings(WECOM, secret='synthetic-secret'), settings(CUSTOM, secret='synthetic-secret'),
                       settings(FEISHU, headers={'Authorization': AUTH}), settings(WECOM, template=webhook.DEFAULT_TEMPLATE),
                       settings(method='GET'), settings(protocol='smtp'), settings(protocol=['custom'])):
            with self.subTest(), self.assertRaises(notify.DeliveryError) as error:
                notify.validate('webhook', config)
            self.assertNotIn('synthetic', str(error.exception))

    def test_template_requires_valid_json_and_placeholders_only_in_string_values(self):
        for text in ('not private JSON', '{"x":{{text}}}', '{"{{text}}":"{{text}}"}', '{"a":1}',
                     '{"a":NaN,"v":"{{text}}"}', '{"a":1e999,"v":"{{text}}"}',
                     '{"a":"{{text}}","a":"{{text}}"}', '{"v":"\\udcff{{text}}"}',
                     '[' * 40 + '"{{text}}"' + ']' * 40, '"' + '{{text}}' * 17 + '"',
                     '"' + '字' * 3000 + '{{text}}"', {'non': 'string'}):
            with self.subTest(), self.assertRaises(notify.DeliveryError) as error:
                notify.validate('webhook', settings(template=text))
            self.assertNotIn('private', str(error.exception))

    def test_header_does_not_override_http_framing_routing_or_forwarding(self):
        for headers in ({'Host': 'other.invalid'}, {'Forwarded': 'x'}, {'X_FORWARDED_FOR': 'x'},
                        {'proxy-Authorization': 'x'}, {'cOnNection': 'upgrade'}, {'Transfer-Encoding': 'chunked'},
                        {'content-Length': '1'}, {'Content-Type': 'text/plain'}, {'X-HTTP-Method-Override': 'GET'},
                        {'X-Foo': 'synthetic\r\nX-Bar: x'}, {'X-Foo': 'a\x7f'}, {'X-Foo': ' leading'},
                        {'X-Foo:bar': 'x'}, {'Foo': 'x', 'foo': 'y'}, {'Authorization': 123},
                        {'X-Api-Key': 'x' * 4096}, {f'X-{index}': 'x' for index in range(17)}, 'not a dict'):
            with self.subTest(), self.assertRaises(notify.DeliveryError) as error:
                notify.validate('webhook', settings(headers=headers))
            self.assertNotIn('synthetic', str(error.exception))


class WebhookDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.https = self.enterContext(patch.object(webhook.http.client, 'HTTPSConnection', autospec=True))
        self.connection = self.https.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200

    def verify_body(self, path, expected, headers=None):
        args, kwargs = self.connection.request.call_args
        self.assertEqual(args, ('POST', path))
        self.assertEqual(kwargs['headers'], {'Content-Type': 'application/json; charset=utf-8', **(headers or {})})
        self.assertEqual(json.loads(kwargs['body'].decode('utf-8')), expected)
        self.assertIn('测试专用'.encode('utf-8'), kwargs['body'])

    def test_wecom_uses_official_envelope_key_and_zero_errcode(self):
        self.response.read.return_value = b'{"errcode":0,"errmsg":"ok"}'
        self.assertIsNone(notify.send('webhook', settings(WECOM), MESSAGE))
        self.verify_body('/cgi-bin/webhook/send?key=synthetic-key', {'msgtype': 'text', 'text': {'content': MESSAGE}})
        self.response.read.assert_called_once_with(32 * 1024 + 1)
        args, kwargs = self.https.call_args
        self.assertEqual(args, ('qyapi.weixin.qq.com',))
        self.assertEqual(kwargs['port'], 443)
        self.assertGreater(kwargs['timeout'], 0)
        self.assertLess(kwargs['timeout'], 60)
        self.assertTrue(kwargs['context'].check_hostname)
        self.assertEqual(kwargs['context'].verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(kwargs['context'].minimum_version, ssl.TLSVersion.TLSv1_2)
        self.connection.close.assert_called_once()

    def test_generic_default_accepts_any_2xx_without_inspecting_provider_reply(self):
        self.response.read.side_effect = AssertionError('不应读取或展示自定义地址的响应正文')
        for code in (200, 201, 202, 204, 299):
            with self.subTest(status=code):
                self.response.status = code
                notify.send('webhook', settings(), MESSAGE)
                self.verify_body('/events?api_key=synthetic-key', {'text': MESSAGE})
                self.assertEqual(self.https.call_args.args, ('alerts.example.invalid',))
                self.assertEqual(self.https.call_args.kwargs['port'], 8443)

    def test_nested_template_replaces_values_only_and_never_reparses_alert_text(self):
        template = {'items': [1, True, None, {'body': '前缀{{text}}后缀', 'static': '原样'}], 'body': '{{text}}'}
        headers = {'Authorization': AUTH, 'X-Token': 'synthetic-custom-header'}
        notify.send('webhook', settings(template=json.dumps(template), headers=headers), MESSAGE)
        self.verify_body('/events?api_key=synthetic-key', {'items': [1, True, None, {'body': '前缀' + MESSAGE + '后缀',
                         'static': '原样'}], 'body': MESSAGE}, headers)
        self.assertNotIn(AUTH.encode(), self.connection.request.call_args.kwargs['body'])

    def test_new_feishu_and_old_feishu_send_identical_signed_requests(self):
        self.response.read.return_value = b'{"code":0}'
        config = settings(FEISHU, secret='not-a-real-signature')
        with patch.object(webhook.time, 'time', return_value=1700000000):
            notify.send('feishu', config, MESSAGE)
            notify.send('webhook', {**config, 'protocol': 'auto'}, MESSAGE)
        self.assertEqual(self.connection.request.call_args_list[0], self.connection.request.call_args_list[1])
        self.verify_body('/open-apis/bot/v2/hook/synthetic-hook', {'msg_type': 'text', 'content': {'text': MESSAGE},
                         'timestamp': '1700000000', 'sign': 'sEhIKp+3YRY1HDvHjY/ZuWZC8ZSsSsXHW4L5NWRY9gU='})

    def test_official_robot_wrong_success_type_missing_ack_or_duplicate_keys_are_unknown(self):
        for config, raw, status in ((settings(WECOM), b'{"code":0}', 200), (settings(WECOM), b'{"errcode":false}', 200),
                                    (settings(WECOM), b'{"errcode":"0"}', 200), (settings(WECOM), b'{}', 200),
                                    (settings(WECOM), b'{"errcode":0,"errcode":1}', 200),
                                    (settings(WECOM), b'{"errcode":0}', 201), (settings(FEISHU), b'{"errcode":0}', 200),
                                    (settings(WECOM), b'\xff/private-data', 200), (settings(WECOM), b'1' * 32769, 200)):
            self.response.read.return_value = raw
            self.response.status = status
            with self.subTest(), self.assertRaisesRegex(notify.DeliveryError, '^投递结果未知：') as error:
                notify.send('webhook', config, MESSAGE)
            self.assertNotIn('private-data', str(error.exception))

    def test_wecom_definite_rejection_exposes_only_numeric_diagnostic(self):
        self.response.read.return_value = b'{"errcode":93000,"errmsg":"synthetic-key private-user private-server"}'
        with self.assertRaisesRegex(notify.DeliveryError, '企业微信.*93000') as error:
            notify.send('webhook', settings(WECOM), MESSAGE)
        self.assertNotIn('synthetic-key', str(error.exception))
        self.assertNotIn('private', str(error.exception))

    def test_redirect_is_never_followed_and_authorization_headers_never_go_to_another_host(self):
        self.response.status = 307
        self.response.getheader.side_effect = AssertionError('不应取重定向地址')
        with self.assertRaisesRegex(notify.DeliveryError, '^投递结果未知：.*拒绝跳转') as error:
            notify.send('webhook', settings(headers={'Authorization': AUTH}), MESSAGE)
        self.https.assert_called_once()
        self.connection.request.assert_called_once()
        self.response.read.assert_not_called()
        self.assertNotIn(AUTH, str(error.exception))

    def test_transient_no_confirmations_use_no_retry_marker_not_raw_response(self):
        for status in (408, 500, 502, 503, 504):
            self.response.status = status
            with self.subTest(status=status), self.assertRaisesRegex(notify.DeliveryError, '^投递结果未知：'):
                notify.send('webhook', settings(), MESSAGE)
        self.connection.getresponse.side_effect = http.client.RemoteDisconnected(AUTH)
        with self.assertRaisesRegex(notify.DeliveryError, '^投递结果未知：') as error:
            notify.send('webhook', settings(headers={'Authorization': AUTH}), MESSAGE)
        self.assertNotIn(AUTH, str(error.exception))
        self.response.read.assert_not_called()

    def test_pre_submit_certificate_failure_and_http_rejections_are_safe_and_distinct(self):
        self.connection.connect.side_effect = ssl.SSLCertVerificationError('private-server')
        with self.assertRaisesRegex(notify.DeliveryError, '证书校验失败') as error:
            notify.send('webhook', settings(headers={'Authorization': AUTH}), MESSAGE)
        self.connection.request.assert_not_called()
        self.assertNotIn('private-server', str(error.exception))
        self.connection.connect.side_effect = None
        for status in (401, 403, 404, 429):
            self.response.status = status
            with self.subTest(status=status), self.assertRaisesRegex(notify.DeliveryError, f'HTTP {status}') as error:
                notify.send('webhook', settings(), MESSAGE)
            self.assertFalse(str(error.exception).startswith('投递结果未知：'))

    def test_dispatcher_uses_only_the_authorized_id_and_keeps_remote_secrets_out_of_receipt(self):
        config = settings(headers={'Authorization': AUTH})
        vault, store = Mock(), Mock()
        vault.load.return_value = config
        store.authorized.return_value = False
        sender = notify.Dispatcher('unused', vault)
        job = {'id': 42, 'kind': 'webhook', 'target_id': 'only-this-target', 'text': MESSAGE}
        self.assertIsNone(sender._deliver(store, job))
        self.https.assert_not_called()
        store.authorized.return_value = True
        self.connection.getresponse.side_effect = TimeoutError('private-server ' + AUTH)
        record_id, reason = sender._deliver(store, job)
        self.assertEqual(record_id, 42)
        self.assertTrue(reason.startswith('投递结果未知：'))
        self.assertNotIn('private-server', reason)
        self.assertNotIn('synthetic', reason)
        self.assertEqual([call.args for call in vault.load.call_args_list], [('only-this-target',)] * 2)
        self.connection.request.assert_called_once()


@unittest.skipUnless(os.name == 'nt', 'Windows 当前用户 DPAPI 专项')
class WebhookVaultTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.vault = notify.Vault(self.directory)

    def test_url_headers_and_entire_template_only_in_dpapi_blob(self):
        config = settings(headers={'Authorization': AUTH}, template='{"recipient":"synthetic-group","text":"{{text}}"}')
        self.vault.create('webhook-1', 'webhook', config)
        self.assertEqual(self.vault.load('webhook-1'), notify.validate('webhook', config))
        files = list(self.directory.iterdir())
        self.assertEqual([path.suffix for path in files], ['.dpapi'])
        for private in [CUSTOM, AUTH, 'synthetic-key', 'synthetic-group', 'Authorization']:
            self.assertNotIn(private.encode(), files[0].read_bytes())

    def test_create_refuses_to_overwrite_even_a_non_credential_existing_file(self):
        self.vault.save('first', 'feishu', settings(FEISHU))
        existing, = self.directory.iterdir()
        for before in (existing.read_bytes(), b'unknown old file contents'):
            existing.write_bytes(before)
            with self.assertRaisesRegex(notify.DeliveryError, '未覆盖'):
                self.vault.create('first', 'webhook', settings(WECOM))
            self.assertEqual(existing.read_bytes(), before)
            self.assertEqual(list(self.directory.iterdir()), [existing])

    def test_concurrent_create_allows_exactly_one_target_to_win(self):
        barrier = threading.Barrier(2)

        def compete(url):
            barrier.wait(timeout=5)
            try:
                self.vault.create('same', 'webhook', settings(url))
                return url
            except notify.DeliveryError:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            winners = [url for url in pool.map(compete, (FEISHU, WECOM)) if url]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.vault.load('same')['url'], winners[0])
        self.assertEqual(len(list(self.directory.iterdir())), 1)


if __name__ == '__main__':
    unittest.main()
