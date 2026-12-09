"""Typed configuration for Special Service Freight Co. of the Carolinas (SPEC)."""
from __future__ import annotations

from app.carriers.trypallet.config import TryPalletCarrierDefinition
from app.carriers.trypallet.mapper import (
    DEFAULT_DETAILED_STATUS_MAP,
    DEFAULT_ORDER_STATUS_MAP,
)

SPEC_DEFINITION = TryPalletCarrierDefinition(
    code="SPEC-MCO",
    name="Special Service Freight Co. of the Carolinas",
    aliases=("SPEC", "SSFH", "SPECIAL_SERVICE", "SPEC_FREIGHT"),
    company_uuid="6ddf831b-bae2-48b3-b278-211f5fd17a18",
    company_name="SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
    company_name_prefix="SPEC",
    scac="SSFH",
    default_timezone="America/New_York",
    station_prefix_strip=True,
    order_status_map=dict(DEFAULT_ORDER_STATUS_MAP),
    detailed_status_map=dict(DEFAULT_DETAILED_STATUS_MAP),
)
