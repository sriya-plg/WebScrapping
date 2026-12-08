"""Credential, session, and destination ZIP resolution for Hubbard Express (e-Courier).

Follows the TryPallet 3-tier resolution pattern:
  1. Backend ``CarrierConfig.user_name`` / ``CarrierConfig.password``
  2. Environment variables (``HUBB_*`` / ``HUBBARD_EXPRESS_*``)
  3. Read-only workspace ``.env`` fallback (never mutates ``os.environ``)

All passwords and session tokens (``user_guid``) are registered with
``app.logging_setup.register_secret`` and masked in ``__repr__``.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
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
    source: str = "unknown"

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


def _parse_dotenv_file(path: Path) -> dict[str, str]:
    """Read key=value pairs from a ``.env`` file without mutating ``os.environ``."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        val = raw_val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        values[key] = val
    return values


def _lookup_env(
    keys: tuple[str, ...],
    *,
    env: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> tuple[str | None, str]:
    environ = env if env is not None else os.environ
    for key in keys:
        val = (environ.get(key) or "").strip()
        if val:
            return val, f"env:{key}"
    if env is None:
        dotenv = _parse_dotenv_file(dotenv_path or Path(".env"))
        for key in keys:
            val = (dotenv.get(key) or "").strip()
            if val:
                return val, f"dotenv:{key}"
    return None, ""


def resolve_credentials(
    runtime_config: CarrierConfig | None = None,
    *,
    env: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> HubbardCredentials | None:
    """Resolve Hubbard Express username/password from backend config, env, or .env.

    Returns ``None`` when no credentials are configured (guest tracking mode).
    """
    if runtime_config is not None:
        user = (runtime_config.user_name or "").strip()
        pwd = (
            runtime_config.password.get_secret_value().strip()
            if runtime_config.password is not None
            else ""
        )
        if user and pwd:
            register_secret(pwd)
            return HubbardCredentials(username=user, password=pwd, source="backend")

    user, user_src = _lookup_env(
        ("HUBB_USERNAME", "HUBBARD_EXPRESS_USERNAME"),
        env=env,
        dotenv_path=dotenv_path,
    )
    pwd, _ = _lookup_env(
        ("HUBB_PASSWORD", "HUBBARD_EXPRESS_PASSWORD"),
        env=env,
        dotenv_path=dotenv_path,
    )
    if user and pwd:
        register_secret(pwd)
        return HubbardCredentials(username=user, password=pwd, source=user_src)
    return None


def resolve_session_tokens(
    *,
    env: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> HubbardSessionTokens | None:
    """Resolve optional pre-authenticated e-Courier session headers from env/.env."""
    user_guid, _ = _lookup_env(
        ("HUBB_USER_GUID", "HUBBARD_EXPRESS_USER_GUID"),
        env=env,
        dotenv_path=dotenv_path,
    )
    if not user_guid:
        return None
    customer_id, _ = _lookup_env(
        ("HUBB_CUSTOMER_ID", "HUBBARD_EXPRESS_CUSTOMER_ID"),
        env=env,
        dotenv_path=dotenv_path,
    )
    register_secret(user_guid)
    return HubbardSessionTokens(user_guid=user_guid, customer_id=customer_id or "")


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
                "(configure HUBB_DEST_ZIP_MAP, HUBB_ZIP_<ORDER>, or HUBB_DEFAULT_DEST_ZIP, "
                "or provide account credentials)"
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
    dotenv_path: Path | None = None,
) -> str | None:
    """Resolve destination ZIP code for an order without fabricating one.

    Precedence:
      1. Explicit ``explicit_zip`` argument
      2. Per-order env var ``HUBB_ZIP_<ORDER_NUMBER>``
      3. JSON mapping env var ``HUBB_DEST_ZIP_MAP`` (e.g. ``{"12000763": "77001"}``)
      4. Default env var ``HUBB_DEFAULT_DEST_ZIP`` (or ``HUBBARD_EXPRESS_DEST_ZIP``)
    """
    if explicit_zip is not None and str(explicit_zip).strip():
        return str(explicit_zip).strip()

    sanitized_order = re.sub(r"[^A-Za-z0-9]+", "_", str(order_number or "").strip()).strip("_")
    if sanitized_order:
        per_order, _ = _lookup_env(
            (f"HUBB_ZIP_{sanitized_order}",),
            env=env,
            dotenv_path=dotenv_path,
        )
        if per_order:
            return per_order

    raw_map, _ = _lookup_env(
        ("HUBB_DEST_ZIP_MAP", "HUBBARD_EXPRESS_DEST_ZIP_MAP"),
        env=env,
        dotenv_path=dotenv_path,
    )
    if raw_map:
        try:
            mapping = json.loads(raw_map)
        except ValueError:
            mapping = {}
        if isinstance(mapping, dict):
            key = str(order_number or "").strip()
            mapped = mapping.get(key)
            if mapped is not None and str(mapped).strip():
                return str(mapped).strip()

    default_zip, _ = _lookup_env(
        ("HUBB_DEFAULT_DEST_ZIP", "HUBBARD_EXPRESS_DEST_ZIP"),
        env=env,
        dotenv_path=dotenv_path,
    )
    return default_zip or None
