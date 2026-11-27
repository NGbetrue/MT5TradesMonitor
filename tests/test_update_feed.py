import hashlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from monitor import update_feed as feed


class Reply(io.BytesIO):
    def __init__(self, url, body, *, headers=None, status=200):
        super().__init__(body)
        self.url, self.status = url, status
        self.headers = {'Content-Length': str(len(body))} if headers is None else headers

    def geturl(self):
        return self.url


def release(version, *, prerelease=False, draft=False, **extra):
    return dict(tag_name='v' + version, prerelease=prerelease, draft=draft, **extra)


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name) / '更新缓存'
        self.cancel = threading.Event()
        self.key = Ed25519PrivateKey.generate()
        self.public = self.enterContext(patch.object(feed, '_public_key', return_value=self.key.public_key().public_bytes_raw()))
        self.version = '2.10.0'
        self.current = '2.9.0'
        self.data = b'synthetic public runtime ZIP fixture' * 8000
        self.urls, self.calls = {}, []
        self.enterContext(patch.object(feed, '_open', side_effect=self.respond))
        self.prepare(self.version)

    def prepare(self, version, archive=None):
        self.base = f'{feed._ASSETS}v{version}/'
        self.archive_url = self.base + feed.archive_name(version)
        self.manifest_url, self.sig_url = self.base + feed.MANIFEST_NAME, self.base + feed.SIGNATURE_NAME
        blob = self.data if archive is None else archive
        self.set_raw(feed.manifest_bytes(version, len(blob), hashlib.sha256(blob).hexdigest()))
        self.urls[feed._LATEST] = json.dumps(release(version)).encode()
        self.urls[self.archive_url] = blob

    def set_raw(self, raw):
        self.urls[self.manifest_url] = raw
        self.urls[self.sig_url] = self.key.sign(raw)

    def respond(self, url):
        self.calls.append(url)
        if url not in self.urls:
            raise AssertionError('Unexpected test request: ' + url)
        value = self.urls[url]
        if isinstance(value, int):
            raise HTTPError(url, value, '', {}, io.BytesIO())
        if isinstance(value, Exception):
            raise value
        if isinstance(value, Reply):
            return value
        return Reply(url, value)

    def download(self, **kwargs):
        return feed.check_and_download(self.cache, self.current, self.cancel, **kwargs)

    def test_stable_download_and_independent_offline_revalidation(self):
        progress = []
        result = self.download(progress=lambda done, total: progress.append((done, total)))
        self.assertEqual(result.version, self.version)
        self.assertEqual(result.size, len(self.data))
        self.assertEqual(result.archive.read_bytes(), self.data)
        self.assertEqual(result.sha256, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(set(self.cache.iterdir()), {self.cache / self.version})
        self.assertEqual(progress[0], (0, len(self.data)))
        self.assertEqual(progress[-1], (len(self.data), len(self.data)))
        self.assertEqual(self.calls, [feed._LATEST, self.manifest_url, self.sig_url, self.archive_url])
        self.calls.clear()
        self.assertEqual(feed.verify_cached(self.cache, self.current, self.version), result)
        self.assertFalse(self.calls)

    def test_cached_bundle_reused_only_for_same_authenticated_content(self):
        result = self.download()
        self.calls.clear()
        self.assertEqual(self.download(), result)
        self.assertNotIn(self.archive_url, self.calls)
        self.prepare(self.version, b'different signed upload under same version')
        with self.assertRaisesRegex(feed.UpdateError, '同一发布版本'):
            self.download()
        self.assertEqual(result.archive.read_bytes(), self.data)

    def test_no_stable_release_is_not_confused_with_unreachable_repository(self):
        self.urls[feed._LATEST] = 404
        self.urls[feed._REPO_PROBE] = b'[]'
        self.assertIsNone(self.download())
        self.assertFalse(self.cache.exists())
        self.urls[feed._REPO_PROBE] = 404
        with self.assertRaises(feed.UpdateError):
            self.download()

    def test_current_and_older_releases_never_open_assets(self):
        for tag in ('2.1.0', self.current):
            with self.subTest(tag=tag):
                self.calls.clear()
                self.urls[feed._LATEST] = json.dumps(release(tag)).encode()
                self.assertIsNone(self.download())
                self.assertEqual(self.calls, [feed._LATEST])
        self.assertFalse(self.cache.exists())

    def test_pilot_chooses_highest_supported_non_draft_ignoring_remote_urls(self):
        releases = [release('2.8.1'), release('3.0.0', draft=True), release('preview'),
                    release(self.version, prerelease=True, assets=[{'browser_download_url': 'https://example.invalid/ignore'}]),
                    release('2.9.1')]
        self.urls[feed._PILOT] = json.dumps(releases).encode()
        result = self.download(channel='pilot')
        self.assertEqual(result.version, self.version)
        self.assertEqual(self.calls, [feed._PILOT, self.manifest_url, self.sig_url, self.archive_url])
        self.urls[feed._PILOT] = b'[]'
        self.assertIsNone(self.download(channel='pilot'))

    def test_invalid_release_info_is_reported_as_failure(self):
        for value in ({'tag_name': 'v2.10.0'}, release(self.version, prerelease=True),
                      release(self.version, draft=True), release('01.2.3'), 'not a release'):
            with self.subTest(release=value):
                self.urls[feed._LATEST] = json.dumps(value).encode()
                with self.assertRaises(feed.UpdateError):
                    self.download()
        with self.assertRaises(feed.UpdateError):
            self.download(channel='nightly')

    def test_missing_and_tampered_signatures_never_request_zip(self):
        for value in (404, b'', bytes(64), bytes(65), Ed25519PrivateKey.generate().sign(self.urls[self.manifest_url])):
            with self.subTest(value_length=value if isinstance(value, int) else len(value)):
                self.urls[self.sig_url] = value
                with self.assertRaises(feed.UpdateError):
                    self.download()
                self.assertNotIn(self.archive_url, self.calls)
                self.assertFalse(self.cache.exists())

    def test_unconfigured_key_does_not_trust_server_key(self):
        self.public.return_value = b''
        with self.assertRaisesRegex(feed.UpdateError, '公钥'):
            self.download()
        self.assertNotIn(self.archive_url, self.calls)

    def test_validate_exact_signed_manifest_fields_and_version_binding(self):
        base = json.loads(self.urls[self.manifest_url])
        for fields in ({'schema': True}, {'platform': 'win-x86'}, {'application': 'other'}, {'version': '0.9.0'},
                       {'filename': '../other.zip'}, {'size': True}, {'size': 0}, {'size': feed.MAX_ARCHIVE + 1},
                       {'url': self.archive_url}, {'sha256': 'x' * 64}):
            with self.subTest(fields=fields):
                self.set_raw(json.dumps({**base, **fields}).encode())
                with self.assertRaises(feed.UpdateError):
                    self.download()
        self.set_raw(json.dumps(base).encode().replace(b'{', b'{"schema":1,', 1))
        with self.assertRaises(feed.UpdateError):
            self.download()
        self.assertNotIn(self.archive_url, self.calls)

    def test_limit_metadata_and_require_valid_signature_over_exact_raw_bytes(self):
        self.urls[self.manifest_url] += b' '
        with self.assertRaisesRegex(feed.UpdateError, '签名'):
            self.download()
        self.urls[self.manifest_url] = Reply(self.manifest_url, b' ' * (feed._MAX_MANIFEST + 1), headers={})
        with self.assertRaises(feed.UpdateError):
            self.download()
        self.urls[feed._LATEST] = Reply(feed._LATEST, b'', headers={'Content-Length': str(feed._MAX_API + 1)})
        with self.assertRaises(feed.UpdateError):
            self.download()
        self.assertFalse(self.cache.exists())

    def test_truncated_oversized_changed_or_encoded_archive_never_committed(self):
        for blob, headers in ((self.data[:-1], {}), (self.data + b'!', {}), (b'a' * len(self.data), {}),
                              (self.data, {'Content-Length': '42'}), (self.data, {'Content-Encoding': 'gzip'})):
            with self.subTest(length=len(blob), headers=headers):
                self.urls[self.archive_url] = Reply(self.archive_url, blob, headers=headers)
                with self.assertRaises(feed.UpdateError):
                    self.download()
                self.assertEqual(list(self.cache.iterdir()), [])

    def test_cancel_before_network_and_midstream_without_staging_leak(self):
        self.cancel.set()
        with self.assertRaises(feed.UpdateCancelled):
            self.download()
        self.assertFalse(self.calls)
        self.cancel.clear()
        with self.assertRaises(feed.UpdateCancelled):
            self.download(progress=lambda done, total: self.cancel.set() if done else None)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_failed_higher_version_preserves_previous_package(self):
        prior = self.download()
        self.prepare('3.0.0')
        self.urls[self.archive_url] = 404
        with self.assertRaises(feed.UpdateError):
            self.download()
        self.assertEqual(list(self.cache.iterdir()), [prior.archive.parent])
        self.assertEqual(feed.verify_cached(self.cache, self.current, self.version), prior)

    def test_tamper_after_download_and_repair_using_authenticated_source(self):
        good = self.download()
        good.archive.write_bytes(b'q' * good.size)
        with self.assertRaisesRegex(feed.UpdateError, '校验'):
            feed.verify_cached(self.cache, self.current, self.version)
        self.assertEqual(self.download(), good)
        sig = good.archive.parent / feed.SIGNATURE_NAME
        sig.write_bytes(bytes(64))
        with self.assertRaisesRegex(feed.UpdateError, '签名'):
            feed.verify_cached(self.cache, self.current, self.version)

    def test_cache_path_and_unsupported_versions_never_allow_downgrade(self):
        for version in ('../2.9.0', 'v2.9.0', '2.09.0', '2.9', '2.9.0-beta', '2.9.0\n', '２.９.０', None):
            with self.subTest(version=version), self.assertRaises(feed.UpdateError):
                feed.archive_name(version)
        for version in (self.current, '0.1.0', '../unrelated'):
            with self.subTest(version=version), self.assertRaises(feed.UpdateError):
                feed.verify_cached(self.cache, self.current, version)
        self.cache.write_bytes(b'not a directory')
        with self.assertRaises(feed.UpdateError):
            self.download()

    def test_http_and_transport_errors_do_not_suggest_no_update(self):
        for failure in (403, 429, 503, URLError('offline')):
            with self.subTest(failure=type(failure)):
                self.urls[feed._LATEST] = failure
                with self.assertRaises(feed.UpdateError):
                    self.download()
        self.urls[feed._LATEST] = Reply('https://example.invalid/release', b'{}')
        with self.assertRaisesRegex(feed.UpdateError, '响应'):
            self.download()

    def test_redirects_only_allow_fixed_https_asset_hosts(self):
        handler = feed._GithubRedirect()
        good = 'https://release-assets.githubusercontent.com/path?sig=synthetic'
        self.assertEqual(handler.redirect_request(Request(self.archive_url), None, 302, '', {}, good).full_url, good)
        for target in ('http://objects.githubusercontent.com/path', 'https://objects.githubusercontent.com:8443/file',
                       'https://user@objects.githubusercontent.com/path', 'https://example.invalid/x', self.manifest_url,
                       good + '#fragment', 'https://objects.githubusercontent.com.example.invalid/path'):
            with self.subTest(target=target), self.assertRaises(feed.UpdateError):
                handler.redirect_request(Request(self.archive_url), None, 302, '', {}, target)
        with self.assertRaises(feed.UpdateError):
            handler.redirect_request(Request(feed._LATEST), None, 301, '', {}, good)

    def test_redirect_never_reads_response_body_and_caps_hops(self):
        handler = feed._GithubRedirect()
        handler.parent = Mock()
        good = 'https://release-assets.githubusercontent.com/path?sig=synthetic'
        old = Request(self.archive_url)
        old.timeout = 10
        redirect_body = Mock()
        handler.http_error_302(old, redirect_body, 302, '', {'Location': good})
        redirect_body.read.assert_not_called()
        redirect_body.close.assert_called_once()
        following = handler.parent.open.call_args.args[0]
        self.assertEqual(following.full_url, good)
        self.assertEqual(following._update_redirects, 1)
        old._update_redirects = handler.max_redirections
        with self.assertRaisesRegex(feed.UpdateError, '次数'):
            handler.http_error_307(old, redirect_body, 307, '', {'Location': good})


if __name__ == '__main__':
    unittest.main()
