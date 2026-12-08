"""Tests for PyCryptodome DES credential decryption, .env loading, and backend redaction."""
from __future__ import annotations

import asyncio
import base64
import logging

import httpx
import pytest
from Crypto.Cipher import DES
from Crypto.Util.Padding import pad

from app.backend.client import BackendCredentialError, BackendSchemaError, HttpBackend
from app.backend.credentials import (
    DesCredentialResolver,
    IdentityCredentialResolver,
    InvalidCiphertextError,
    MissingKeyError,
    make_credential_resolver,
)
from app.settings import BackendSettings, load_settings


def _dotnet_encrypt_des(plain_text: str, key: str) -> str:
    """Reference implementation matching .NET EncryptDES(plainText, key)."""
    key_bytes = key.ljust(8)[:8].encode("utf-8")
    cipher = DES.new(key_bytes, DES.MODE_CBC, iv=key_bytes)
    encrypted = cipher.encrypt(pad(plain_text.encode("utf-8"), DES.block_size))
    return base64.b64encode(encrypted).decode("utf-8")


@pytest.mark.parametrize(
    "key",
    [
        "short",          # < 8 chars -> PadRight(8) with spaces
        "exact8ch",       # == 8 chars
        "very-long-secret-key-1234",  # > 8 chars -> Substring(0, 8)
    ],
)
def test_des_decrypt_matches_dotnet_encrypt_des(key: str):
    email = "ops.tracking@pegasuslogistics.com"
    password = "P@ssw0rd!2026#Secure"

    enc_email = _dotnet_encrypt_des(email, key)
    enc_password = _dotnet_encrypt_des(password, key)

    resolver = DesCredentialResolver(key=key)
    assert resolver.decrypt_username(enc_email) == email
    assert resolver.decrypt(enc_password) == password


def test_des_reads_secret_key_from_env(monkeypatch):
    key = "MyPlgSecretKey"
    monkeypatch.setenv("SECRET_KEY", key)
    ciphertext = _dotnet_encrypt_des("PortalPass!99", key)

    resolver = DesCredentialResolver()
    assert resolver.decrypt(ciphertext) == "PortalPass!99"


def test_des_missing_key_raises_sanitized_error(monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    resolver = DesCredentialResolver()

    with pytest.raises(MissingKeyError) as exc_info:
        resolver.decrypt("ZmFrZWNpcGhlcg==")

    assert "SECRET_KEY" in str(exc_info.value)
    assert "ZmFrZWNpcGhlcg==" not in str(exc_info.value)


def test_des_wrong_key_or_corrupt_ciphertext_never_leaks_secret():
    enc = _dotnet_encrypt_des("TopSecretPassword!", "rightkey")
    wrong_resolver = DesCredentialResolver(key="wrongkey")

    with pytest.raises(InvalidCiphertextError) as exc_info:
        wrong_resolver.decrypt(enc)

    assert "TopSecretPassword!" not in str(exc_info.value)
    assert enc not in str(exc_info.value)

    with pytest.raises(InvalidCiphertextError):
        wrong_resolver.decrypt("not-base64-$$$")


def test_decrypt_username_handles_plaintext_email_and_rejects_bad_ciphertext():
    resolver = DesCredentialResolver(key="mysecretkey")
    assert resolver.decrypt_username("ops@calix.com") == "ops@calix.com"

    enc_with_other_key = _dotnet_encrypt_des("ops@calix.com", "otherkey")
    with pytest.raises(InvalidCiphertextError):
        resolver.decrypt_username(enc_with_other_key)


def test_identity_resolver_passthrough():
    resolver = IdentityCredentialResolver()
    assert resolver.decrypt("plain") == "plain"
    assert resolver.decrypt_username("user@example.com") == "user@example.com"


def test_make_credential_resolver_defaults_to_des_when_secret_key_set(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "testkey8")
    assert isinstance(make_credential_resolver(), DesCredentialResolver)
    assert isinstance(make_credential_resolver("identity"), IdentityCredentialResolver)


def test_http_backend_decrypts_email_and_password_and_redacts_logs(monkeypatch, caplog):
    key = "PlgKey2026"
    plain_email = "portal.user@calix.com"
    plain_pass = "SuperSecret!42"
    enc_email = _dotnet_encrypt_des(plain_email, key)
    enc_pass = _dotnet_encrypt_des(plain_pass, key)
    monkeypatch.setenv("SECRET_KEY", key)

    row = {
        "id": 10,
        "carrierName": "Saia",
        "carrierCode": "SAI001",
        "trackingUrl": "https://www.saia.com/track",
        "billTo": 134034,
        "customerName": "Calix",
        "userName": enc_email,
        "password": enc_pass,
        "isActive": True,
    }

    settings = BackendSettings(base_url="https://backend.test", credential_resolver="des")
    client = HttpBackend(settings)
    client.http = httpx.AsyncClient(
        base_url="https://backend.test",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=[row])),
    )

    async def run():
        async with client:
            configs = await client.get_carrier_configs()
            assert len(configs) == 1
            assert configs[0].user_name == plain_email
            assert configs[0].password.get_secret_value() == plain_pass
            assert plain_pass not in repr(configs[0])

    asyncio.run(run())

    caplog.set_level(logging.INFO)
    from app.logging_setup import ConsoleFormatter

    record = logging.LogRecord("test", logging.INFO, "", 0, f"leak check {plain_email} {plain_pass} {enc_pass}", None, None)
    formatted = ConsoleFormatter().format(record)
    assert plain_email not in formatted
    assert plain_pass not in formatted
    assert enc_pass not in formatted


def test_http_backend_wrong_key_raises_sanitized_schema_error(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "wrongkey")
    enc_pass = _dotnet_encrypt_des("RealPassword", "actualkey")
    row = {
        "id": 10,
        "carrierName": "Saia",
        "carrierCode": "SAI001",
        "billTo": 134034,
        "password": enc_pass,
        "isActive": True,
    }
    client = HttpBackend(BackendSettings(base_url="https://backend.test", credential_resolver="des"))
    client.http = httpx.AsyncClient(
        base_url="https://backend.test",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=[row])),
    )

    async def run():
        async with client:
            with pytest.raises(BackendSchemaError) as exc_info:
                await client.get_carrier_configs()
            assert enc_pass not in str(exc_info.value)
            assert "RealPassword" not in str(exc_info.value)

    asyncio.run(run())


def test_load_settings_reads_dotenv_without_overriding_env(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "SECRET_KEY=fromdotenv\nTRACKER_BASE_URL=https://dotenv.example\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("TRACKER_BASE_URL", "https://explicit.example")

    settings = load_settings()
    assert settings.backend.base_url == "https://explicit.example"
    assert settings.backend.credential_resolver == "des"
    assert settings.backend.credentials_key_env == "SECRET_KEY"


def test_unknown_credential_resolver_raises_value_error():
    with pytest.raises(ValueError, match="unsupported credential resolver"):
        make_credential_resolver("rot13")


def test_secret_key_redacted_in_logs(monkeypatch):
    from app.logging_setup import redact

    monkeypatch.setenv("SECRET_KEY", "MySuperSecretKey99")
    load_settings()
    assert "MySuperSecretKey99" not in redact("leaked MySuperSecretKey99 value")
    assert "OtherVal123" not in redact("SECRET_KEY=OtherVal123")


def test_http_backend_distinguishes_credential_error(monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    row = {
        "id": 10,
        "carrierName": "Saia",
        "carrierCode": "SAI001",
        "billTo": 134034,
        "password": _dotnet_encrypt_des("RealPassword", "actualkey"),
        "isActive": True,
    }
    client = HttpBackend(BackendSettings(base_url="https://backend.test", credential_resolver="des"))
    client.http = httpx.AsyncClient(
        base_url="https://backend.test",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=[row])),
    )

    async def run():
        async with client:
            with pytest.raises(BackendCredentialError) as exc_info:
                await client.get_carrier_configs()
            assert "SECRET_KEY" in str(exc_info.value)
            assert "RealPassword" not in str(exc_info.value)

    asyncio.run(run())
