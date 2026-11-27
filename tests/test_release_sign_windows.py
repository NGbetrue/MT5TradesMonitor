import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from cryptography.hazmat.primitives import serialization

from monitor import update_feed
from scripts import release_sign_windows as signer


@unittest.skipUnless(os.name == 'nt', '发布者签名保管需要 Windows DPAPI')
class WindowsSigningTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='mt5-publisher-test-'))).resolve()
        self.profile = self.root / 'local'
        self.profile.mkdir()
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.profile)))
        self.public = self.root / signer.PIN
        self.folder = self.profile / signer.PUBLISHER / signer.STORE

    def test_init_idempotent_and_reexports_only_matching_public_key(self):
        signer.initialize(self.public)
        self.assertEqual({path.name for path in self.folder.iterdir()}, {signer.PRIVATE, signer.PIN, signer.WRAPPED})
        before = {path.name: path.read_bytes() for path in self.folder.iterdir()}
        self.assertTrue(before[signer.PRIVATE].startswith(b'-----BEGIN ENCRYPTED PRIVATE KEY-----'))
        with self.assertRaises((TypeError, ValueError)):
            serialization.load_pem_private_key(before[signer.PRIVATE], None)
        self.assertEqual(before[signer.PIN].strip(), self.public.read_bytes().strip())
        with patch.object(signer.release_sign, 'keygen', side_effect=AssertionError('不允许换钥')):
            signer.initialize(self.public)
            self.public.unlink()
            signer.initialize(self.public)
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.folder.iterdir()})

    def test_reject_foreign_public_key_or_missing_store_without_rotation(self):
        foreign = (b'0' * 64) + b'\n'
        self.public.write_bytes(foreign)
        with self.assertRaises(ValueError):
            signer.initialize(self.public)
        self.assertFalse(self.folder.exists())
        self.public.unlink()
        signer.initialize(self.public)
        before = (self.folder / signer.PRIVATE).read_bytes()
        self.public.write_bytes(foreign)
        with self.assertRaises(ValueError):
            signer.initialize(self.public)
        self.assertEqual(self.public.read_bytes(), foreign)
        self.assertEqual((self.folder / signer.PRIVATE).read_bytes(), before)

    def test_reject_tampered_dpapi_and_hardlinks(self):
        signer.initialize(self.public)
        original = (self.folder / signer.WRAPPED).read_bytes()
        invalid = original[:-1] + bytes([original[-1] ^ 1])
        (self.folder / signer.WRAPPED).write_bytes(invalid)
        with self.assertRaises(ValueError):
            signer.initialize(self.public)
        self.assertEqual((self.folder / signer.WRAPPED).read_bytes(), invalid)
        (self.folder / signer.WRAPPED).write_bytes(original)
        other = self.root / 'hardlink'
        os.link(self.folder / signer.PRIVATE, other)
        with self.assertRaisesRegex(ValueError, '链接'):
            signer.initialize(self.public)
        other.unlink()

    def test_reject_an_unsecured_preexisting_custody_directory(self):
        self.folder.parent.mkdir()
        with self.assertRaisesRegex(ValueError, '访问控制'):
            signer.initialize(self.public)
        self.assertFalse(self.folder.exists())
        self.assertFalse(self.public.exists())

    def test_real_sign_and_portable_encrypted_backup(self):
        signer.initialize(self.public)
        version = '9.9.1'
        cache = self.root / 'cache'
        assets = cache / version
        assets.mkdir(parents=True)
        archive = assets / update_feed.archive_name(version)
        with ZipFile(archive, 'x') as bundle:
            bundle.writestr('MT5TradesMonitor/_internal/update-release.pub', self.public.read_bytes())
        signer.sign(archive, version)
        pin = bytes.fromhex(self.public.read_text('ascii').strip())
        with patch('monitor.update_trust.public_key_bytes', return_value=pin):
            release = update_feed.verify_cached(cache, '9.9.0', version)
        self.assertEqual(release.archive, archive)
        output = self.root / 'portable-backup.pem'
        password = secrets.token_urlsafe(32).encode('ascii')
        signer.backup(output, password)
        pem = output.read_bytes()
        self.assertTrue(pem.startswith(b'-----BEGIN ENCRYPTED PRIVATE KEY-----'))
        exported = serialization.load_pem_private_key(pem, password)
        self.assertEqual(exported.public_key().public_bytes_raw(), pin)
        with self.assertRaises(FileExistsError):
            signer.backup(output, password)
        with self.assertRaises(ValueError):
            signer.backup(self.folder / 'other.pem', password)
        with self.assertRaises(ValueError):
            signer.backup(self.root / 'weak.pem', b'short')
        with patch.object(signer, 'ROOT', self.root / 'source'), self.assertRaises(ValueError):
            signer.backup(self.root / 'source' / 'blocked.pem', password)
        self.assertFalse((self.root / 'weak.pem').exists())


if __name__ == '__main__':
    unittest.main()
