"""Decryption of connection secrets. This is the ONLY place a stored secret is decrypted.

The plaintext lives only in an `AwsKeys` object, whose repr hides the secret, and is handed
straight to boto3. Never log it, return it, or put it in an audit event or job payload.
"""

from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.connections.crypto import MasterKeyError, master_key, wrap_aad
from src.connections.models import Connection, ConnectionSecret


class SecretDecryptionError(RuntimeError):
    """The stored secret can't be decrypted (wrong master key, tampered row or wrong AAD)."""


@dataclass(frozen=True)
class AwsKeys:
    access_key_id: str
    secret_access_key: str = field(repr=False)

    def __str__(self) -> str:  # never print the secret
        return f"AwsKeys({self.access_key_id})"


def decrypt_secret(secret: ConnectionSecret, aad: bytes) -> str:
    key, version = master_key()
    if secret.master_key_version != version:
        raise MasterKeyError(
            f"Secret was encrypted with master key version {secret.master_key_version}, "
            f"but the server has version {version}",
            code="master_key_version_mismatch",
        )
    try:
        data_key = AESGCM(key).decrypt(
            secret.wrapped_key_nonce, secret.wrapped_data_key, wrap_aad(aad)
        )
        plaintext = AESGCM(data_key).decrypt(secret.nonce, secret.ciphertext, aad)
    except InvalidTag as exc:
        raise SecretDecryptionError(
            "Connection secret could not be decrypted (wrong master key or tampered data)"
        ) from exc
    return plaintext.decode()


def load_keys(connection: Connection) -> AwsKeys:
    """Decrypt the access key of a connection (`auth_method = access_key`)."""
    secret = connection.secret
    if secret is None:
        raise SecretDecryptionError(f"Connection {connection.name} has no stored credentials")
    return AwsKeys(secret.access_key_id, decrypt_secret(secret, str(connection.id).encode()))
