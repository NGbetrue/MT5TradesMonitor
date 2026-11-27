import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from monitor import update_feed as feed
from monitor import update_trust
from scripts import release_sign


class ReleaseSigningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='mt5-offline-signing-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.private, self.public = self.root / 'fixture.pem', self.root / 'update-release.pub'
        self.password = b'local-test-passphrase'
        self.cache = self.root / 'cache'
        self.version = '2.10.1'
        self.directory = self.cache / self.version
        self.directory.mkdir(parents=True)
        self.archive = self.directory / feed.archive_name(self.version)
        self.pin_path = 'MT5TradesMonitor/_internal/update-release.pub'

    def bundle(self, pin=None, name=None):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('MT5TradesMonitor/README.txt', 'Temporary signing fixture; not an executable.')
            if pin is not None:
                archive.writestr(name or self.pin_path, pin)

    def keygen(self):
        release_sign.keygen(self.private, self.public, self.password)
        return self.public.read_bytes()

    def test_keygen_encrypts_and_only_emits_matching_public_hex(self):
        public = self.keygen()
        pem = self.private.read_bytes()
        self.assertTrue(pem.startswith(b'-----BEGIN ENCRYPTED PRIVATE KEY-----'))
        with self.assertRaises((TypeError, ValueError)):
            serialization.load_pem_private_key(pem, password=None)
        with self.assertRaises(ValueError):
            serialization.load_pem_private_key(pem, password=b'not-the-test-passphrase')
        key = serialization.load_pem_private_key(pem, password=self.password)
        self.assertIsInstance(key, Ed25519PrivateKey)
        self.assertEqual(public.strip(), key.public_key().public_bytes_raw().hex().encode('ascii'))

    def test_keygen_refuses_weak_password_existing_paths_and_project_private_keys(self):
        with self.assertRaises(ValueError):
            release_sign.keygen(self.private, self.public, b'short')
        with self.assertRaises(ValueError):
            release_sign.keygen(self.private, self.private, self.password)
        repo = self.root / 'mock-project'
        repo.mkdir()
        with patch.object(release_sign, 'ROOT', repo), self.assertRaises(ValueError):
            release_sign.keygen(repo / 'private.pem', self.public, self.password)
        self.assertFalse(self.public.exists())
        self.assertEqual(list(repo.iterdir()), [])
        self.public.write_bytes(b'pre-existing')
        with self.assertRaises(ValueError):
            self.keygen()
        self.assertFalse(self.private.exists())
        self.assertEqual(self.public.read_bytes(), b'pre-existing')
        self.public.unlink()
        self.private.write_bytes(b'pre-existing-private')
        with self.assertRaises(ValueError):
            self.keygen()
        self.assertFalse(self.public.exists())
        self.assertEqual(self.private.read_bytes(), b'pre-existing-private')

    def test_signed_assets_revalidate_through_frozen_clients_trust_reader(self):
        public = self.keygen()
        self.bundle(public)
        release_sign.sign(self.archive, self.version, self.private, self.password)
        self.assertEqual({path.name for path in self.directory.iterdir()},
                         {self.archive.name, feed.MANIFEST_NAME, feed.SIGNATURE_NAME})
        with (patch.object(update_trust.sys, 'frozen', True, create=True),
              patch.object(update_trust.sys, '_MEIPASS', str(self.root), create=True)):
            result = feed.verify_cached(self.cache, '2.9.0', self.version)
            self.assertEqual(result.archive, self.archive)
            self.assertEqual(result.size, self.archive.stat().st_size)
            self.assertEqual((self.directory / feed.SIGNATURE_NAME).stat().st_size, 64)

    def test_signing_requires_pin_matching_actual_private_key_and_correct_zip_path(self):
        self.keygen()
        other_pin = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex().encode('ascii')
        for pin, location in ((other_pin, self.pin_path), (None, None), (self.public.read_bytes(), 'update-release.pub')):
            with self.subTest(pinned=pin is not None, location=location):
                self.bundle(pin, location)
                with self.assertRaises(ValueError):
                    release_sign.sign(self.archive, self.version, self.private, self.password)
                self.assertEqual(list(self.directory.iterdir()), [self.archive])
        self.bundle(self.public.read_bytes())
        with self.assertRaises(ValueError):
            release_sign.sign(self.archive, '2.10.0', self.private, self.password)
        self.assertEqual(list(self.directory.iterdir()), [self.archive])

    def test_signing_refuses_incorrect_password_and_unencrypted_private_key(self):
        public = self.keygen()
        self.bundle(public)
        with self.assertRaises(ValueError):
            release_sign.sign(self.archive, self.version, self.private, b'incorrect-test-password')
        key = serialization.load_pem_private_key(self.private.read_bytes(), self.password)
        self.private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
        for password in (self.password, None, b''):
            with self.subTest(password_present=bool(password)), self.assertRaises((TypeError, ValueError)):
                release_sign.sign(self.archive, self.version, self.private, password)
            self.assertEqual(list(self.directory.iterdir()), [self.archive])

    def test_sign_never_overwrites_existing_or_partial_release_assets(self):
        self.bundle(self.keygen())
        manifest, signature = self.directory / feed.MANIFEST_NAME, self.directory / feed.SIGNATURE_NAME
        for found, sibling in ((signature, manifest), (manifest, signature)):
            found.write_bytes(b'already here')
            with self.assertRaises(ValueError):
                release_sign.sign(self.archive, self.version, self.private, self.password)
            self.assertEqual(found.read_bytes(), b'already here')
            self.assertFalse(sibling.exists())
            found.unlink()
        release_sign.sign(self.archive, self.version, self.private, self.password)
        before = manifest.read_bytes(), signature.read_bytes()
        with self.assertRaises(ValueError):
            release_sign.sign(self.archive, self.version, self.private, self.password)
        self.assertEqual((manifest.read_bytes(), signature.read_bytes()), before)


if __name__ == '__main__':
    unittest.main()
