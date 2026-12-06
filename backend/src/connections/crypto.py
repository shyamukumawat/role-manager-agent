"""Envelope encryption of connection secrets (AES-256-GCM).

- A fresh random 256-bit *data key* encrypts each secret, with the connection id as associated
  data (so a ciphertext copied onto another connection row fails to decrypt).
- The data key is itself encrypted ("wrapped") with the master key from settings.

This module only ENCRYPTS. Decryption lives exclusively in `src.connectors.aws.credentials`.
"""

import base64
import binascii
import os
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.common.errors import AppError
from src.config import get_settings

_WRAP_PREFIX = b"rolemgr-data-key:"


class MasterKeyError(AppError):
    """The server's master key is missing or invalid: a deployment problem, not a client error."""

    status_code = 500
    default_code = "master_key_invalid"


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: bytes
    nonce: bytes
    wrapped_data_key: bytes
    wrapped_key_nonce: bytes
    master_key_version: int


def master_key() -> tuple[bytes, int]:
    """Return (key bytes, version). Fails clearly when ROLEMGR_MASTER_KEY is unusable."""
    settings = get_settings()
    raw = (settings.master_key or "").strip()
    if not raw:
        raise MasterKeyError(
            "ROLEMGR_MASTER_KEY is not set; it must be base64 of 32 random bytes",
            code="master_key_missing",
        )
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MasterKeyError("ROLEMGR_MASTER_KEY is not valid base64") from exc
    if len(key) != 32:
        raise MasterKeyError(
            f"ROLEMGR_MASTER_KEY must decode to 32 bytes (got {len(key)})"
        )
    return key, settings.master_key_version


def wrap_aad(aad: bytes) -> bytes:
    return _WRAP_PREFIX + aad


def encrypt_secret(plaintext: str, aad: bytes) -> EncryptedSecret:
    key, version = master_key()
    data_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ciphertext = AESGCM(data_key).encrypt(nonce, plaintext.encode(), aad)
    wrapped_key_nonce = os.urandom(12)
    wrapped = AESGCM(key).encrypt(wrapped_key_nonce, data_key, wrap_aad(aad))
    return EncryptedSecret(ciphertext, nonce, wrapped, wrapped_key_nonce, version)


def key_hint(access_key_id: str) -> str:
    """`AKIA…7XQZ`: the 4-char prefix and the last 4 characters of the key id."""
    return f"{access_key_id[:4]}…{access_key_id[-4:]}"
