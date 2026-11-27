"""Windows-only loopback handshakes; temporary CA, no HTTP or machine trust changes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from monitor.spug_tls import create_context


HOST = 'local-spug-test.invalid'
OFFLINE_CHAIN_FLAGS = 0x00000004 | 0x00000100 | 0x00002000


def name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def certificate(subject, subject_key, issuer, issuer_key, start, end, *, ca):
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(subject_key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(start).not_valid_after(end)
               .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
               .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                            key_encipherment=not ca, data_encipherment=False, key_agreement=False,
                                            key_cert_sign=ca, crl_sign=ca, encipher_only=False, decipher_only=False), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(subject_key.public_key()), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False))
    if not ca:
        builder = (builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                   .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False))
    return builder.sign(issuer_key, hashes.SHA256())


@unittest.skipUnless(sys.platform == 'win32', '此套验证仅适用于 Windows 原生证书链策略')
class NativeSpugTLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        now = datetime.now(timezone.utc)
        root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        issuer = name('Ephemeral MT5 local TLS test CA')
        root = certificate(issuer, root_key, issuer, root_key, now - timedelta(days=15), now + timedelta(days=15), ca=True)
        cls.root_pem = root.public_bytes(serialization.Encoding.PEM)
        cls.server_contexts = {}
        cls.leaves = {}
        with tempfile.TemporaryDirectory() as folder:
            key_path = Path(folder) / 'server-key.pem'
            key_path.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
            for period, start, end in (('valid', -1, 2), ('expired', -8, -1), ('future', 1, 8)):
                leaf = certificate(name(HOST), leaf_key, issuer, root_key, now + timedelta(days=start),
                                   now + timedelta(days=end), ca=False)
                cls.leaves[period] = leaf.public_bytes(serialization.Encoding.DER)
                chain = Path(folder) / f'{period}.pem'
                chain.write_bytes(leaf.public_bytes(serialization.Encoding.PEM) + cls.root_pem)
                server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                server.minimum_version = ssl.TLSVersion.TLSv1_2
                server.load_cert_chain(chain, key_path)
                cls.server_contexts[period] = server

    def native_handshake(self, client, *, period='valid', hostname=HOST):
        """Restrict Windows to cached URLs, no root auto-update and no AIA; keep native policy checks intact."""
        from truststore import _windows as native

        real_get_chain = native.CertGetCertificateChain

        def offline_get_chain(engine, cert, clock, store, params, flags, reserved, chain):
            return real_get_chain(engine, cert, clock, store, params, flags | OFFLINE_CHAIN_FLAGS, reserved, chain)

        def serve(raw):
            with self.server_contexts[period].wrap_socket(raw, server_side=True) as secure:
                return secure.version()

        initiator, listener = socket.socketpair(socket.AF_INET)
        with initiator, listener, ThreadPoolExecutor(max_workers=1) as executor:
            for endpoint in (initiator, listener):
                self.assertEqual(endpoint.getpeername()[0], '127.0.0.1')
                endpoint.settimeout(5)
            peer_handshake = executor.submit(serve, listener)
            with patch.object(native, 'CertGetCertificateChain', side_effect=offline_get_chain) as native_check:
                try:
                    with client.wrap_socket(initiator, server_hostname=hostname) as secure:
                        self.assertEqual(secure.getpeercert(binary_form=True), self.leaves[period])
                        self.assertIn(secure.version(), ('TLSv1.2', 'TLSv1.3'))
                        self.assertEqual(secure.version(), peer_handshake.result(timeout=5))
                finally:
                    self.assertGreater(native_check.call_count, 0, '握手必须经过真实 Windows 证书链检查')

    def trusted_context(self):
        client = create_context()
        client.load_verify_locations(cadata=self.root_pem.decode('ascii'))
        return client

    def test_production_factory_is_native_client_requiring_certificate_hostname_and_tls12(self):
        import truststore
        context = create_context()
        self.assertIs(type(context), truststore.SSLContext)
        self.assertEqual(context.protocol, ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_trusting_ephemeral_root_succeeds_only_in_the_context_that_received_it(self):
        self.native_handshake(self.trusted_context())
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.native_handshake(create_context())

    def test_hostname_is_still_checked_with_a_trusted_chain(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.native_handshake(self.trusted_context(), hostname='other-local-spug-test.invalid')

    def test_expired_and_future_leaves_are_still_rejected_with_a_trusted_root(self):
        for period in ('expired', 'future'):
            with self.subTest(period=period), self.assertRaises(ssl.SSLCertVerificationError):
                self.native_handshake(self.trusted_context(), period=period)
