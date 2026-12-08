"""Single unified carrier registry with automatic package discovery.

To onboard a new carrier (scales to 50+ carriers with zero core edits):
  1. Create ``app/carriers/<carrier>/`` with ``__init__.py``, ``config.py``, ``scraper.py``, ``mapper.py``.
  2. Export your ``BaseCarrier`` subclass from ``app/carriers/<carrier>/__init__.py``.
  ``discover_carriers()`` will register it automatically.
"""
from __future__ import annotations

import importlib
import inspect
import pkgutil
from pathlib import Path
from typing import Iterable

from app.carriers.base import BaseCarrier
from app.models import CarrierConfig

_EXCLUDED_PACKAGES = frozenset({"shared"})


def discover_carriers() -> tuple[type[BaseCarrier], ...]:
    """Auto-discover concrete BaseCarrier subclasses under ``app/carriers/<carrier>/``."""
    carriers_dir = Path(__file__).resolve().parent
    discovered: list[type[BaseCarrier]] = []
    seen: set[type[BaseCarrier]] = set()

    for module_info in sorted(pkgutil.iter_modules([str(carriers_dir)]), key=lambda m: m.name):
        if not module_info.ispkg:
            continue
        if module_info.name.startswith("_") or module_info.name in _EXCLUDED_PACKAGES:
            continue
        module = importlib.import_module(f"app.carriers.{module_info.name}")
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(obj, BaseCarrier)
                and obj is not BaseCarrier
                and not inspect.isabstract(obj)
                and obj not in seen
            ):
                seen.add(obj)
                discovered.append(obj)

    return tuple(discovered)


BUILTIN_CARRIERS: tuple[type[BaseCarrier], ...] = discover_carriers()


def _normalize_key(code: str) -> str:
    return str(code or "").strip().upper()


class CarrierRegistry:
    """Resolves backend carrier codes and aliases to self-contained BaseCarrier subclasses."""

    def __init__(self, carriers: Iterable[type[BaseCarrier]] = BUILTIN_CARRIERS) -> None:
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

    def match_config(
        self,
        configs: Iterable[CarrierConfig],
        carrier_code: str,
        client: str | None = None,
        *,
        debug_dir: str = "app/runtime/debug",
        allow_client_prefix: bool = False,
    ) -> tuple[CarrierConfig | None, BaseCarrier | None]:
        """Find the first backend CarrierConfig + instantiated BaseCarrier matching code and optional client."""
        target_code = _normalize_key(carrier_code)
        client_key = (client or "").strip().casefold()
        prefix_matches: list[tuple[CarrierConfig, BaseCarrier]] = []

        for config in configs:
            carrier = self.create(config, debug_dir=debug_dir)
            if carrier is None:
                continue
            identifiers = {
                _normalize_key(carrier.code),
                _normalize_key(config.carrier_code),
                *(_normalize_key(alias) for alias in carrier.aliases),
            }
            if target_code not in identifiers:
                continue

            if not client_key:
                return config, carrier

            customer_key = (config.customer_name or "").strip().casefold()
            client_names = {
                carrier.client_name.casefold(),
                str(config.bill_to).casefold(),
            }
            if customer_key:
                client_names.add(customer_key)
            if client_key in client_names:
                return config, carrier

            if (
                allow_client_prefix
                and not client_key.isdigit()
                and customer_key.startswith(client_key)
            ):
                prefix_matches.append((config, carrier))

        if prefix_matches and len({str(cfg.bill_to) for cfg, _ in prefix_matches}) == 1:
            return prefix_matches[0]
        return None, None

    def all_classes(self) -> list[type[BaseCarrier]]:
        return list(self._classes)

    def codes(self) -> list[str]:
        return sorted(cls.definition.code for cls in self._classes)


carrier_registry = CarrierRegistry()
