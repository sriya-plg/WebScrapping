"""Typed configuration for East Coast Logistics (TryPallet portal)."""
from __future__ import annotations

from app.carriers.trypallet.config import TryPalletCarrierDefinition

EAST_DEFINITION = TryPalletCarrierDefinition(
    code="EAST-BDL",
    name="East Coast Logistics",
    aliases=("EAST", "ECGC", "EAST_COAST", "EAST_COAST_LOGISTICS"),
    company_uuid="c0c95c2a-42f2-4374-a3f4-1f4435d21a6e",
    company_name="East Coast Logistics",
    company_name_prefix="EAST",
    scac="ECGC",
    default_timezone="America/New_York",
    station_prefix_strip=True,
)

__all__ = ["EAST_DEFINITION"]
