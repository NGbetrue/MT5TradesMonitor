import io
import socket
import ssl
import sys
import unittest
from http.client import HTTPSConnection
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from monitor import update_feed as feed


ASSETS = f'{feed._ASSETS}v2.10.1/'
CDN = 'https://release-assets.githubusercontent.com/assets/package?sig=test-only-private-query'


def reply(url, code=200, headers=None):
    result = addinfourl(io.BytesIO(b''), headers or {}, url, code)
    result.msg = 'Found' if code == 302 else 'OK'
    return result


class UpdateTransportTests(unittest.TestCase):
    def test_secure_context_applies_to_api_files_and_redirects_through_configured_proxy(self):
        self.enterContext(patch('urllib.request.getproxies', return_value={'https': 'http://proxy.example:8080'}))
        self.enterContext(patch('urllib.request.proxy_bypass', return_value=False))
        calls = []

        def open_connection(handler, connection, req, *, context, **kwargs):
            self.assertIs(connection, HTTPSConnection)
            self.assertEqual(req.host, 'proxy.example:8080')
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
            if sys.platform == 'win32':
                import truststore
                self.assertIsInstance(context, truststore.SSLContext)
            calls.append((req.full_url, context))
            if req.full_url.startswith(ASSETS):
                return reply(req.full_url, 302, {'Location': CDN})
            return reply(req.full_url)

        with patch.object(HTTPSHandler, 'do_open', autospec=True, side_effect=open_connection):
            for url in (feed._LATEST, feed._PILOT, feed._REPO_PROBE):
                with self.subTest(url=url):
                    calls.clear()
                    feed._small(url, 512, None)
                    self.assertEqual([requested for requested, _ in calls], [url])
            for name in (feed.MANIFEST_NAME, feed.SIGNATURE_NAME, feed.archive_name('2.10.1')):
                url = ASSETS + name
                with self.subTest(file=name):
                    calls.clear()
                    feed._small(url, 512, None)
                    self.assertEqual([requested for requested, _ in calls], [url, CDN])
                    self.assertIs(calls[1][1], calls[0][1])

    def test_invalid_redirect_stops_before_second_request(self):
        url = ASSETS + feed.MANIFEST_NAME
        with patch.object(HTTPSHandler, 'do_open', return_value=reply(
                url, 302, {'Location': 'https://invalid.example/?private=do-not-display'})) as transport:
            with self.assertRaisesRegex(feed.UpdateError, '跳转') as failure:
                feed._small(url, 512, None)
        self.assertEqual(transport.call_count, 1)
        self.assertNotIn('do-not-display', str(failure.exception))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 原生证书组件')
    def test_missing_windows_backend_aborts_before_transport(self):
        with (patch.dict(sys.modules, {'truststore': None}), patch.object(HTTPSHandler, 'do_open') as connect,
              self.assertRaisesRegex(feed.UpdateError, '组件') as failure):
            feed._small(feed._LATEST, 512, None)
        connect.assert_not_called()
        self.assertNotIn('truststore', str(failure.exception))

    def test_certificate_failure_after_redirect_shows_original_stage_and_safe_reason(self):
        for name, stage, code, reason in (
            (feed.MANIFEST_NAME, '清单', 0x800B010A, '证书链'),
            (feed.SIGNATURE_NAME, '签名', 0x800B010F, '域名'),
            (feed.archive_name('2.10.1'), '安装包|更新包', 0x800B0101, '过期'),
        ):
            url = ASSETS + name
            rejection = ssl.SSLCertVerificationError(1, CDN)
            rejection.verify_code = code
            with (self.subTest(file=name), patch.object(HTTPSHandler, 'do_open', side_effect=[
                    reply(url, 302, {'Location': CDN}), URLError(rejection)]) as connect,
                  self.assertRaises(feed.UpdateError) as failure):
                feed._small(url, 512, None)
            self.assertEqual(connect.call_count, 2)
            message = str(failure.exception)
            self.assertRegex(message, stage)
            self.assertIn(reason, message)
            self.assertNotIn('private-query', message)
            self.assertNotIn('push.spug.cc', message)

    def test_dns_failure_and_timeout_keep_distinct_reasons_without_private_details(self):
        private = 'proxy-user:proxy-secret@example.invalid'
        for error, reason in ((URLError(socket.gaierror(-2, private)), 'DNS|解析'),
                              (TimeoutError(private), '超时')):
            with (self.subTest(reason=reason), patch.object(HTTPSHandler, 'do_open', side_effect=error) as connect,
                  self.assertRaises(feed.UpdateError) as failure):
                feed._small(feed._LATEST, 512, None)
            connect.assert_called_once()
            self.assertRegex(str(failure.exception), reason)
            self.assertNotIn('proxy-secret', str(failure.exception))
