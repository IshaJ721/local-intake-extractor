"""Encryption for documents waiting in the inbox (AES-256-GCM).

The key lives in the macOS Keychain, not next to the database, so a copied records.sqlite3 or a
backup of it doesn't expose waiting documents. Each value is bound to its purpose (the label), so
an encrypted blob can't be swapped into a different column.
"""
import os
import threading

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEYCHAIN_SERVICE = "local-intake-extractor"
KEYCHAIN_ACCOUNT = "inbox-key"

_key: bytes | None = None
_lock = threading.Lock()


class CryptoError(RuntimeError):
    pass


def _get_key() -> bytes:
    global _key
    with _lock:
        if _key is None:
            try:
                import keyring
                stored = keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
                if not stored:
                    stored = AESGCM.generate_key(bit_length=256).hex()
                    keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, stored)
                _key = bytes.fromhex(stored)
            except Exception as e:  # keyring raises several backend-specific types
                raise CryptoError("Couldn't access the macOS Keychain to protect waiting documents. "
                                  "Unlock the Mac and allow access when asked.") from e
        return _key


def encrypt(data: bytes, label: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(_get_key()).encrypt(nonce, data, label.encode())


def decrypt(blob: bytes, label: str) -> bytes:
    try:
        return AESGCM(_get_key()).decrypt(blob[:12], blob[12:], label.encode())
    except (InvalidTag, ValueError) as e:
        raise CryptoError("A waiting document couldn't be decrypted (wrong key or damaged data).") from e
