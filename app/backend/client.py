"""HTTP backend client for PLG TMS APIs.

Owns all HTTP transport, retries, auth headers, and response parsing for:
  - GetCarrierConfigurationDetails
  - GetCarrierShipmentDetails
  - AddCarrierActivity
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from app.backend.credentials import CredentialDecryptionError, make_credential_resolver
from app.logging_setup import log_api, register_secret
from app.models import CarrierConfig, ShipmentRef
from app.settings import BackendSettings


class BackendError(RuntimeError):
    pass


class BackendAuthError(BackendError):
    pass


class BackendUnavailable(BackendError):
    pass


class BackendSchemaError(BackendError):
    pass


class BackendCredentialError(BackendSchemaError):
    """Sanitized carrier credential decryption failure."""


@dataclass(frozen=True, slots=True)
class ActivityPostResult:
    """Normalized outcome of posting one AddCarrierActivity payload."""

    ok: bool
    status_code: int | None
    body: Any
    error_message: str = ""
    duration_ms: float | None = None


class BackendClient(Protocol):
    async def get_carrier_configs(self) -> list[CarrierConfig]: ...
    async def get_shipments(self, bill_to: int, carrier_code: str) -> list[ShipmentRef]: ...
    async def add_carrier_activity(self, payload: dict[str, Any]) -> ActivityPostResult: ...
    async def close(self) -> None: ...


def _activity_body_rejected(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    if body.get("isSuccess") is False or body.get("success") is False or body.get("isError") is True:
        return str(body.get("error") or body.get("errorMessage") or body.get("message") or body)[:500]
    return ""


def _parse_response_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return (response.text or "")[:2000]


class HttpBackend:
    """HTTP client for the PLG backend APIs with unified retry and response handling."""

    def __init__(self, settings: BackendSettings):
        self.settings = settings
        token = os.environ.get(settings.token_env, "")
        base_url = settings.base_url.rstrip("/")
        headers = (
            {settings.auth_header: f"{settings.auth_scheme} {token}" if settings.auth_scheme else token}
            if token
            else {}
        )
        self.http = httpx.AsyncClient(
            base_url=base_url,
            timeout=settings.timeout_seconds,
            headers=headers,
        )
        activity_headers = headers if settings.carrier_activity_auth else {}
        self.http_activity = httpx.AsyncClient(
            base_url=base_url,
            timeout=settings.timeout_seconds,
            headers=activity_headers,
        )
        if os.environ.get(settings.credentials_key_env):
            register_secret(os.environ.get(settings.credentials_key_env))
        self.credentials = make_credential_resolver(
            settings.credential_resolver,
            key_env=settings.credentials_key_env,
        )

    async def __aenter__(self) -> "HttpBackend":
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.close()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        log_carrier: str = "-",
        log_ref: str = "-",
        **kwargs,
    ) -> Any:
        attempts = max(1, self.settings.retry_attempts)
        for attempt in range(attempts):
            attempt_no = attempt + 1
            started = time.monotonic()
            try:
                response = await self.http.request(method, path, **kwargs)
            except httpx.TimeoutException as exc:
                duration_ms = (time.monotonic() - started) * 1000
                log_api(
                    method=method,
                    endpoint=path,
                    carrier=log_carrier,
                    ref=log_ref,
                    http_status=None,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="timeout",
                    reason=f"{type(exc).__name__}: {exc}",
                )
                if attempt + 1 >= attempts:
                    raise BackendUnavailable("backend request failed or timed out") from exc
                await asyncio.sleep(min(2**attempt, 8))
                continue
            except httpx.NetworkError as exc:
                duration_ms = (time.monotonic() - started) * 1000
                log_api(
                    method=method,
                    endpoint=path,
                    carrier=log_carrier,
                    ref=log_ref,
                    http_status=None,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="network_error",
                    reason=f"{type(exc).__name__}: {exc}",
                )
                if attempt + 1 >= attempts:
                    raise BackendUnavailable("backend request failed or timed out") from exc
                await asyncio.sleep(min(2**attempt, 8))
                continue

            duration_ms = (time.monotonic() - started) * 1000
            if response.status_code in (401, 403):
                log_api(
                    method=method,
                    endpoint=path,
                    carrier=log_carrier,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason="backend authentication failed",
                )
                raise BackendAuthError(f"backend authentication failed ({response.status_code})")
            if response.status_code >= 500:
                log_api(
                    method=method,
                    endpoint=path,
                    carrier=log_carrier,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason=f"HTTP {response.status_code}",
                    response_body=_parse_response_body(response),
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(2**attempt, 8))
                    continue
                raise BackendUnavailable(f"backend unavailable ({response.status_code})")
            if response.is_error:
                log_api(
                    method=method,
                    endpoint=path,
                    carrier=log_carrier,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason=f"HTTP {response.status_code}",
                    response_body=_parse_response_body(response),
                )
                raise BackendError(f"backend rejected request ({response.status_code})")
            try:
                parsed = response.json()
            except ValueError as exc:
                log_api(
                    method=method,
                    endpoint=path,
                    carrier=log_carrier,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason="invalid JSON response",
                    response_body=(response.text or "")[:2000],
                )
                raise BackendSchemaError("backend response was not valid JSON") from exc

            row_count = len(parsed) if isinstance(parsed, list) else None
            log_api(
                method=method,
                endpoint=path,
                carrier=log_carrier,
                ref=log_ref,
                http_status=response.status_code,
                duration_ms=duration_ms,
                attempt=attempt_no,
                status="SUCCESS",
                detail=f"rows={row_count}" if row_count is not None else None,
                response_body=parsed,
            )
            return parsed
        raise BackendUnavailable("backend unavailable")

    @staticmethod
    def _rows(data: Any, label: str) -> list:
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("data", "items", "results"):
                if isinstance(data.get(key), list):
                    return data[key]
        raise BackendSchemaError(f"{label} response must contain an array")

    async def get_carrier_configs(self) -> list[CarrierConfig]:
        data = await self._request_json(
            self.settings.carrier_config_method,
            self.settings.carrier_config_path,
            log_carrier="-",
            log_ref="configs",
        )
        configs: list[CarrierConfig] = []
        for row in self._rows(data, "carrier configuration"):
            try:
                config = CarrierConfig.model_validate(row)
                if config.user_name:
                    register_secret(config.user_name)
                    decrypted_user = self.credentials.decrypt_username(config.user_name)
                    config.user_name = decrypted_user
                    register_secret(decrypted_user)
                if config.password:
                    encrypted = config.password.get_secret_value()
                    register_secret(encrypted)
                    plaintext = self.credentials.decrypt(encrypted)
                    config.password = type(config.password)(plaintext)
                    register_secret(plaintext)
                configs.append(config)
            except CredentialDecryptionError as exc:
                # CredentialDecryptionError messages are guaranteed secret-free.
                raise BackendCredentialError(str(exc)) from None
            except Exception:
                # Never echo the original row or validation error: it may contain credentials.
                raise BackendSchemaError(
                    "invalid carrier configuration item"
                ) from None
        return configs

    async def get_shipments(self, bill_to: int, carrier_code: str) -> list[ShipmentRef]:
        data = await self._request_json(
            "POST",
            self.settings.shipments_path,
            json={"billTo": bill_to, "carrierCode": carrier_code},
            log_carrier=carrier_code,
            log_ref=f"billTo={bill_to}",
        )
        shipments: list[ShipmentRef] = []
        for row in self._rows(data, "shipment"):
            try:
                shipments.append(ShipmentRef.model_validate(row))
            except Exception:
                continue
        return shipments

    async def add_carrier_activity(self, payload: dict[str, Any]) -> ActivityPostResult:
        """POST one AddCarrierActivity payload with transient retries and body inspection."""
        attempts = max(1, self.settings.retry_attempts)
        last_error = ""
        last_status: int | None = None
        last_body: Any = ""
        total_started = time.monotonic()
        carrier_ref = str(payload.get("carrierCode") or "-")
        shipment_ref = str(payload.get("proNumber") or payload.get("housebill") or "-")

        for attempt in range(attempts):
            attempt_no = attempt + 1
            started = time.monotonic()
            try:
                response = await self.http_activity.post(
                    self.settings.carrier_activity_path,
                    json=payload,
                )
            except httpx.TimeoutException as exc:
                duration_ms = (time.monotonic() - started) * 1000
                last_error = f"{type(exc).__name__}: {exc}"
                log_api(
                    method="POST",
                    endpoint=self.settings.carrier_activity_path,
                    carrier=carrier_ref,
                    ref=shipment_ref,
                    http_status=None,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="timeout",
                    reason=last_error,
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(15, 2**attempt))
                    continue
                return ActivityPostResult(
                    ok=False,
                    status_code=None,
                    body="",
                    error_message=last_error,
                    duration_ms=(time.monotonic() - total_started) * 1000,
                )
            except httpx.NetworkError as exc:
                duration_ms = (time.monotonic() - started) * 1000
                last_error = f"{type(exc).__name__}: {exc}"
                log_api(
                    method="POST",
                    endpoint=self.settings.carrier_activity_path,
                    carrier=carrier_ref,
                    ref=shipment_ref,
                    http_status=None,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="network_error",
                    reason=last_error,
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(15, 2**attempt))
                    continue
                return ActivityPostResult(
                    ok=False,
                    status_code=None,
                    body="",
                    error_message=last_error,
                    duration_ms=(time.monotonic() - total_started) * 1000,
                )

            duration_ms = (time.monotonic() - started) * 1000
            body = _parse_response_body(response)
            last_status, last_body = response.status_code, body

            if response.is_error:
                last_error = f"HTTP {response.status_code}: {str(body)[:500]}"
                log_api(
                    method="POST",
                    endpoint=self.settings.carrier_activity_path,
                    carrier=carrier_ref,
                    ref=shipment_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason=last_error,
                    response_body=body,
                )
                if response.status_code >= 500 and attempt + 1 < attempts:
                    await asyncio.sleep(min(15, 2**attempt))
                    continue
                return ActivityPostResult(
                    ok=False,
                    status_code=response.status_code,
                    body=body,
                    error_message=last_error,
                    duration_ms=(time.monotonic() - total_started) * 1000,
                )

            rejection = _activity_body_rejected(body)
            if rejection:
                log_api(
                    method="POST",
                    endpoint=self.settings.carrier_activity_path,
                    carrier=carrier_ref,
                    ref=shipment_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason=rejection,
                    response_body=body,
                )
                return ActivityPostResult(
                    ok=False,
                    status_code=response.status_code,
                    body=body,
                    error_message=rejection,
                    duration_ms=(time.monotonic() - total_started) * 1000,
                )

            log_api(
                method="POST",
                endpoint=self.settings.carrier_activity_path,
                carrier=carrier_ref,
                ref=shipment_ref,
                http_status=response.status_code,
                duration_ms=duration_ms,
                attempt=attempt_no,
                status="SUCCESS",
                response_body=body,
            )
            return ActivityPostResult(
                ok=True,
                status_code=response.status_code,
                body=body,
                duration_ms=(time.monotonic() - total_started) * 1000,
            )

        return ActivityPostResult(
            ok=False,
            status_code=last_status,
            body=last_body,
            error_message=last_error or "AddCarrierActivity failed",
            duration_ms=(time.monotonic() - total_started) * 1000,
        )

    async def close(self) -> None:
        await self.http.aclose()
        await self.http_activity.aclose()


def make_backend(settings: BackendSettings) -> HttpBackend:
    return HttpBackend(settings)
