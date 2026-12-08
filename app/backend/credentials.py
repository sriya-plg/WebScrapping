"""In-memory carrier credential resolution and DES decryption.

Provides PyCryptodome DES-CBC decryption matching the PLG .NET backend
(``EncryptDES`` / ``DecryptDES`` using ``SECRET_KEY`` from ``.env`` / environment).
Never exposes keys, ciphertexts, or plaintext credentials in logs or exceptions.
"""
from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Callable
from typing import Protocol

from Crypto.Cipher import DES
from Crypto.Util.Padding import unpad


class CredentialDecryptionError(RuntimeError):
    """Base exception for carrier credential decryption failures."""


class MissingKeyError(CredentialDecryptionError):
    """The decryption key environment variable is not configured."""


class InvalidKeyError(CredentialDecryptionError):
    """The decryption key cannot produce a valid 8-byte DES key."""


class InvalidCiphertextError(CredentialDecryptionError):
    """The ciphertext is malformed, corrupted, or failed PKCS7 unpadding."""


class CredentialResolver(Protocol):
    def decrypt(self, ciphertext: str) -> str: ...

    def decrypt_username(self, value: str) -> str: ...


def _derive_des_key(raw_key: str | bytes | None, key_env: str) -> bytes:
    secret = raw_key if raw_key is not None else os.environ.get(key_env)
    if secret is None or (isinstance(secret, str) and not secret.strip()) or (
        isinstance(secret, bytes) and not secret
    ):
        raise MissingKeyError(
            f"Carrier credential decryption key is not configured (expected {key_env})"
        )
    if isinstance(secret, bytes):
        try:
            text_key = secret.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidKeyError("Carrier credential decryption key is not valid UTF-8") from None
    else:
        text_key = str(secret)
    # Match .NET: Encoding.UTF8.GetBytes(key.PadRight(8).Substring(0, 8))
    padded = text_key.ljust(8)[:8]
    key_bytes = padded.encode("utf-8")
    if len(key_bytes) != DES.key_size:
        raise InvalidKeyError("Carrier credential decryption key must be 8 UTF-8 bytes after padding")
    return key_bytes


def _looks_like_base64_des(value: str) -> bool:
    stripped = value.strip()
    if not stripped or len(stripped) % 4 != 0:
        return False
    try:
        decoded = base64.b64decode(stripped, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) >= DES.block_size and len(decoded) % DES.block_size == 0


class IdentityCredentialResolver:
    """Returns credentials as-is (for unencrypted / unit-test environments)."""

    def decrypt(self, ciphertext: str) -> str:
        return ciphertext

    def decrypt_username(self, value: str) -> str:
        return value


class DesCredentialResolver:
    """Decrypts backend-encrypted credentials using PyCryptodome DES-CBC + PKCS7.

    Matches the .NET ``DES.Create()`` implementation:
      - ``Key = UTF8(key.PadRight(8).Substring(0, 8))``
      - ``IV = Key``
      - Base64 ciphertext with PKCS7 padding
    """

    def __init__(self, key: str | bytes | None = None, key_env: str = "SECRET_KEY") -> None:
        self._key = key
        self.key_env = key_env

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        key_bytes = _derive_des_key(self._key, self.key_env)
        try:
            raw = base64.b64decode(ciphertext.strip(), validate=True)
        except (binascii.Error, ValueError):
            raise InvalidCiphertextError("Failed to decrypt credential: invalid Base64 format") from None

        if len(raw) < DES.block_size or len(raw) % DES.block_size != 0:
            raise InvalidCiphertextError("Failed to decrypt credential: invalid DES block length")

        try:
            cipher = DES.new(key_bytes, DES.MODE_CBC, iv=key_bytes)
            plaintext_bytes = unpad(cipher.decrypt(raw), DES.block_size)
            return plaintext_bytes.decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise InvalidCiphertextError(
                "Failed to decrypt credential: invalid key or corrupted ciphertext"
            ) from None

    def decrypt_username(self, value: str) -> str:
        if not value:
            return ""
        try:
            return self.decrypt(value)
        except InvalidCiphertextError:
            if not _looks_like_base64_des(value):
                return value
            raise


ResolverFactory = Callable[[str | bytes | None, str], CredentialResolver]

CREDENTIAL_RESOLVERS: dict[str, ResolverFactory] = {
    "identity": lambda _key, _key_env: IdentityCredentialResolver(),
    "des": lambda key, key_env: DesCredentialResolver(key=key, key_env=key_env),
}


def register_credential_resolver(name: str, factory: ResolverFactory) -> None:
    """Register a named credential resolver factory (e.g. future ``aes_gcm`` or ``kms``)."""
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("credential resolver name must be non-empty")
    CREDENTIAL_RESOLVERS[normalized] = factory


def make_credential_resolver(
    name: str | None = None,
    *,
    key: str | bytes | None = None,
    key_env: str = "SECRET_KEY",
) -> CredentialResolver:
    """Create the configured credential resolver (defaulting to ``des`` if key is set, else ``identity``)."""
    resolved = (name or "").strip().lower()
    if not resolved:
        resolved = "des" if (key is not None or os.environ.get(key_env)) else "identity"
    factory = CREDENTIAL_RESOLVERS.get(resolved)
    if factory is None:
        supported = ", ".join(sorted(CREDENTIAL_RESOLVERS))
        raise ValueError(f"unsupported credential resolver {resolved!r}; choose one of: {supported}")
    return factory(key, key_env)
