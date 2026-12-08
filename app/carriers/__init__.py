"""Self-contained carrier packages and unified registry."""
from app.carriers.base import BaseCarrier, CarrierDefinition, CarrierLimits
from app.carriers.registry import (
    BUILTIN_CARRIERS,
    CarrierRegistry,
    carrier_registry,
    discover_carriers,
)

__all__ = [
    "BUILTIN_CARRIERS",
    "BaseCarrier",
    "CarrierDefinition",
    "CarrierLimits",
    "CarrierRegistry",
    "carrier_registry",
    "discover_carriers",
]
