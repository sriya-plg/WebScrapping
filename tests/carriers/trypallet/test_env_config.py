"""Unit tests for .env / environment-driven TryPallet carrier activation and timezone omission."""
from __future__ import annotations

from datetime import datetime, timezone

from app.carriers.airp import AirpEufCarrier, AirpLmtCarrier
from app.carriers.bato import BatoCarrier
from app.carriers.east import EastCarrier
from app.carriers.estes import EstesCarrier
from app.carriers.forward_air import ForwardAirCarrier
from app.carriers.registry import CarrierRegistry
from app.carriers.saia import SaiaCarrier
from app.carriers.spec import SpecCarrier
from app.carriers.trypallet.env_config import load_trypallet_carriers
from app.carriers.trypallet.mapper import build_trypallet_activity
from app.models import CarrierConfig, ShipmentRef, TrackingEvent, TrackingJob, TrackingResult


def test_default_trypallet_carriers_include_all_five_codes():
    classes = load_trypallet_carriers(env={})
    codes = [cls.definition.code for cls in classes]
    assert codes == ["AIRP-EUF", "AIRP-LMT", "BATO-BTR", "EAST-BDL", "SPEC-MCO"]

    registry = CarrierRegistry((EstesCarrier, ForwardAirCarrier, SaiaCarrier, *classes))
    assert registry.codes() == [
        "AIRP-EUF",
        "AIRP-LMT",
        "BATO-BTR",
        "EAST-BDL",
        "ESTES",
        "FORWARDAIR",
        "SAIA",
        "SPEC-MCO",
    ]
    assert registry.resolve_class("SPEC-MCO") is SpecCarrier
    assert registry.resolve_class("SPEC") is SpecCarrier
    assert registry.resolve_class("BATO-BTR") is BatoCarrier
    assert registry.resolve_class("BATO") is BatoCarrier
    assert registry.resolve_class("EAST-BDL") is EastCarrier
    assert registry.resolve_class("EAST") is EastCarrier
    assert registry.resolve_class("AIRP-LMT") is AirpLmtCarrier
    assert registry.resolve_class("AIRP-EUF") is AirpEufCarrier


def test_env_enables_subset_of_trypallet_carriers_without_code_changes(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "TRYPALLET_ENABLED_CARRIERS=SPEC-MCO,EAST-BDL,AIRP-EUF\n",
        encoding="utf-8",
    )

    classes = load_trypallet_carriers(env={}, env_file=dotenv)
    assert [cls.definition.code for cls in classes] == ["SPEC-MCO", "EAST-BDL", "AIRP-EUF"]

    registry = CarrierRegistry((EstesCarrier, ForwardAirCarrier, SaiaCarrier, *classes))
    assert registry.resolve_class("SPEC-MCO") is SpecCarrier
    assert registry.resolve_class("EAST-BDL") is EastCarrier
    assert registry.resolve_class("AIRP-EUF") is AirpEufCarrier
    assert registry.resolve_class("BATO-BTR") is None
    assert registry.resolve_class("AIRP-LMT") is None
    # Non-TryPallet carriers remain completely unaffected
    assert registry.resolve_class("ESTES") is EstesCarrier
    assert registry.resolve_class("SAIA") is SaiaCarrier
    assert registry.resolve_class("FORWARDAIR") is ForwardAirCarrier


def test_env_disables_all_trypallet_carriers_with_none(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("TRYPALLET_ENABLED_CARRIERS=NONE\n", encoding="utf-8")

    classes = load_trypallet_carriers(env={}, env_file=dotenv)
    assert classes == ()

    registry = CarrierRegistry((EstesCarrier, ForwardAirCarrier, SaiaCarrier, *classes))
    assert registry.codes() == ["ESTES", "FORWARDAIR", "SAIA"]


def test_env_adds_dynamic_trypallet_carriers_without_code_changes(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(
            [
                "TRYPALLET_CARRIERS=SPEC-CLT=SPEC,VICT-DFW=Victory Final Mile",
                "TRYPALLET_ENABLED_CARRIERS=SPEC-MCO,SPEC-CLT,AIRP-EUF,AIRP-LAX,VICT-DFW",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    classes = load_trypallet_carriers(env={}, env_file=dotenv)
    assert [cls.definition.code for cls in classes] == [
        "SPEC-MCO",
        "SPEC-CLT",
        "AIRP-EUF",
        "AIRP-LAX",
        "VICT-DFW",
    ]

    registry = CarrierRegistry((EstesCarrier, ForwardAirCarrier, SaiaCarrier, *classes))

    spec_clt = registry.resolve_class("SPEC-CLT")
    assert spec_clt is not None
    assert issubclass(spec_clt, SpecCarrier)
    assert spec_clt.definition.company_uuid == SpecCarrier.definition.company_uuid

    airp_lax = registry.resolve_class("AIRP-LAX")
    assert airp_lax is not None
    assert issubclass(airp_lax, AirpLmtCarrier)
    assert airp_lax.definition.company_uuid == AirpLmtCarrier.definition.company_uuid

    vict = registry.resolve_class("VICT-DFW")
    assert vict is not None
    assert vict.definition.company_name == "Victory Final Mile"
    assert vict.definition.company_uuid == ""


def test_env_override_takes_precedence_over_dotenv_file(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("TRYPALLET_ENABLED_CARRIERS=SPEC-MCO\n", encoding="utf-8")

    classes = load_trypallet_carriers(
        env={"TRYPALLET_ENABLED_CARRIERS": "BATO-BTR,AIRP-LMT"},
        env_file=dotenv,
    )
    assert [cls.definition.code for cls in classes] == ["BATO-BTR", "AIRP-LMT"]


def test_build_trypallet_activity_always_omits_timezone_from_wire_events():
    cfg = CarrierConfig(
        id=55,
        carrierName="East Coast Logistics",
        carrierCode="EAST-BDL",
        trackingUrl="https://app.trypallet.com/customer-portal/orders/all",
        billTo=134034,
        customerName="Pegasus",
        isActive=True,
    )
    job = TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill="85615606", proNumber="85615606", vendorId="EAST-BDL"),
        search_by="housebill",
        search_value="85615606",
    )
    result = TrackingResult(
        reference="85615606",
        ref_type="PRO",
        carrier_code="EAST-BDL",
        bill_to="134034",
        status="DELIVERED",
        delivered=True,
        events=[
            TrackingEvent(
                timestamp="2026-09-01T16:39:13Z",
                code="DELIVERED",
                description="Delivered",
                status="DELIVERED",
                city="HARTFORD",
                state="CT",
                timezone="America/New_York",
                lat=41.75522,
                long=-72.67977,
            )
        ],
    )
    now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    wire = build_trypallet_activity(job, result, status="ok", ml_start=now, ml_end=now).to_wire_dict()
    assert wire["carrierCode"] == "EAST-BDL"
    assert len(wire["events"]) == 1
    assert "timezone" not in wire["events"][0]
    assert "timeZone" not in wire["events"][0]
    assert wire["events"][0]["city"] == "HARTFORD"
    assert wire["events"][0]["state"] == "CT"
