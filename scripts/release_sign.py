"""离线生成发布密钥 / 签名完整运行包。此工具不连接网络。"""

import argparse
import getpass
import hashlib
import os
from pathlib import Path
import sys
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from monitor.update_feed import MANIFEST_NAME, SIGNATURE_NAME, archive_name, manifest_bytes


def keygen(private, public, password):
    private, public = Path(private).resolve(), Path(public).resolve()
    if private.is_relative_to(ROOT) or private == public or private.exists() or public.exists():
        raise ValueError('请将私钥保存在仓库以外；私钥与公钥均须使用不同的新文件名。')
    if len(password) < 12:
        raise ValueError('请使用至少 12 字节的私钥口令。')
    key = Ed25519PrivateKey.generate()
    with open(private, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
        output.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password)))
    with public.open('x', encoding='ascii') as output:
        output.write(key.public_key().public_bytes_raw().hex() + '\n')


def sign(archive, version, private, password):
    if not isinstance(password, bytes) or not password:
        raise ValueError('仅允许使用有口令保护的 Ed25519 私钥。')
    archive = Path(archive)
    if archive.name != archive_name(version):
        raise ValueError('ZIP 文件名与版本不一致。')
    key = serialization.load_pem_private_key(Path(private).read_bytes(), password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('签名密钥必须是 Ed25519。')
    pin = key.public_key().public_bytes_raw().hex().encode('ascii')
    with archive.open('rb') as source:
        with zipfile.ZipFile(source) as bundle:
            pinned = [item for item in bundle.infolist() if item.filename.replace('\\', '/') ==
                      'MT5TradesMonitor/_internal/update-release.pub']
            if len(pinned) != 1 or pinned[0].file_size > 68 or bundle.read(pinned[0]).strip() != pin:
                raise ValueError('包内公钥与签名私钥不匹配；请使用正确的公钥重新打包。')
        source.seek(0)
        size = os.fstat(source.fileno()).st_size
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    manifest = manifest_bytes(version, size, digest)
    signature = key.sign(manifest)
    destination, signature_path = archive.parent / MANIFEST_NAME, archive.parent / SIGNATURE_NAME
    if destination.exists() or signature_path.exists():
        raise ValueError('同目录已有签名资产。请在新的发布目录签名，不覆盖已有版本。')
    with signature_path.open('xb') as output:
        output.write(signature)
    with destination.open('xb') as output:
        output.write(manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest='command')
    generate = commands.add_parser('keygen')
    generate.add_argument('--private', type=Path, required=True)
    generate.add_argument('--public', type=Path, required=True)
    signing = commands.add_parser('sign')
    signing.add_argument('--version', required=True)
    signing.add_argument('--archive', type=Path, required=True)
    signing.add_argument('--private', type=Path, required=True)
    args = parser.parse_args()
    try:
        password = getpass.getpass('签名私钥口令：').encode('utf-8')
        if args.command == 'keygen':
            if password != getpass.getpass('再次输入口令：').encode('utf-8'):
                raise ValueError('两次口令不一致。')
            keygen(args.private, args.public, password)
        else:
            sign(args.archive, args.version, args.private, password)
    except (OSError, ValueError, TypeError, zipfile.BadZipFile) as error:
        parser.exit(1, f'未完成：{error}\n')
    print('已完成，仅写入本地文件。')


if __name__ == '__main__':
    main()
