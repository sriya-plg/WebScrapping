"""Single unified carrier registry.

To onboard a new carrier:
  1. Create ``app/carriers/<carrier>/`` with ``config.py``, ``scraper.py``, ``mapper.py``.
  2. Add the carrier class to ``BUILTIN_CARRIERS`` below.
"""
from __future__ import annotations

from app.carriers.base import BaseCarrier
from app.carriers.estes import EstesCarrier
from app.carriers.fedex import FedExCarrier
from app.carriers.forward_air import ForwardAirCarrier
from app.carriers.saia import SaiaCarrier
from app.carriers.trypallet.env_config import load_trypallet_carriers
from app.models import CarrierConfig

BUILTIN_CARRIERS: tuple[type[BaseCarrier], ...] = (
    EstesCarrier,
    FedExCarrier,
    ForwardAirCarrier,
    SaiaCarrier,
    *load_trypallet_carriers(),
)


def _normalize_key(code: str) -> str:
    return str(code or "").strip().upper()


class CarrierRegistry:
    """Resolves backend carrier codes and aliases to self-contained BaseCarrier subclasses."""

    def __init__(self, carriers: tuple[type[BaseCarrier], ...] = BUILTIN_CARRIERS) -> None:
        self._by_key: dict[str, type[BaseCarrier]] = {}
        self._classes: list[type[BaseCarrier]] = []
        for carrier_cls in carriers:
            self.register(carrier_cls)

    def register(self, carrier_cls: type[BaseCarrier]) -> None:
        defn = carrier_cls.definition
        keys = [_normalize_key(defn.code), *(_normalize_key(alias) for alias in defn.aliases)]
        for key in keys:
            if not key:
                continue
            existing = self._by_key.get(key)
            if existing is not None and existing is not carrier_cls:
                raise ValueError(
                    f"duplicate carrier key {key!r}: {existing.__name__} vs {carrier_cls.__name__}"
                )
            self._by_key[key] = carrier_cls
        if carrier_cls not in self._classes:
            self._classes.append(carrier_cls)

    def resolve_class(self, code: str) -> type[BaseCarrier] | None:
        return self._by_key.get(_normalize_key(code))

    def create(
        self,
        config: CarrierConfig,
        debug_dir: str = "app/runtime/debug",
    ) -> BaseCarrier | None:
        carrier_cls = self.resolve_class(config.carrier_code)
        if carrier_cls is None:
            return None
        return carrier_cls(runtime_config=config, debug_dir=debug_dir)

    def all_classes(self) -> list[type[BaseCarrier]]:
        return list(self._classes)

    def codes(self) -> list[str]:
        return sorted(cls.definition.code for cls in self._classes)


carrier_registry = CarrierRegistry()
