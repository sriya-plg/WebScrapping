"""Credential and destination ZIP validation/resolution for Hubbard Express (e-Courier).

Credentials (username/email and password) come strictly from backend ``CarrierConfig``,
where ``app.backend.credentials`` (PyCryptodome DES decryption using ``SECRET_KEY``)
decrypts them in ``HttpBackend.get_carrier_configs()`` — matching NGT and all other
authenticated carriers. Never resolves passwords or tokens from ``.env``.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Mapping

from app.carriers.hubbard_express.exceptions import (
    HubbardOrderNumberRequiredError,
    HubbardValidationError,
    HubbardZipRequiredError,
)
from app.logging_setup import register_secret
from app.models import CarrierConfig

_US_CA_ZIP_RX = re.compile(r"^(?:\d{5}(?:-\d{4})?|[A-Za-z]\d[A-Za-z][ -]?\d[A-Za-z]\d)$")


@dataclass(frozen=True)
class HubbardCredentials:
    """Resolved Hubbard Express credentials with secret-safe repr."""

    username: str
    password: str
    source: str = "backend"

    def __repr__(self) -> str:
        return (
            f"HubbardCredentials(username={self.username!r}, "
            f"password='***', source={self.source!r})"
        )


@dataclass(frozen=True)
class HubbardSessionTokens:
    """Authenticated e-Courier session headers (redacted in repr)."""

    user_guid: str
    customer_id: str = ""

    def __repr__(self) -> str:
        return (
            f"HubbardSessionTokens(user_guid='***', "
            f"customer_id={self.customer_id!r})"
        )

    def to_headers(self) -> dict[str, str]:
        return {
            "userguid": self.user_guid,
            "customerid": self.customer_id,
        }


def resolve_credentials(
    runtime_config: CarrierConfig | None = None,
) -> HubbardCredentials | None:
    """Resolve decrypted backend ``CarrierConfig.user_name`` / ``password``.

    Returns ``None`` when no backend credentials are configured (guest tracking mode).
    """
    if runtime_config is None:
        return None
    user = (runtime_config.user_name or "").strip()
    pwd = (
        runtime_config.password.get_secret_value().strip()
        if runtime_config.password is not None
        else ""
    )
    if not user or not pwd:
        return None
    register_secret(user)
    register_secret(pwd)
    return HubbardCredentials(username=user, password=pwd, source="backend")


def validate_order_number(order_number: str | None) -> str:
    """Validate and normalize an order number for Hubbard Express tracking."""
    cleaned = str(order_number or "").strip()
    if not cleaned:
        raise HubbardOrderNumberRequiredError("Hubbard Express order number is required")
    return cleaned


def validate_zip_code(zip_code: str | None, *, required: bool = True) -> str:
    """Validate a destination ZIP/postal code without bypassing portal requirements."""
    cleaned = str(zip_code or "").strip()
    if not cleaned:
        if required:
            raise HubbardZipRequiredError(
                "Destination ZIP code is required for Hubbard Express guest tracking "
                "(provide backend credentials or configure HUBB_ZIP_<ORDER> / HUBB_DEFAULT_DEST_ZIP)"
            )
        return ""
    if not _US_CA_ZIP_RX.match(cleaned):
        raise HubbardValidationError(
            f"Invalid destination ZIP/postal code format: {cleaned!r} "
            "(expected 5-digit US ZIP, ZIP+4, or Canadian postal code)"
        )
    return cleaned


def resolve_destination_zip(
    order_number: str,
    *,
    explicit_zip: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve destination ZIP code for guest tracking without fabricating one."""
    if explicit_zip is not None and str(explicit_zip).strip():
        return str(explicit_zip).strip()

    environ = env if env is not None else os.environ
    sanitized_order = re.sub(r"[^A-Za-z0-9]+", "_", str(order_number or "").strip()).strip("_")
    if sanitized_order:
        per_order = (environ.get(f"HUBB_ZIP_{sanitized_order}") or "").strip()
        if per_order:
            return per_order

    for map_key in ("HUBB_DEST_ZIP_MAP", "HUBBARD_EXPRESS_DEST_ZIP_MAP"):
        raw_map = (environ.get(map_key) or "").strip()
        if not raw_map:
            continue
        try:
            mapping = json.loads(raw_map)
        except ValueError:
            mapping = {}
        if isinstance(mapping, dict):
            mapped = mapping.get(str(order_number or "").strip())
            if mapped is not None and str(mapped).strip():
                return str(mapped).strip()

    for default_key in ("HUBB_DEFAULT_DEST_ZIP", "HUBBARD_EXPRESS_DEST_ZIP"):
        default_zip = (environ.get(default_key) or "").strip()
        if default_zip:
            return default_zip
    return None
