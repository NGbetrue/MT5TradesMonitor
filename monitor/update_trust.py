"""安装时固定的 Ed25519 发布公钥；绝不从更新源下载信任根。"""

import re
import sys
from pathlib import Path


def public_key_bytes():
    root = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[1]
    try:
        with (root / 'update-release.pub').open('rb') as public:
            encoded = public.read(68).strip()
            if not re.fullmatch(rb'[0-9a-f]{64}', encoded) or public.read(1):
                raise ValueError
        return bytes.fromhex(encoded.decode('ascii'))
    except (OSError, ValueError) as error:
        raise ValueError('未配置有效的更新签名公钥。请使用发布者提供的完整运行包。') from error
