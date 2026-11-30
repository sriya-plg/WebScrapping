"""Automatic contract tests enforced against every registered carrier plugin."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.carriers.base import BaseCarrier
from app.carriers.registry import CarrierRegistry, carrier_registry
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload

REQUIRED_TMS_KEYS = {
    "housebill",
    "proNumber",
    "carrierCode",
    "serviceLevel",
    "billTo",
    "mlStatus",
    "mlLog",
    "mlStartDateTime",
    "mlEndDateTime",
    "mlProcessTime",
    "mlError",
    "reference",
    "pieces",
    "podName",
    "podDateTime",
    "events",
}


def test_registry_has_no_duplicate_codes_or_aliases():
    seen: dict[str, str] = {}
    for cls in carrier_registry.all_classes():
        defn = cls.definition
        for ident in (defn.code, *defn.aliases):
            key = ident.strip().upper()
            assert key not in seen, f"Duplicate carrier identifier {key!r}: {seen[key]} vs {cls.__name__}"
            seen[key] = cls.__name__


@pytest.mark.parametrize("carrier_cls", carrier_registry.all_classes(), ids=lambda c: c.definition.code)
def test_carrier_plugin_contract(carrier_cls: type[BaseCarrier]):
    defn = carrier_cls.definition
    assert defn.code == defn.code.upper()
    assert defn.batch_size >= 1
    assert defn.browser.engine in ("playwright_stealth", "patchright")
    # Tracking URLs and credentials must never live in static carrier definitions.
    assert not hasattr(defn, "tracking_url")
    assert not hasattr(defn, "bill_to")
    assert not hasattr(defn, "password")

    config = CarrierConfig(
        id=99,
        carrierName=defn.name,
        carrierCode=defn.aliases[0] if defn.aliases else defn.code,
        trackingUrl="https://backend.example/track",
        billTo=134034,
        customerName="Calix",
        isActive=True,
    )
    carrier = carrier_registry.create(config)
    assert isinstance(carrier, carrier_cls)
    assert carrier.tracking_url == "https://backend.example/track"

    job = TrackingJob(
        carrier=config,
        shipment=ShipmentRef(housebill="HB-CONTRACT", proNumber="1234567890", vendorId=config.carrier_code),
        search_by="proNumber",
        search_value="1234567890",
    )
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(
        outcome="missing",
        ml_start=now,
        ml_end=now,
        ml_status=4,
        ml_log="contract check",
        ml_error="",
    )
    payload_model = carrier.build_activity_payload(job, None, ctx)
    assert isinstance(payload_model, CarrierActivityPayload)
    wire = payload_model.to_wire_dict()
    assert REQUIRED_TMS_KEYS.issubset(wire.keys())
    assert wire["billTo"] == 134034
    assert wire["housebill"] == "HB-CONTRACT"
    assert wire["carrierCode"] == config.carrier_code


def test_duplicate_registration_fails_fast():
    class DuplicateCarrier(carrier_registry.all_classes()[0]):
        pass

    with pytest.raises(ValueError, match="duplicate carrier key"):
        CarrierRegistry((carrier_registry.all_classes()[0], DuplicateCarrier))
