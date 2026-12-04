"""Typed configuration for Airport Drayage (AIRP)."""
from __future__ import annotations

from app.carriers.trypallet.config import TryPalletCarrierDefinition
from app.carriers.trypallet.mapper import (
    DEFAULT_DETAILED_STATUS_MAP,
    DEFAULT_ORDER_STATUS_MAP,
)

AIRP_LMT_DEFINITION = TryPalletCarrierDefinition(
    code="AIRP-LMT",
    name="Airport Drayage (LMT)",
    aliases=("AIRP", "ATJD", "AIRPORT_DRAYAGE"),
    company_uuid="62467149-6c94-422f-9a14-f92540081b21",
    company_name="Airport Drayage",
    company_name_prefix="AIRP",
    scac="ATJD",
    default_timezone="America/Los_Angeles",
    station_prefix_strip=True,
    order_status_map=dict(DEFAULT_ORDER_STATUS_MAP),
    detailed_status_map=dict(DEFAULT_DETAILED_STATUS_MAP),
)

AIRP_EUF_DEFINITION = TryPalletCarrierDefinition(
    code="AIRP-EUF",
    name="Airport Drayage (EUF)",
    aliases=(),
    company_uuid="62467149-6c94-422f-9a14-f92540081b21",
    company_name="Airport Drayage",
    company_name_prefix="AIRP",
    scac="ATJD",
    default_timezone="America/Los_Angeles",
    station_prefix_strip=True,
    order_status_map=dict(DEFAULT_ORDER_STATUS_MAP),
    detailed_status_map=dict(DEFAULT_DETAILED_STATUS_MAP),
)

# Backward-compatible default alias pointing to primary AIRP-LMT definition.
AIRP_DEFINITION = AIRP_LMT_DEFINITION
