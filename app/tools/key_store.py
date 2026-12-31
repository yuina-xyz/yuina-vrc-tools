"""開発版の署名の鍵を、この PC に保存する(doc_v2/build/06_update_feed.md §1)。

Windows の DPAPI で暗号化するので、ファイルを写しても、別の PC や別の利用者では開けない。
同じ利用者で動くプログラムからは開ける。通常版の鍵(k1・k2)はここに置かない。
"""

from __future__ import annotations

import os
from pathlib import Path

NOTE = "Yuina VRC tools dev signing key"
UI_FORBIDDEN = 1                     # CRYPTPROTECT_UI_FORBIDDEN


class KeyStoreError(Exception):
    pass


def folder() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "YuinaVrcTools-Keys"


def save(name: str, private_key) -> Path:
    import win32crypt
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
    raw = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    path = folder() / f"{name}.dpapi"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(win32crypt.CryptProtectData(raw, NOTE, None, None, None, UI_FORBIDDEN))
    return path


def load(name: str):
    import pywintypes
    import win32crypt
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    path = folder() / f"{name}.dpapi"
    if not path.exists():
        raise KeyStoreError(f"この PC に {name} が無い。控えから publish_feed.py importkey {name} で取り込む")
    try:
        _, raw = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, UI_FORBIDDEN)
        return Ed25519PrivateKey.from_private_bytes(raw)
    except (pywintypes.error, ValueError) as e:
        raise KeyStoreError(f"{path} を開けない(別の PC や利用者のもの、または壊れている): {e}") from e
