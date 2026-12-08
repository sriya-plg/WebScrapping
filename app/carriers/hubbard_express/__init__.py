"""Hubbard Express Air Freight (HUBB, Carrier ID 577) carrier package."""
from __future__ import annotations

from app.carriers.hubbard_express.auth import (
    HubbardCredentials,
    HubbardSessionTokens,
    resolve_credentials,
    resolve_destination_zip,
    resolve_session_tokens,
    validate_order_number,
    validate_zip_code,
)
from app.carriers.hubbard_express.client import (
    HubbardExpressClient,
    build_authenticated_search_payload,
    build_guest_search_payload,
)
from app.carriers.hubbard_express.config import (
    HUBBARD_CARRIER_CODE,
    HUBBARD_CARRIER_ID,
    HUBBARD_CARRIER_NAME,
    HUBBARD_EXPRESS_CONFIG,
    HUBBARD_TENANT_ID,
    HubbardExpressConfig,
)
from app.carriers.hubbard_express.exceptions import (
    HubbardAuthError,
    HubbardChallengeError,
    HubbardExpressError,
    HubbardNetworkError,
    HubbardOrderNumberRequiredError,
    HubbardTimeoutError,
    HubbardValidationError,
    HubbardZipRequiredError,
)
from app.carriers.hubbard_express.mapper import (
    build_hubbard_activity,
    parse_hubbard_response,
    to_standardized_shipment_dict,
)
from app.carriers.hubbard_express.scraper import HubbardExpressCarrier

__all__ = [
    "HUBBARD_CARRIER_CODE",
    "HUBBARD_CARRIER_ID",
    "HUBBARD_CARRIER_NAME",
    "HUBBARD_EXPRESS_CONFIG",
    "HUBBARD_TENANT_ID",
    "HubbardAuthError",
    "HubbardChallengeError",
    "HubbardCredentials",
    "HubbardExpressCarrier",
    "HubbardExpressClient",
    "HubbardExpressConfig",
    "HubbardExpressError",
    "HubbardNetworkError",
    "HubbardOrderNumberRequiredError",
    "HubbardSessionTokens",
    "HubbardTimeoutError",
    "HubbardValidationError",
    "HubbardZipRequiredError",
    "build_guest_search_payload",
    "build_hubbard_activity",
    "parse_hubbard_response",
    "resolve_credentials",
    "resolve_destination_zip",
    "resolve_session_tokens",
    "to_standardized_shipment_dict",
    "validate_order_number",
    "validate_zip_code",
]
