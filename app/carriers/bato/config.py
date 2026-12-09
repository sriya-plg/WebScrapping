"""Typed configuration for Baton Rouge Cargo (TryPallet portal)."""
from __future__ import annotations

from app.carriers.trypallet.config import TryPalletCarrierDefinition

BATO_DEFINITION = TryPalletCarrierDefinition(
    code="BATO-BTR",
    name="Baton Rouge Cargo",
    aliases=("BATO", "BRBF", "BATON_ROUGE", "BATON_ROUGE_CARGO"),
    company_uuid="25727df7-6997-4623-809f-345fb50e337b",
    company_name="Baton Rouge Cargo",
    company_name_prefix="BATO",
    scac="BRBF",
    default_timezone="America/Chicago",
    station_prefix_strip=True,
)

__all__ = ["BATO_DEFINITION"]
