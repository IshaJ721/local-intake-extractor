import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import crypto


@pytest.fixture(autouse=True)
def test_key(monkeypatch):
    """Tests use a throwaway key and never touch the real macOS Keychain."""
    monkeypatch.setattr(crypto, "_key", AESGCM.generate_key(bit_length=256))
